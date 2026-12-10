"""Who's on it (claim C1, same host): one outward follow-up per human request that reached several employees.

Design: reviews/claim freeze-r0 P0.md, with Codex's GO and rulings c1-c7 + c3b. The ledger is one host file,
<host root>/requests/claims.sqlite3. The host root is the parent of every home, the same root that holds projects/.
It stores keys, IDs and times only, never a body. Rows older than 7 days are pruned whenever the file is opened.

- note_seen: every authenticated human message a home receives is recorded as seen by that employee. Its request
  is found by key: K1 (the same provider message) or K2 (the same sender and normalised words within 10 minutes).
  A request is *shared* once a second employee has seen it.
- gate: before message_send / question_ask queues a follow-up to a shared request, the sender claims it. The first
  claim wins, with a lease. Once a follow-up is queued, the request is followed_up and only the holder may send
  more. Anyone else is refused with held_by, and told to send their news to the holder or ask for a hand-off.
- hand_off (c3b): the holder passes the request to another employee.
- stand_down: a non-holder steps back, either explicitly or automatically at the end of a session.

Advisory (u1): there is no lock across hosts, and only the outward follow-up is gated. A human's message always
reaches every addressee.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

LEASE_SECONDS = 1800          # P0 §2: the team-ask lease
K2_WINDOW_SECONDS = 600       # c1: same sender + same words within 10 minutes
K2_MIN_CHARS = 12             # c1: shorter normalised bodies get no K2 key
KEEP_SECONDS = 7 * 86400      # c2: rows pruned after 7 days
LOCK_DEADLINE_SECONDS = 10.0
SESSION_ENDED = "session_ended_not_holder"
CLAIMED, FOLLOWED_UP = "claimed", "followed_up"

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS seen (employee TEXT NOT NULL, event TEXT NOT NULL, req TEXT NOT NULL,"
    " sender TEXT NOT NULL, source TEXT, k1 TEXT, k2 TEXT, at TEXT NOT NULL, PRIMARY KEY (employee, event))",
    "CREATE INDEX IF NOT EXISTS seen_req ON seen(req)",
    "CREATE INDEX IF NOT EXISTS seen_k1 ON seen(k1)",
    "CREATE INDEX IF NOT EXISTS seen_k2 ON seen(k2)",
    "CREATE TABLE IF NOT EXISTS claims (req TEXT PRIMARY KEY, holder TEXT NOT NULL, state TEXT NOT NULL,"
    " since TEXT NOT NULL, until TEXT NOT NULL, at TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS log (req TEXT NOT NULL, employee TEXT NOT NULL, what TEXT NOT NULL,"
    " reason TEXT, other TEXT, at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS log_req ON log(req)",
)


class ClaimHeld(ValueError):
    """A follow-up refused because another employee holds the request. held_by names the holder."""

    def __init__(self, message, held_by):
        import json
        super().__init__("%s held_by=%s" % (message, json.dumps(held_by, sort_keys=True)))
        self.held_by = held_by


def _stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def _now(now=None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return _parse(now) if isinstance(now, str) else now


def ledger_path(home) -> Path:
    return Path(home).parent / "requests" / "claims.sqlite3"


def connect(home, now=None):
    """Open (creating 0700/0600) the host ledger and prune rows older than KEEP_SECONDS."""
    path = ledger_path(home)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=LOCK_DEADLINE_SECONDS, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        path.chmod(0o600)
    except OSError:
        pass
    conn.execute("PRAGMA journal_mode=WAL")
    _retry(lambda: _init(conn, now))
    return conn


def _init(conn, now):
    conn.execute("BEGIN IMMEDIATE")
    try:
        for sql in SCHEMA:
            conn.execute(sql)
        cut = _stamp(_now(now) - timedelta(seconds=KEEP_SECONDS))
        conn.execute("DELETE FROM seen WHERE at < ?", (cut,))
        conn.execute("DELETE FROM claims WHERE at < ?", (cut,))
        conn.execute("DELETE FROM log WHERE at < ?", (cut,))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def _retry(fn, deadline=LOCK_DEADLINE_SECONDS):
    end = time.monotonic() + deadline
    while True:
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc) or time.monotonic() >= end:
                raise
            time.sleep(0.05)


def _tx(conn, fn):
    def run():
        conn.execute("BEGIN IMMEDIATE")
        try:
            out = fn()
            conn.execute("COMMIT")
            return out
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return _retry(run)


# ---- keys (c1) ------------------------------------------------------------------------------------------------

_ADDRESS = re.compile(r"^(?:(?:@\S+|for\s+\S+)[\s,:;-]*)+", re.IGNORECASE)
_TRAILING = re.compile(r"[\s.!?,;:…。！？]+$")


def normalise(body: str) -> str:
    """Casefold, collapse whitespace, drop leading @name / "for x" addressing, strip trailing punctuation."""
    text = " ".join(unicodedata.normalize("NFKC", body or "").casefold().split())
    text = _ADDRESS.sub("", text).strip()
    return _TRAILING.sub("", text)


def _h(*parts) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def keys(event: dict):
    """(k1, k2) of an inbound message; either may be None."""
    k1 = None
    if event.get("external_id"):
        k1 = _h("k1", str(event.get("source") or ""), str(event.get("thread") or ""), str(event["external_id"]))
    norm = normalise(event.get("body") or "")
    k2 = _h("k2", str(event.get("sender") or ""), norm) if len(norm) >= K2_MIN_CHARS else None
    return k1, k2


def is_request(event: dict, cfg: dict) -> bool:
    """An authenticated message from a configured human (never an operator, secretary or board input)."""
    from . import capture
    if not isinstance(event, dict) or event.get("kind") != "message" or not event.get("auth"):
        return False
    return capture.role_of(event, "in", cfg) == "human"


# ---- seen ------------------------------------------------------------------------------------------------------

def note_seen(conn, employee: str, event: dict, now=None):
    """Record that employee received event; returns the request id (idempotent per (employee, event))."""
    k1, k2 = keys(event)
    if k1 is None and k2 is None:
        return None
    at = _stamp(_now(event.get("occurred_at") or now))
    return _record_seen(conn, employee, event["id"], str(event.get("sender") or ""), event.get("source"), k1, k2, at)


def _record_seen(conn, employee, event_id, sender, source, k1, k2, at):
    """One seen row, matched to an existing request by K1, else by K2 within the window (C2: also for a remote
    claimant, whose event is its outbox message id)."""
    def run():
        row = conn.execute("SELECT req FROM seen WHERE employee=? AND event=?", (employee, event_id)).fetchone()
        if row is not None:
            return row["req"]
        req = None
        if k1 is not None:
            hit = conn.execute("SELECT req FROM seen WHERE k1=? LIMIT 1", (k1,)).fetchone()
            req = hit["req"] if hit else None
        if req is None and k2 is not None:
            lo = _stamp(_parse(at) - timedelta(seconds=K2_WINDOW_SECONDS))
            hi = _stamp(_parse(at) + timedelta(seconds=K2_WINDOW_SECONDS))
            hit = conn.execute("SELECT req FROM seen WHERE k2=? AND at BETWEEN ? AND ? ORDER BY at LIMIT 1",
                               (k2, lo, hi)).fetchone()
            req = hit["req"] if hit else None
        req = req or "req-" + (k1 or k2)[:32]
        conn.execute("INSERT INTO seen(employee,event,req,sender,source,k1,k2,at) VALUES (?,?,?,?,?,?,?,?)",
                     (employee, event_id, req, sender, source, k1, k2, at))
        return req
    return _tx(conn, run)


def request_of(conn, employee: str, event_id: str):
    row = conn.execute("SELECT req, sender FROM seen WHERE employee=? AND event=?", (employee, event_id)).fetchone()
    return (row["req"], row["sender"]) if row else (None, None)


def seen_by(conn, req: str) -> list:
    return [r["employee"] for r in conn.execute("SELECT DISTINCT employee FROM seen WHERE req=? ORDER BY at", (req,))]


def shared(conn, req: str) -> bool:
    """c3 (i): a second employee has seen it."""
    return len(seen_by(conn, req)) >= 2


# ---- claims ---------------------------------------------------------------------------------------------------

def _claim_row(conn, req):
    row = conn.execute("SELECT * FROM claims WHERE req=?", (req,)).fetchone()
    return dict(row) if row else None


def _live(row, now: datetime) -> bool:
    return row is not None and (row["state"] == FOLLOWED_UP or _parse(row["until"]) > now)


def held_by(row) -> dict:
    return {"employee": row["holder"], "since": row["since"], "until": row["until"], "state": row["state"]}


def refusal_text(holder_name: str) -> str:
    return ("%s is on it. Don't send a parallel follow-up: send your news to %s as an ordinary message, or ask %s "
            "to hand it to you (request_hand_off)." % (holder_name, holder_name, holder_name))


def claim(conn, req: str, employee: str, now=None, name_of=None) -> dict:
    """Claim req for employee (free, own, or expired-unsent). Raises ClaimHeld otherwise. Returns the claim row
    with lease_lost = the previous holder when an expired claim was taken over."""
    now_dt = _now(now)

    def run():
        row = _claim_row(conn, req)
        stamp, until = _stamp(now_dt), _stamp(now_dt + timedelta(seconds=LEASE_SECONDS))
        if row is not None and row["holder"] != employee and _live(row, now_dt):
            name = (name_of or (lambda e: e))(row["holder"])
            raise ClaimHeld(refusal_text(name), dict(held_by(row), name=name))
        lost = row["holder"] if row is not None and row["holder"] != employee else None
        state = row["state"] if row is not None and row["holder"] == employee else CLAIMED
        since = row["since"] if row is not None and row["holder"] == employee else stamp
        conn.execute("INSERT INTO claims(req,holder,state,since,until,at) VALUES (?,?,?,?,?,?) ON CONFLICT(req) DO "
                     "UPDATE SET holder=excluded.holder, state=excluded.state, since=excluded.since,"
                     " until=excluded.until, at=excluded.at", (req, employee, state, since, until, stamp))
        if lost:
            conn.execute("INSERT INTO log(req,employee,what,reason,other,at) VALUES (?,?,?,?,?,?)",
                         (req, lost, "lease_lost", "lease expired with nothing sent", employee, stamp))
        return dict(_claim_row(conn, req), lease_lost=lost)
    return _tx(conn, run)


def followed_up(conn, req: str, employee: str, now=None) -> None:
    stamp = _stamp(_now(now))
    _tx(conn, lambda: conn.execute("UPDATE claims SET state=?, at=? WHERE req=? AND holder=?",
                                   (FOLLOWED_UP, stamp, req, employee)))


def hand_off(conn, req: str, employee: str, to: str, now=None) -> dict:
    """c3b: only the holder (live claim or followed_up) passes the request on; the new holder gets a fresh lease."""
    now_dt = _now(now)

    def run():
        row = _claim_row(conn, req)
        if row is None or row["holder"] != employee or not _live(row, now_dt):
            raise ValueError("Only the employee who holds this request can hand it off%s." %
                             (" (held by %s)" % row["holder"] if row is not None and _live(row, now_dt) else ""))
        if to == employee:
            raise ValueError("You already hold this request.")
        stamp = _stamp(now_dt)
        conn.execute("UPDATE claims SET holder=?, since=?, until=?, at=? WHERE req=?",
                     (to, stamp, _stamp(now_dt + timedelta(seconds=LEASE_SECONDS)), stamp, req))
        conn.execute("INSERT INTO log(req,employee,what,reason,other,at) VALUES (?,?,?,?,?,?)",
                     (req, employee, "hand_off", None, to, stamp))
        return _claim_row(conn, req)
    return _tx(conn, run)


def stand_down(conn, req: str, employee: str, reason: str, now=None) -> bool:
    """Record a stand-down (once per employee and request). The holder can't stand down from its own claim."""
    stamp = _stamp(_now(now))

    def run():
        row = _claim_row(conn, req)
        if row is not None and row["holder"] == employee and _live(row, _parse(stamp)):
            raise ValueError("You hold this request; hand it off (request_hand_off) instead of standing down.")
        if conn.execute("SELECT 1 FROM log WHERE req=? AND employee=? AND what='stood_down'",
                        (req, employee)).fetchone():
            return False
        conn.execute("INSERT INTO log(req,employee,what,reason,other,at) VALUES (?,?,?,?,?,?)",
                     (req, employee, "stood_down", reason, None, stamp))
        return True
    return _tx(conn, run)


