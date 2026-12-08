"""D2c-2 home_read: read another employee's memories, self notes and work list under the owner's preset.

Design reviews/distribution/P0-r1-addendum.md (D2c-2) with Codex rulings B3, B5 and C5 (question-6069df46):

- The action is ``home.read`` {homes, parts}. Parts are a subset of ``authority.HOME_READ_PARTS`` (memories, self,
  works). Events (the messages people sent that employee), private views and the outbox are never readable: no
  scope can name them and this module's SQLite authorizer refuses their tables.
- Only the owner's preset root carries it (B5/C5): a root citing human words can't, a delegation child can't, and
  ``authority.covering`` skips any other root.
- Every read is authorized by ``authority.require`` (an ``authority.used`` / ``authority.refused`` row in the
  reader's home), then re-checked inside ``authority.fenced_file`` (the run is still running, the preset is not
  retracted or inert) together with a mandatory ``authority.read`` receipt in the target home. If the receipt
  can't be written, nothing is read.
- The target is opened read-only (``sqlro.connect_ro``) with an authorizer that allows only identity, memories,
  works and the self rows of roster_log (``inside.SELF_QUERY``). Every text returned has passed ``inside.mask``.
- Work descriptions and notes are left out: each employee is told they never leave its home (the work_put contract).
- A home doesn't read itself through this tool (its own memory tools do that, and the fenced re-check holds the
  reader's own database).
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import authority, inside, sqlro

NAMES = ("home_read",)
ACTION = "home.read"
RECEIPT = "authority.read"
LIMIT = 50
MAX_LIMIT = 200
MAX_BYTES = 32000
SELF_CHARS = 12000
TABLES = ("identity", "memories", "works")
CLOSED = ("done", "cancelled")
WORK_FIELDS = ("id", "title", "status", "priority", "origin", "waiting_for", "wake_at", "created_at", "updated_at")

TOOLS = [{
    "name": "home_read",
    "description": "Read another employee's memories, self notes and work list, read-only. Needs the owner's "
                   "'super' preset (home.read); every read is audited in your home and in theirs. Their private "
                   "views of colleagues, the messages people sent them and their outbox are never readable, and work "
                   "descriptions and notes stay in their home. Memories come newest first; filter with query "
                   "(every word must appear) and since. Texts that look like secrets show as [hidden].",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["employee"], "properties": {
        "employee": {"type": "string", "description": "Their ID, name or alias in the company roster."},
        "parts": {"type": "array", "items": {"type": "string", "enum": list(authority.HOME_READ_PARTS)},
                  "description": "Which parts to read (default all: memories, self, works)."},
        "query": {"type": "string", "description": "Memories only: every word must appear (case-insensitive)."},
        "since": {"type": "string", "description": "Memories only: created at or after this ISO time."},
        "include_superseded": {"type": "boolean", "description": "Memories: include replaced ones (default no)."},
        "include_closed": {"type": "boolean", "description": "Works: include done and cancelled (default no)."},
        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT,
                  "description": "At most this many memories and this many works (default %d)." % LIMIT},
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": MAX_BYTES,
                      "description": "Byte budget of the result (default and most %d)." % MAX_BYTES},
    }},
}]


class HomeReadError(ValueError):
    def __init__(self, code, message):
        super().__init__("%s: %s" % (code, message))
        self.code = code


def _authorizer(action, arg1, arg2, dbname, source):
    """Only TABLES and the four roster_log columns inside.SELF_QUERY reads; no write of any kind."""
    if action == sqlite3.SQLITE_READ:
        if arg1 == inside.ROSTER_LOG:
            return sqlite3.SQLITE_OK if arg2 in inside.ROSTER_COLUMNS else sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK if arg1 in TABLES else sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def connect(home):
    path = Path(home) / "state.sqlite3"
    if not path.is_file():
        raise HomeReadError("no_home", "%s has no state database" % home)
    conn = sqlro.connect_ro(path)
    conn.set_authorizer(_authorizer)
    return conn


def _rows(conn, table):
    if table not in TABLES:
        raise HomeReadError("not_readable", "table not readable here: %s" % table)
    out = []
    for (data,) in conn.execute("SELECT data FROM %s ORDER BY rowid" % table):
        try:
            value = json.loads(data)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def _size(value):
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _work(w):
    out = {k: (inside.mask(w.get(k)) if isinstance(w.get(k), str) and k in ("title", "waiting_for") else w.get(k))
           for k in WORK_FIELDS}
    out["evidence_count"] = len(w.get("evidence") or [])
    return out


def _matches(m, words):
    text = " ".join(str(m.get(k) or "") for k in ("subject", "predicate", "value", "source")).lower()
    return all(w in text for w in words)


def read_home(home, parts, *, query=None, since=None, include_superseded=False, include_closed=False,
              limit=LIMIT, max_bytes=MAX_BYTES):
    """The whitelisted, masked parts of one home (no authorization here: call() authorizes)."""
    conn = connect(home)
    try:
        identities = _rows(conn, "identity")
        memories = _rows(conn, "memories")
        works = _rows(conn, "works") if "works" in parts else []
        rows = inside.self_rows(conn) if "self" in parts else None
    except sqlite3.DatabaseError as exc:
        raise HomeReadError("unreadable", type(exc).__name__)
    finally:
        conn.close()
    ident = identities[0] if identities else {}
    out = {"employee": ident.get("id"), "name": inside.mask(ident.get("name")), "parts": sorted(parts)}
    if "self" in parts:
        if rows:
            text, live = inside.live_self(ident, rows, memories), True
        else:
            text, _at = inside.self_file(home)
            live = False
        text = text or ""
        out["self"] = {"text": text[:SELF_CHARS], "live": live, "cut": len(text) > SELF_CHARS}
    if "works" in parts:
        chosen = [w for w in works if include_closed or w.get("status") not in CLOSED]
        chosen.sort(key=lambda w: w.get("updated_at") or "", reverse=True)
        out["works"] = [_work(w) for w in chosen[:limit]]
        out["works_more"] = max(0, len(chosen) - limit)
    if "memories" in parts:
        words = [w for w in (query or "").lower().split() if w]
        chosen = [m for m in memories if (include_superseded or not m.get("superseded_by"))
                  and (not since or (m.get("created_at") or "") >= since) and _matches(m, words)]
        chosen.sort(key=lambda m: m.get("created_at") or "", reverse=True)
        out["memories"], out["memories_more"] = [], 0
        budget = max_bytes - _size(out)
        for i, m in enumerate(chosen[:limit]):
            item = inside._clean(m)
            cost = _size(item) + 2
            if out["memories"] and cost > budget:
                out["memories_more"] = len(chosen) - i
                break
            out["memories"].append(item)
            budget -= cost
        else:
            out["memories_more"] = max(0, len(chosen) - limit)
    return out


def _receipt(target, warrant, tid, parts):
    """The mandatory target-side receipt (raises: no receipt, no read)."""
    from .store import Store
    row = dict(authority.receipt(warrant), what=warrant["what"], target=tid, parts=sorted(parts))
    with Store(Path(target)) as s:
        s.audit_note(RECEIPT, warrant["delegation"], row)


def call(store, run_id, name, arguments, env=None):
    if name != "home_read":
        raise ValueError("Unknown tool: %s" % name)
    from . import roster
    home = Path(store.home).resolve()
    parts = list(authority.HOME_READ_PARTS) if arguments.get("parts") is None else arguments["parts"]
    if not parts or len(set(parts)) != len(parts) or set(parts) - set(authority.HOME_READ_PARTS):
        raise HomeReadError("bad_parts", "parts is a non-empty subset of %s without duplicates"
                            % (authority.HOME_READ_PARTS,))
    state = roster.company_state_for_home(home)
    hit = roster.resolve(state, arguments["employee"])
    target = authority.home_of(roster.root_of_home(home), hit["id"]) if hit["id"] else None
    if target is None:
        raise HomeReadError("unknown_employee", "%r is not an employee with a home in this company"
                            % arguments["employee"])
    if authority.same_home(target, home):
        raise HomeReadError("self_target", "home_read reads another employee; use your own memory tools")
    tid = hit["id"]
    if env is None:
        if not run_id:  # no run means no session; never fall through to the owner actor
            raise HomeReadError("not_a_session", "home_read runs inside an employee session")
        # The MCP server knows its own run and home: the actor comes from them, not the inherited environment.
        env = {authority.SESSION_ENV: run_id, authority.HOME_ENV: str(home)}
    what = "home read %s %s" % (tid, ",".join(sorted(parts)))
    res = authority.require(
        ACTION, home=str(home), target_home=str(target), what=what, env=env,
        extra={"target": tid, "parts": sorted(parts)},
        check=lambda sc: authority.homes_cover(sc.get("homes", []), str(target), str(home))
        and set(parts) <= set(sc.get("parts", [])))
    warrant = res["warrant"]
    if warrant is None:  # an owner actor (no run): this tool is for sessions only
        raise HomeReadError("not_a_session", "home_read runs inside an employee session")

    def body():
        _receipt(target, warrant, tid, parts)
        return read_home(target, parts, query=arguments.get("query"), since=arguments.get("since"),
                         include_superseded=bool(arguments.get("include_superseded")),
                         include_closed=bool(arguments.get("include_closed")),
                         limit=arguments.get("limit", LIMIT), max_bytes=arguments.get("max_bytes", MAX_BYTES))
    out = authority.fenced_file(warrant, body)
    out["delegation"] = warrant["delegation"]
    return out
