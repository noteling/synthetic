"""Internal root turn state machine. Call only inside group_gate._verified.
Times and run IDs come from the engine, never from model or client data.
"""
import json
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from typing import NamedTuple

from .group_ledger import _require, _text
from . import group_gate as gate
from .store import Store, timestamp


class Attempt(NamedTuple):
    epoch: str
    room: str
    post: str
    employee: str
    token: str
    watermark: int
    deadline: float


def offer(ledger, room, now):
    """One outstanding offer per room. Expiry covers unclaimed offers too.
    Keep the last attempt per slot, even after completion, for retry counts.
    """
    db = ledger.db
    with ledger._write():
        members = ledger._members(room)
        # Also works with provisioned delivery-only ledgers.
        db.execute("""CREATE TABLE IF NOT EXISTS attempts(
            room TEXT NOT NULL, post TEXT, employee TEXT, token TEXT UNIQUE,
            watermark INTEGER NOT NULL, deadline REAL NOT NULL,
            tries INTEGER NOT NULL, run TEXT, event TEXT UNIQUE,
            PRIMARY KEY(post,employee)) WITHOUT ROWID""")
        active = db.execute("""
            SELECT a.post,a.employee,a.deadline,a.tries FROM attempts a
            JOIN slots s USING(post,employee)
            WHERE room=? AND s.state='running'""", (room,)).fetchone()
        if active:
            post, employee, deadline, tries = active
            if now < deadline:
                return None
            db.execute("UPDATE slots SET state=? WHERE post=? AND employee=?",
                       ("failed" if tries >= 2 else "waiting", post, employee))

        watermark, = db.execute("""
            SELECT max(seq) FROM posts WHERE room=?""", (room,)).fetchone()
        blocked = {e for e, in db.execute("""
            SELECT DISTINCT employee FROM deliveries JOIN posts ON posts.id=deliveries.post
            WHERE room=? AND state!='delivered'""", (room,))}
        if not set(members) - blocked:
            return None
        waiting = db.execute("""
            SELECT p.id,p.mentions FROM posts p WHERE p.room=? AND p.author='human'
            AND EXISTS (SELECT 1 FROM slots WHERE post=p.id AND state='waiting')
            ORDER BY p.seq""", (room,))
        for post, mentions in waiting:
            ready = {e for e, in db.execute("""
                SELECT employee FROM slots WHERE post=? AND state='waiting'""", (post,))} - blocked
            if not ready:
                continue
            earlier = db.execute("""
                SELECT count(*) FROM posts WHERE room=? AND author='human'
                AND seq<(SELECT seq FROM posts WHERE id=?)""", (room, post)).fetchone()[0]
            start = earlier % len(members)
            order = members[start:] + members[:start]
            mentioned = json.loads(mentions)
            order.sort(key=lambda m: m not in mentioned)
            employee = next(m for m in order if m in ready)
            a = Attempt(ledger.epoch, room, post, employee, secrets.token_hex(32),
                        watermark, now + 1800)
            db.execute("""INSERT INTO attempts VALUES (?,?,?,?,?,?,1,NULL,NULL)
                ON CONFLICT(post,employee) DO UPDATE SET token=excluded.token,
                watermark=excluded.watermark,deadline=excluded.deadline,
                tries=tries+1,run=NULL,event=NULL""", a[1:])
            db.execute("UPDATE slots SET state='running' WHERE post=? AND employee=?",
                       (post, employee))
            return a
        return None


def validate(ledger, a, run, now):
    """Inside a gated transaction. None denotes not yet claimed."""
    members = ledger._members(a.room)
    _require(a.epoch == ledger.epoch and a.employee in members and now < a.deadline)
    row = ledger.db.execute("""
        SELECT p.mentions FROM attempts a JOIN slots s USING(post,employee)
        JOIN posts p ON p.id=a.post AND p.room=a.room
        WHERE a.room=? AND a.post=? AND a.employee=? AND a.token=?
        AND a.watermark=? AND a.deadline=? AND a.run IS ?
        AND s.state='running' AND p.author='human'""", (*a[1:], run)).fetchone()
    _require(row is not None)
    return members, a.employee in json.loads(row[0])