def state(conn, req: str, now=None) -> dict:
    """{req, shared, seen_by, holder, state, since, until, live, stood_down[], handed_off[]} for snapshot/Lookout."""
    now_dt = _now(now)
    row = _claim_row(conn, req)
    who = seen_by(conn, req)
    out = {"req": req, "shared": len(who) >= 2, "seen_by": who, "holder": None, "state": None}
    if row is not None:
        out.update(holder=row["holder"], state=row["state"], since=row["since"], until=row["until"],
                   live=_live(row, now_dt))
    out["stood_down"] = [r["employee"] for r in conn.execute(
        "SELECT employee FROM log WHERE req=? AND what='stood_down' ORDER BY at", (req,))]
    return out


# ---- store hooks (each one best effort except the gate) ---------------------------------------------------------

def _me(store) -> str:
    return store.identity()["id"]


def name_of(store):
    """Display names from the company roster; the employee ID when there is none."""
    try:
        from . import roster
        people = roster.company_state_for_home(store.home)["people"]
    except Exception:  # noqa: BLE001 - names are cosmetic; IDs always work
        people = {}

    def name(employee):
        return (people.get(employee) or {}).get("name") or employee
    return name


def _humans(store):
    from . import capture
    try:
        return capture.humans(store)
    except Exception:  # noqa: BLE001 - a malformed humans.json gates nothing (feed reports it elsewhere)
        return None


