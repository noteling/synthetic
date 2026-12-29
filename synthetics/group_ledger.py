"""Desk group acceptance. Internal only: caller holds the maintenance gate
and binds the verified owner, grant epoch and pairing for this transaction.
The checker must verify the entire audience under that same gate or raise.
"""
import json
import re
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta

from .store import timestamp


class Conflict(Exception):
    """A scoped receipt exists for different content."""


class Denied(Exception):
    """Bad request or no current grant."""


def _require(ok):
    if not ok:
        raise Denied


def _text(value, limit):
    _require(isinstance(value, str) and value.strip() and "\0" not in value
             and not re.search(r"[\ud800-\udfff]", value)
             and len(value.encode()) <= limit)


def _ids(values):
    _require(isinstance(values, list) and all(isinstance(v, str) and v for v in values)
             and len(set(values)) == len(values))


def _request(data, fields):
    _require(isinstance(data, dict) and data.keys() == fields | {"request_id"})
    rid = data["request_id"]
    _require(isinstance(rid, str) and re.fullmatch(
        r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", rid))
    return rid.lower()


class Ledger:
    def __init__(self, db, owner, epoch, pairing, check):
        self.db = db
        self.owner = owner
        self.epoch = epoch
        self.pairing = pairing
        self.check = check

    def initialize(self):
        """Only on explicit provisioning of a fresh private database."""
        self.db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE rooms (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, epoch TEXT NOT NULL,
                name TEXT NOT NULL, members TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE receipts (
                owner TEXT, epoch TEXT, pairing TEXT, operation TEXT, target TEXT,
                request TEXT, payload TEXT NOT NULL, result TEXT UNIQUE NOT NULL,
                PRIMARY KEY(owner,epoch,pairing,operation,target,request)) WITHOUT ROWID;
            CREATE TABLE posts (
                id TEXT PRIMARY KEY, room TEXT NOT NULL, seq INTEGER NOT NULL,
                time TEXT NOT NULL, author TEXT NOT NULL, parent TEXT,
                body TEXT NOT NULL, mentions TEXT NOT NULL, UNIQUE(room,seq));
            CREATE TABLE deliveries (
                post TEXT, employee TEXT, state TEXT NOT NULL DEFAULT 'queued',
                attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(post,employee)) WITHOUT ROWID;
            CREATE TABLE slots (
                post TEXT, employee TEXT, state TEXT NOT NULL DEFAULT 'waiting',
                PRIMARY KEY(post,employee)) WITHOUT ROWID;
            PRAGMA user_version=1;
            COMMIT;
        """)

    @contextmanager
    def _write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _receipt(self, operation, target, rid, request):
        key = self.owner, self.epoch, self.pairing, operation, target, rid
        payload = json.dumps(dict(request, request_id=rid), sort_keys=True)
        previous = self.db.execute("""
            SELECT payload,result FROM receipts WHERE owner=? AND epoch=? AND pairing=?
            AND operation=? AND target=? AND request=?""", key).fetchone()
        if previous:
            if payload != previous[0]:
                raise Conflict
            return previous[1], False
        result = secrets.token_hex(32)
        self.db.execute("INSERT INTO receipts VALUES (?,?,?,?,?,?,?,?)", (*key, payload, result))
        return result, True

    def create(self, request):
        rid = _request(request, {"name", "members"})
        members = request["members"]
        _ids(members)
        _require(len(members) >= 2)
        _text(request["name"], 80)
        with self._write():
            self.check(members)
            room, fresh = self._receipt("create", "", rid, request)
            if fresh:
                self.db.execute("INSERT INTO rooms VALUES (?,?,?,?,?,?)",
                                (room, self.owner, self.epoch, request["name"],
                                 json.dumps(members), timestamp()))
            return room

    def _members(self, room):
        row = self.db.execute("SELECT members FROM rooms WHERE id=? AND owner=? AND epoch=?",
                              (room, self.owner, self.epoch)).fetchone()
        _require(row is not None)
        members = json.loads(row[0])
        _ids(members)
        _require(len(members) >= 2)
        self.check(members)
        return members

    def send(self, room, request):
        rid = _request(request, {"text", "mentions"})
        _text(request["text"], 8192)
        _ids(request["mentions"])
        with self._write():
            members = self._members(room)
            _require(set(request["mentions"]) <= set(members))
            post, fresh = self._receipt("send", room, rid, request)
            if fresh:
                self.db.execute("""
                    INSERT INTO posts
                    SELECT ?,?,coalesce(max(seq),0)+1,?,'human',NULL,?,?
                    FROM posts WHERE room=?""",
                    (post, room, timestamp(), request["text"], json.dumps(request["mentions"]), room))
                targets = [(post, employee) for employee in members]
                self.db.executemany("INSERT INTO deliveries(post,employee) VALUES (?,?)", targets)
                self.db.executemany("INSERT INTO slots(post,employee) VALUES (?,?)", targets)
            return post

    def rooms(self, labels):
        """Pinned public labels only. No receipt matching across pairing changes."""
        result = []
        with self.db:
            self.db.execute("BEGIN")
            rows = self.db.execute("""
                SELECT g.id,g.name,r.request,p.id
                FROM rooms g
                LEFT JOIN receipts r ON r.result=g.id AND r.pairing=?
                LEFT JOIN posts p ON p.room=g.id AND p.seq=(
                    SELECT max(seq) FROM posts WHERE room=g.id)
                WHERE g.owner=? AND g.epoch=?
                ORDER BY coalesce(p.time,g.created) DESC,g.id""",
                (self.pairing, self.owner, self.epoch))
            for room, name, request, latest in rows:
                members = self._members(room)
                names = {m: labels.get(m) or "Member" for m in members}
                result.append(dict(id=room, name=name, members=members, names=names,
                                   latest_id=latest, request_id=request))
        return result

    def timeline(self, room, *, now=None):
        """Return fresh authorized rows for Pages, never a cached status snapshot."""
        cutoff = timestamp(datetime.fromisoformat(timestamp(now).replace("Z", "+00:00"))
                           - timedelta(seconds=30))
        result = []
        with self.db:
            self.db.execute("BEGIN")
            members = self._members(room)
            deliveries = {}
            blocked = {}
            for post, employee, state, turn in self.db.execute("""
                    SELECT d.post,d.employee,d.state,s.state FROM deliveries d
                    JOIN posts p ON p.id=d.post
                    LEFT JOIN slots s ON s.post=d.post AND s.employee=d.employee
                    WHERE p.room=? ORDER BY p.seq""", (room,)):
                if state in ("unavailable", "failed"):
                    blocked[employee] = state
                state = blocked.get(employee, state)
                deliveries.setdefault(post, {})[employee] = dict(
                    employee=employee, state=state, turn=turn)
            rows = self.db.execute("""
                SELECT p.id,p.seq,p.time,p.author,p.parent,p.body,p.mentions,r.request
                FROM posts p LEFT JOIN receipts r ON r.result=p.id AND r.pairing=?
                WHERE p.room=? ORDER BY p.seq DESC""", (self.pairing, room))
            for post, seq, time, author, parent, body, mentions, request in rows:
                audience = deliveries.get(post, {})
                _require(set(audience) == set(members))
                _require(author == "human" or author in members)
                for status in audience.values():
                    if status["state"] == "queued" and time <= cutoff:
                        status["state"] = "slow"
                result.append(dict(id=post, seq=seq, time=time, author=author,
                                   parent=parent, text=body, mentions=json.loads(mentions),
                                   request_id=request, delivery=[audience[m] for m in members]))
        return result

    def envelope(self, employee, post):
        """Canonical immutable handoff and ack, not a client wire format."""
        row = self.db.execute("""
            SELECT room,seq,time,author,parent,body,mentions
            FROM posts WHERE id=?""", (post,)).fetchone()
        _require(row is not None)
        room, seq, time, author, parent, body, mentions = row
        members = self._members(room)
        targets = self.db.execute("SELECT employee FROM deliveries WHERE post=?", (post,))
        _require(employee in members and {m for m, in targets} == set(members))
        _require(author == "human" or author in members)
        return json.dumps(dict(epoch=self.epoch, owner=self.owner, members=members,
                               employee=employee, room=room, seq=seq, id=post, time=time,
                               author=author, parent=parent, text=body,
                               mentions=json.loads(mentions)), sort_keys=True)