def bind(ledger, a, run, now):
    _require(isinstance(run, str) and run)
    with ledger._write():
        validate(ledger, a, None, now)
        ledger.db.execute("UPDATE attempts SET run=? WHERE token=?", (run, a.token))


def finish(ledger, a, run, reply, now, *, invalid=False):
    """Pass = None. A required answer cannot be silently skipped."""
    _require(isinstance(run, str) and run)
    db = ledger.db
    with ledger._write():
        members, required = validate(ledger, a, run, now)
        state = "failed" if required or invalid else "passed"
        if reply is not None:
            _text(reply, 8192)
            post = secrets.token_hex(32)
            db.execute("""
                INSERT INTO posts SELECT ?,?,max(seq)+1,?,?,?,?,'[]'
                FROM posts WHERE room=?""",
                (post, a.room, timestamp(), a.employee, a.post, reply, a.room))
            db.executemany("INSERT INTO deliveries(post,employee) VALUES (?,?)",
                           [(post, m) for m in members])
            state = "answered"
        db.execute("UPDATE slots SET state=? WHERE post=? AND employee=?",
                   (state, a.post, a.employee))


def schedule(root, pin, *, now=None):
    """Offer under the grant gate. Link only committed pointers. A crash
    on either side of the home commit costs one attempt, never two replies.
    """
    with gate._gate(root) as state:
        grant = gate._read(state / "groups.json")
    with gate._verified(root, pin, grant["owner"], grant["epoch"], None) as (ledger, _, enrollment):
        homes = {m.employee: m.home for m in enrollment.members}
        rooms = ledger.db.execute("""
            SELECT DISTINCT room FROM posts JOIN slots ON id=post
            WHERE state IN ('running','waiting')""").fetchall()
        count = 0
        for room, in rooms:
            a = offer(ledger, room, time.time() if now is None else now)
            if not a:
                continue
            with Store(homes[a.employee]) as store, store._tx():
                event = store._event(dict(group_turn=True, kind="desk_turn", source="desk",
                                          sender="desk", body="", thread=None, auth=None))
            with ledger._write():
                ledger.db.execute("UPDATE attempts SET event=? WHERE token=?", (event["id"], a.token))
            count += 1
            if count == 32:
                break


@contextmanager
def _attempt(store, run_id):
    home = store.home.resolve()
    grant = gate._read(home / "desk-groups.json")
    with gate._verified(home.parent, grant["pin"], grant["owner"], grant["epoch"], None) as verified:
        ledger, labels, enrollment = verified
        employee = store.identity()["id"]
        _require(any(m.home == home and m.employee == employee for m in enrollment.members))
        with store._tx():
            run = store.run_get(run_id)
            _require(run["status"] == "running" and len(run["events"]) == 1)
            event = run["events"][0]
            _require(event.get("group_turn") is True)
            row = ledger.db.execute("""
                SELECT room,post,employee,token,watermark,deadline FROM attempts
                WHERE event=? AND employee=?""", (event["id"], employee)).fetchone()
            _require(row is not None)
            yield ledger, labels, Attempt(ledger.epoch, *row)


def claim(store, run_id, *, now=None):
    with _attempt(store, run_id) as (ledger, _, a):
        prior, = ledger.db.execute("SELECT run FROM attempts WHERE token=?", (a.token,)).fetchone()
        if prior is None:
            bind(ledger, a, run_id, time.time() if now is None else now)
            return a
        # Provider pauses and floor yields retain the same pending pointer.
        # Spend the remaining retry without waiting for lease expiry; fence
        # the former run and never extend the deadline or change the window.
        previous = store.run_get(prior)
        _require(previous["status"] == "failed" and
                 (previous.get("provider") or previous.get("yielded")))
        with ledger._write():
            validate(ledger, a, prior, time.time() if now is None else now)
            updated = ledger.db.execute("""UPDATE attempts SET run=?,tries=2
                WHERE token=? AND tries=1""", (run_id, a.token))
            _require(updated.rowcount == 1)
        return a