def _audit(store, action, record_id, data):
    try:
        with store._tx():
            store._audit(action, record_id, data)
    except Exception:  # noqa: BLE001
        pass


def note_events(store, events, now=None) -> dict:
    """Record every request among events as seen by this home. {event_id: req}. Failures are audited, never raised:
    the feed has committed, and run_begin writes the row again (INSERT is per (employee, event))."""
    cfg = _humans(store)
    wanted = [e for e in events or [] if cfg is not None and is_request(e, cfg)]
    if not wanted:
        return {}
    out = {}
    try:
        conn = connect(store.home, now)
        try:
            me = _me(store)
            for event in wanted:
                req = note_seen(conn, me, event, now)
                if req:
                    out[event["id"]] = req
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        _audit(store, "request.seen_failed", wanted[0]["id"], {"error": type(exc).__name__})
    return out


def colleague(store, to) -> bool:
    """An employee: a canonical employee ID, or a company roster name/alias that resolves to an employee."""
    from .ids import EMPLOYEE_ID
    if EMPLOYEE_ID.fullmatch(to or ""):
        return True
    try:
        from . import roster
        company = roster.company_state_for_home(store.home)
        hit = roster.resolve(company, to)
        return bool(hit["id"]) and (company["people"].get(hit["id"]) or {}).get("kind") == "employee"
    except Exception:  # noqa: BLE001 - no roster: only canonical IDs count as colleagues
        return False


