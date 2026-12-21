"""Desk group acceptance. Internal only: caller holds the maintenance gate
and binds the verified owner, grant epoch and pairing for this transaction.
The checker must verify the entire audience under that same gate or raise.
"""
import json
import re
import secrets
from contextlib import contextmanager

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