def window(store, run_id, before=None):
    """Worker-only. The cursor is an exclusive sequence within this run;
    the caller never selects a room, destination, trigger or upper bound.
    """
    with _attempt(store, run_id) as (ledger, labels, a):
        members, required = validate(ledger, a, run_id, time.time())
        if before is None:
            before = a.watermark + 1
        _require(type(before) is int and 2 <= before <= a.watermark + 1)
        first = max(1, before - 8)
        path = gate._mirror(store.home, a.epoch)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            _require(db.execute("SELECT epoch,employee FROM destination").fetchall()
                     == [(a.epoch, a.employee)])
            prefix = db.execute("""
                SELECT count(*) FROM mirror WHERE room=? AND seq BETWEEN 1 AND ?""",
                (a.room, a.watermark)).fetchone()
            _require(prefix == (a.watermark,))
            records = db.execute("""
                SELECT seq,post,envelope FROM mirror WHERE room=?
                AND (post=? OR (seq>=? AND seq<?)) ORDER BY seq""",
                (a.room, a.post, first, before))
            rows = []
            trigger = None
            for seq, post, envelope in records:
                _require(envelope == ledger.envelope(a.employee, post))
                item = json.loads(envelope)
                _require(item["room"] == a.room and item["seq"] == seq <= a.watermark)
                row = {k: item[k] for k in ("id", "seq", "time", "author", "parent", "text", "mentions")}
                if post == a.post:
                    trigger = row
                if first <= seq < before:
                    rows.append(row)
            _require(trigger and len(rows) == before - first)
        name, = ledger.db.execute("SELECT name FROM rooms WHERE id=?", (a.room,)).fetchone()
        return dict(room=a.room, name=name, owner=ledger.owner, members={m: labels[m] for m in members},
                    required=required, trigger=trigger, rows=rows, watermark=a.watermark,
                    older=first if first > 1 else None)


def complete(store, run_id, reply):
    with _attempt(store, run_id) as (ledger, _, a):
        finish(ledger, a, run_id, reply, time.time())


def resolve(store, run_id):
    try:
        claim(store, run_id)
        return window(store, run_id)
    except (gate.Denied, OSError, ValueError, KeyError, TypeError):
        return None


def submit(store, run_id, summary):
    try:
        try:
            data = json.loads(summary, object_pairs_hook=gate.desk_enrollment._unique)
            _require(isinstance(data, dict) and data.keys() == {"reply"})
            reply = data["reply"]
            if reply is not None:
                _text(reply, 8192)
        except (gate.Denied, ValueError, TypeError, RecursionError):
            with _attempt(store, run_id) as (ledger, _, a):
                finish(ledger, a, run_id, None, time.time(), invalid=True)
            return "Invalid group result."
        complete(store, run_id, reply)
        return "Group result recorded."
    except (gate.Denied, OSError, ValueError, KeyError, TypeError):
        return "Group result not accepted."


@contextmanager
def executor_boundary():
    """CLI diagnostics can echo prompt/output. Retain accounting and
    structured verdicts, not executor text in runs, pauses or notices.
    """
    from .brain import NO_CONNECTION, NOT_SIGNED_IN, BrainError, ProviderUnavailable, SessionTimeout

    try:
        yield
    except SessionTimeout:
        # Constructed by the engine from executor name, clock and policy.
        raise
    except ProviderUnavailable as exc:
        raise ProviderUnavailable("Group session refused.", cost=exc.cost,
                                  kind=exc.kind, status=exc.status,
                                  api_error=exc.api_error if exc.api_error in (NO_CONNECTION, NOT_SIGNED_IN) else None,
                                  reset_at=exc.reset_at, slept_s=exc.slept_s,
                                  text="Group session refused.") from None
    except Exception as exc:
        raise BrainError("Group session failed.", cost=getattr(exc, "cost", None),
                         failure_kind=getattr(exc, "failure_kind", None)) from None