def _run_events(store):
    run_id = getattr(store, "run_id", None)
    if not run_id:
        return []
    try:
        run = store.run_get(run_id)
    except Exception:  # noqa: BLE001
        return []
    return run.get("events") or [] if run.get("status") == "running" else []


def target(store, conn, to, in_reply_to, now=None, require_shared=True):
    """The shared request a send follows up, or None (c3). Route A: in_reply_to is an inbound event of a shared
    request and to is its sender. Route B: to is the request's sender and exactly one shared request from that sender is in this run."""
    me = _me(store)
    if in_reply_to:
        req, sender = request_of(conn, me, in_reply_to)
        if req:
            # An outward follow-up (to the human who asked, or to a third party) is gated; news to a colleague
            # never is (P0 §2.2, §7). An explicit reply to an unshared request is never gated (c3 i).
            return req if (shared(conn, req) or not require_shared) and not colleague(store, to) else None
    cfg = _humans(store)
    reqs = []
    for event in _run_events(store):
        if cfg is None or not is_request(event, cfg) or event.get("sender") != to:
            continue
        req, _sender = request_of(conn, me, event["id"])
        if req and req not in reqs and (shared(conn, req) or not require_shared):
            reqs.append(req)
    return reqs[0] if len(reqs) == 1 else None


def gate(store, to, in_reply_to=None, now=None):
    """Before a follow-up is queued: claim its shared request or raise ClaimHeld. Returns the req claimed (call
    sent() once the row is queued) or None when the send is not a follow-up to a shared request. A message to the
    current holder is a message to a colleague, so it is never gated. No ledger file yet: nothing on this host was ever seen, so nothing is gated."""
    if not ledger_path(store.home).exists():
        return None
    conn = connect(store.home, now)
    try:
        # C2 e2: on the coordinator's host a follow-up to an unshared request is still recorded (claimed, never
        # refused unless a colleague, perhaps remote, already holds it), so a later remote claim finds it taken.
        recording = coordinator_host(store)
        req = target(store, conn, to, in_reply_to, now, require_shared=not recording)
        if req is None:
            return None
        me = _me(store)
        try:
            got = claim(conn, req, me, now, name_of(store))
        except ClaimHeld as exc:
            _audit(store, "request.refused", req, {"holder": exc.held_by["employee"], "to": to})
            raise
        _audit(store, "request.claimed", req, {"lease_lost": got.get("lease_lost"), "to": to})
        return req
    finally:
        conn.close()


def sent(store, req, now=None):
    conn = connect(store.home, now)
    try:
        followed_up(conn, req, _me(store), now)
    finally:
        conn.close()


def end_session(store, run, now=None) -> list:
    """Session end: each shared request in the run that this home saw but doesn't hold gets a stand-down
    (session_ended_not_holder), once. Best effort, audited."""
    cfg = _humans(store)
    events = [e for e in run.get("events") or [] if cfg is not None and is_request(e, cfg)]
    if not events:
        return []
    done = []
    try:
        conn = connect(store.home, now)
        try:
            me = _me(store)
            for event in events:
                req, _sender = request_of(conn, me, event["id"])
                if not req or req in done or not shared(conn, req):
                    continue
                row = _claim_row(conn, req)
                if row is not None and row["holder"] == me:
                    continue
                if stand_down(conn, req, me, SESSION_ENDED, now):
                    done.append(req)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        _audit(store, "request.end_failed", run["id"], {"error": type(exc).__name__})
    return done


def annotate(store, events, now=None) -> list:
    """Snapshot: events of a shared request carry request {state, holder, holder_name, until, shared, stood_down}."""
    cfg = _humans(store)
    if cfg is None or not any(is_request(e, cfg) for e in events or []):
        return events
    path = ledger_path(store.home)
    if not path.exists():
        return events
    try:
        conn = connect(store.home, now)
    except Exception:  # noqa: BLE001 - a broken ledger must not block the snapshot
        return events
    try:
        me, name = _me(store), name_of(store)
        out = []
        for event in events:
            req = request_of(conn, me, event["id"])[0] if is_request(event, cfg) else None
            info = state(conn, req, now) if req else None
            if info and info["shared"]:
                event = dict(event, request={
                    "state": info["state"] if info.get("live") or info["state"] == FOLLOWED_UP else None,
                    "holder": info["holder"] if info.get("live") else None,
                    "holder_name": name(info["holder"]) if info.get("live") else None,
                    "until": info.get("until") if info.get("live") else None,
                    "shared": True, "seen_by": info["seen_by"], "stood_down": info["stood_down"]})
            out.append(event)
        return out
    finally:
        conn.close()


def _event_req(store, conn, event_id):
    req, _sender = request_of(conn, _me(store), event_id)
    if req is None:
        raise ValueError("%s is not a human request this home received." % event_id)
    return req


def tool_claim(store, event_id, now=None) -> dict:
    conn = connect(store.home, now)
    try:
        req = _event_req(store, conn, event_id)
        got = claim(conn, req, _me(store), now, name_of(store))
        _audit(store, "request.claimed", req, {"lease_lost": got.get("lease_lost"), "early": True})
        return {"event_id": event_id, "holder": got["holder"], "state": got["state"], "until": got["until"],
                "shared": shared(conn, req)}
    finally:
        conn.close()


def tool_stand_down(store, event_id, reason, now=None) -> dict:
    conn = connect(store.home, now)
    try:
        req = _event_req(store, conn, event_id)
        new = stand_down(conn, req, _me(store), reason, now)
        _audit(store, "request.stood_down", req, {"reason": reason})
        return {"event_id": event_id, "stood_down": True, "already": not new}
    finally:
        conn.close()


CROSS_HOST = "hand-off across hosts isn't supported yet"


def _no_cross_host_hand_off(store, conn, req, to_employee, now=None):
    """C2 e4 (Codex): with claims_via set, a hand-off is refused, never recorded here only, when the holder, the
    ledger (the coordinator) or the new holder is on another host."""
    employee = via(store)
    if not employee:
        return
    row = _claim_row(conn, req)
    if row is not None and _live(row, _now(now)) and not _here(store, row["holder"]):
        raise ValueError("The holder is on another host; %s." % CROSS_HOST)
    if not _here(store, employee):
        raise ValueError("Claims for this request are kept on another host (the coordinator %s); %s."
                         % (employee, CROSS_HOST))
    if not _here(store, to_employee):
        raise ValueError("%s is on another host; %s." % (to_employee, CROSS_HOST))


def tool_hand_off(store, event_id, to_employee, now=None) -> dict:
    conn = connect(store.home, now)
    try:
        req = _event_req(store, conn, event_id)
        _no_cross_host_hand_off(store, conn, req, to_employee, now)
        if to_employee not in seen_by(conn, req):
            from . import roster
            try:
                people = roster.company_state_for_home(store.home)["people"]
            except Exception:  # noqa: BLE001
                people = {}
            if (people.get(to_employee) or {}).get("kind") != "employee":
                raise ValueError("%s is not an employee who saw this request or one on the company roster."
                                 % to_employee)
        row = hand_off(conn, req, _me(store), to_employee, now)
        _audit(store, "request.handed_off", req, {"to": to_employee})
        return {"event_id": event_id, "holder": row["holder"], "holder_name": name_of(store)(row["holder"]),
                "state": row["state"], "until": row["until"]}
    finally:
        conn.close()


def lookout_lines(root, since_hours=24, now=None, name=None) -> list:
    """One line per shared request in the last 24 h (no body): sender, channel, received, holder, stood down.
    root is the host root (the parent of every home)."""
    path = Path(root) / "requests" / "claims.sqlite3"
    if not path.exists():
        return []
    now_dt = _now(now)
    name = name or (lambda e: e)
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cut = _stamp(now_dt - timedelta(hours=since_hours))
        rows = conn.execute("SELECT req, MIN(at) AS at, sender, source, COUNT(DISTINCT employee) AS n FROM seen"
                            " WHERE at >= ? GROUP BY req HAVING n >= 2 ORDER BY at DESC", (cut,)).fetchall()
        out = []
        for r in rows:
            c = conn.execute("SELECT * FROM claims WHERE req=?", (r["req"],)).fetchone()
            down = [x["employee"] for x in conn.execute(
                "SELECT employee FROM log WHERE req=? AND what='stood_down' ORDER BY at", (r["req"],))]
            live = c is not None and (c["state"] == FOLLOWED_UP or _parse(c["until"]) > now_dt)
            out.append({"sender": r["sender"], "channel": (r["source"] or "").split(":")[0], "received": r["at"],
                        "state": c["state"] if live else None, "holder": name(c["holder"]) if live else None,
                        "since": c["since"] if live else None, "at": c["at"] if live else None,
                        "stood_down": [name(e) for e in down]})
        return out
    finally:
        conn.close()


# ---- MCP tools ---------------------------------------------------------------------------------------------------

def _tool(name, description, properties, required):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": list(required),
                            "additionalProperties": False}}


_EVENT = {"type": "string", "description": "The human's message event in your home (its event ID)."}
TOOLS = [
    _tool("request_claim", "Claim a human request that reached several employees before you follow it up, so "
          "nobody sends a parallel follow-up. A follow-up (message_send/question_ask replying to it, or to its "
          "sender) claims it anyway; this claims early. Refused with held_by when a colleague holds it.",
          {"event_id": _EVENT}, ["event_id"]),
    _tool("request_stand_down", "Record that you are leaving a shared human request to whoever holds it. The "
          "holder hands off (request_hand_off) instead.",
          {"event_id": _EVENT, "reason": {"type": "string", "description": "Why you stand down."}},
          ["event_id", "reason"]),
    _tool("request_hand_off", "Hand a shared human request you hold to another employee (one who saw it, or one "
          "on the company roster). They become the holder; you can no longer follow it up.",
          {"event_id": _EVENT, "to_employee": {"type": "string", "description": "The new holder's employee ID."}},
          ["event_id", "to_employee"]),
]
NAMES = {t["name"] for t in TOOLS}
MUTATIONS = set(NAMES)


def call(store, name, arguments):
    if name == "request_claim":
        return tool_claim(store, arguments["event_id"])
    if name == "request_stand_down":
        return tool_stand_down(store, arguments["event_id"], arguments["reason"])
    if name == "request_hand_off":
        return tool_hand_off(store, arguments["event_id"], arguments["to_employee"])
    raise ValueError("Unknown tool: %s" % name)


# ---- C2: across hosts (claims_via, the coordinator's ledger as a hop; relay kind `claim`) -------------------------
#
# The relay client tells every home which employee coordinates (`channel claims-via`). On the coordinator's host the
# C1 gate applies and also records unshared follow-ups (e2). On any other host a follow-up to a human request waits
# in the outbox (`awaiting_claim`; channel pending/claim skip it) until the coordinator answers: granted -> sent;
# held_by -> cancelled, stood down, one notice; no answer within the client's wait -> released, claim_unconfirmed.

VIA_KEY = "claims_via"
_MESSAGE = re.compile(r"^message-[0-9a-f]{32}$")
_KEY = re.compile(r"^[0-9a-f]{64}$")
REMOTE_STOOD_DOWN = "held_by_remote"


def _meta(store):
    store.db.execute("CREATE TABLE IF NOT EXISTS capture_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    return store.db


def via(store):
    """The coordinator employee this home's relay client last named, or None."""
    import json
    row = _meta(store).execute("SELECT v FROM capture_meta WHERE k=?", (VIA_KEY,)).fetchone()
    try:
        value = json.loads(row[0]).get("employee") if row is not None else None
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def _here(store, employee) -> bool:
    from . import asks
    return employee == _me(store) or employee in asks.hosted_members(store)


def set_via(store, employee) -> dict:
    """channel claims-via: keep the client's coordinator (None clears it). Rewritten only when it changes."""
    import json
    from .ids import EMPLOYEE_ID
    if employee is not None and (not isinstance(employee, str) or not EMPLOYEE_ID.fullmatch(employee)
                                 or employee != employee.strip()):
        raise ValueError("claims_via must be an employee ID (employee-<32 hex>).")
    if via(store) != employee:
        with store._tx():
            if employee is None:
                store.db.execute("DELETE FROM capture_meta WHERE k=?", (VIA_KEY,))
            else:
                store.db.execute("INSERT INTO capture_meta(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET "
                                 "v=excluded.v", (VIA_KEY, json.dumps({"employee": employee, "at": _stamp(_now())})))
            store._audit("request.claims_via", employee or "none", {"employee": employee})
    return {"claims_via": employee, "here": bool(employee) and _here(store, employee)}


def coordinator_host(store) -> bool:
    employee = via(store)
    return bool(employee) and _here(store, employee)


def hold_for(store, to, in_reply_to=None, now=None):
    """The awaiting_claim record for a follow-up on a host whose coordinator is elsewhere, or None. e1: any human
    request, shared here or not, because only the coordinator knows whether another host got it too."""
    employee = via(store)
    if not employee or _here(store, employee) or not ledger_path(store.home).exists():
        return None
    conn = connect(store.home, now)
    try:
        req = target(store, conn, to, in_reply_to, now, require_shared=False)
        if req is None:
            return None
        row = conn.execute("SELECT k1, k2, at FROM seen WHERE employee=? AND req=? ORDER BY at LIMIT 1",
                           (_me(store), req)).fetchone()
        if row is None:
            return None
        return {"req": req, "k1": row["k1"], "k2": row["k2"], "at": row["at"], "via": employee}
    finally:
        conn.close()


def claims_out(store) -> list:
    """channel claims-out: one line per held row. Keys and IDs only, never a body."""
    out = []
    for message in store._all("messages"):
        hold = message.get("awaiting_claim")
        if not hold or message.get("cancelled") or message.get("dropped"):
            continue
        line = {"v": 1, "message_id": message["id"], "at": hold["at"], "via": hold.get("via")}
        for k in ("k1", "k2"):
            if hold.get(k):
                line[k] = hold[k]
        out.append(line)
    out.sort(key=lambda line: line["at"])
    return out


def _stamp_ok(value) -> bool:
    try:
        _parse(value)
        return True
    except (TypeError, ValueError):
        return False


def claim_in(store, item, now=None) -> dict:
    """channel claim-in (the coordinator): a remote employee's claim. The claimant is recorded as having seen the
    request (so it counts toward shared), then C1's claim() decides: granted (and followed_up, since the held row
    goes out next) or held_by."""
    from .ids import EMPLOYEE_ID
    if not isinstance(item, dict):
        raise ValueError("a claim line is an object")
    claimant, ref, at = item.get("claimant"), item.get("ref"), item.get("at")
    if not isinstance(claimant, str) or not EMPLOYEE_ID.fullmatch(claimant) or claimant == _me(store):
        raise ValueError("claimant must be another employee's ID")
    if not isinstance(ref, str) or not _MESSAGE.fullmatch(ref):
        raise ValueError("ref must be the claimant's message id")
    found = {k: item.get(k) for k in ("k1", "k2") if item.get(k) is not None}
    if not found or any(not isinstance(v, str) or not _KEY.fullmatch(v) for v in found.values()):
        raise ValueError("k1 and/or k2 must be sha256 hex")
    if not isinstance(at, str) or not _stamp_ok(at):
        raise ValueError("at must be a timestamp like 2026-12-10T08:00:00.000000Z")
    if via(store) != _me(store):
        raise ValueError("this home is not the claims coordinator (claims-via names %s)" % (via(store) or "nobody"))
    conn = connect(store.home, now)
    try:
        req = _record_seen(conn, claimant, ref, "", "relay", found.get("k1"), found.get("k2"), at)
        try:
            got = claim(conn, req, claimant, now, name_of(store))
        except ClaimHeld as exc:
            held = {k: exc.held_by[k] for k in ("employee", "until", "state")}
            _audit(store, "request.remote_refused", req, {"claimant": claimant, "holder": held["employee"]})
            return {"v": 1, "ref": ref, "result": "held_by", "held_by": held}
        followed_up(conn, req, claimant, now)
        _audit(store, "request.remote_claimed", req, {"claimant": claimant, "lease_lost": got.get("lease_lost")})
        return {"v": 1, "ref": ref, "result": "granted"}
    finally:
        conn.close()


def _held_shape(value) -> bool:
    from .ids import EMPLOYEE_ID
    return (isinstance(value, dict) and set(value) == {"employee", "until", "state"}
            and isinstance(value["employee"], str) and bool(EMPLOYEE_ID.fullmatch(value["employee"]))
            and _stamp_ok(value["until"]) and value["state"] in (CLAIMED, FOLLOWED_UP))


def _mirror_holder(conn, req, me, held, now=None):
    """Member host: the coordinator says held_by. Its answer is the truth for this request, so the local claim row
    names the remote holder, and this employee's stand-down is logged."""
    stamp = _stamp(_now(now))

    def run():
        conn.execute("INSERT INTO claims(req,holder,state,since,until,at) VALUES (?,?,?,?,?,?) ON CONFLICT(req) DO "
                     "UPDATE SET holder=excluded.holder, state=excluded.state, since=excluded.since,"
                     " until=excluded.until, at=excluded.at",
                     (req, held["employee"], held["state"], stamp, held["until"], stamp))
        if not conn.execute("SELECT 1 FROM log WHERE req=? AND employee=? AND what='stood_down'",
                            (req, me)).fetchone():
            conn.execute("INSERT INTO log(req,employee,what,reason,other,at) VALUES (?,?,?,?,?,?)",
                         (req, me, "stood_down", REMOTE_STOOD_DOWN, held["employee"], stamp))
    _tx(conn, run)


def claim_result(store, item, now=None) -> dict:
    """channel claim-result (member host): granted -> the row is released and sent; held_by -> cancelled (never
    sent), stood down, one notice to this employee; unconfirmed -> released with claim_unconfirmed (c5)."""
    from .store import ChannelError, timestamp
    if not isinstance(item, dict) or item.get("result") not in ("granted", "held_by", "unconfirmed"):
        raise ChannelError("bad_line", "result must be granted, held_by or unconfirmed")
    held = item.get("held_by")
    if (item["result"] == "held_by") != (held is not None) or (held is not None and not _held_shape(held)):
        raise ChannelError("bad_line", "held_by {employee, until, state} goes with result held_by only")
    mid = item.get("message_id")
    if not isinstance(mid, str) or not _MESSAGE.fullmatch(mid):
        raise ChannelError("bad_line", "message_id must be a message id")
    with store._tx():
        message = store._find("messages", mid)
        if message is None:
            raise ChannelError("unknown_message", "No message %s." % mid)
        if message.get("claim_result"):
            return {"v": 1, "message_id": mid, "result": "duplicate"}
        hold = message.get("awaiting_claim")
        if not hold:
            raise ChannelError("invalid_state", "Message %s is not waiting for a claim." % mid)
        at = timestamp()
        message.pop("awaiting_claim")
        message["claim_result"] = dict(result=item["result"], at=at, via=hold.get("via"))
        if item["result"] == "held_by":
            message["cancelled"] = dict(by="claim", at=at, reason="held_by", holder=held["employee"])
            out = "cancelled"
            name = name_of(store)(held["employee"])
            key = "claim-held:" + mid
            body = ("%s is on it, so your follow-up %s to %s was not sent. %s" % (
                name, mid, message.get("to"), refusal_text(name).split(". ", 1)[1]))
            event = store._event(dict(sender="runtime", body=body, kind="claim_held", source="runtime",
                                      external_id=key, thread=None, reply_to=None, work_id=message.get("work_id"),
                                      message_id=mid))
            store._key("notice", key, dict(message_id=mid), event["id"])
        elif item["result"] == "unconfirmed":
            message["claim_unconfirmed"] = dict(reason="coordinator_silent", at=at)
            out = "released"
        else:
            out = "granted"
        store._save("messages", message, "message.claim_" + out)
    conn = connect(store.home, now)
    try:
        me = _me(store)
        if item["result"] == "held_by":
            _mirror_holder(conn, hold["req"], me, held, now)
        else:
            try:
                claim(conn, hold["req"], me, now)
                followed_up(conn, hold["req"], me, now)
            except ClaimHeld:
                pass   # a colleague here took it meanwhile; the coordinator's grant already decided this send
    finally:
        conn.close()
    _audit(store, "request.claim_result", hold["req"], {"message_id": mid, "result": item["result"]})
    return {"v": 1, "message_id": mid, "result": out}
