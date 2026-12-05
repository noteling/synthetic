"""Inside view S1: what an employee has learned, on Lookout, opt-in (`web --inside`; docs/lookout.md "Inside").

Design reviews/inside/P0.md r0, Codex GO with rulings Q1-Q5. This module is the only part of Lookout that opens a
home's ``state.sqlite3``. It opens it read-only (``sqlro.connect_ro``) and reads only the tables in ``TABLES``
(identity, memories, entities) plus four columns of ``roster_log``, enforced by a SQLite authorizer on the
connection, so events, the outbox, runs and works can't be read through it. ``roster_log`` holds both the self notes
and the private views; it is read by one constant query, ``SELF_QUERY``, whose ``kind='self'`` row filter keeps the
views out (a row filter, not a table grant: Codex ruling on question-ef78cda2). The self file is rendered from those
rows with the engine's own ``roster.render_self``, so the page shows what each session gets. Only a home with no
self rows falls back to ``roster/self.md`` on disk (never ``roster/views/``). It also reads ``prompt.local.md``; the
company host rules and profiles come from the company log Lookout already reads. Every text it returns has passed ``mask`` (satchel's secret patterns), so a secret that slipped into
a memory is not shown. Nothing is cached or written.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import re

from . import brain, roster, satchel, sqlro

TABLES = ("identity", "memories", "entities")  # Codex Q1: the whitelist _rows may read
ROSTER_LOG = "roster_log"
ROSTER_COLUMNS = ("seq", "kind", "at", "body")  # the authorizer refuses its other columns (id, author, run)
# The only query on roster_log. The kind filter is part of the constant, never a parameter: views stay out.
SELF_QUERY = "SELECT seq, kind, at, body FROM roster_log WHERE kind='self'"
_ENTRY = "ro-%032d"  # same length as a real entry ID ("ro-" + 32 hex), so render_self trims at the same lines
_ENTRY_TAG = re.compile(r" \[ro-[0-9a-f]{32}\]$", re.M)
SELF_FILE = ("roster", "self.md")
HIDDEN = "[hidden]"
WORKING_CONTEXT = "working_context"  # routines.WORKING_CONTEXT, kept literal so this module imports no engine code
HOW_KINDS = ("procedure", "preference")


URL_FILE = "lookout-inside-url"  # default re-fetch file under the homes root (Codex Q2)


def new_token():
    """A fresh Inside token for one Lookout start (kept in the server's memory; printed and written to the URL file)."""
    import secrets
    return secrets.token_urlsafe(24)


def write_url(path, url):
    """Write the Inside URL to ``path`` with mode 0600, replacing it atomically, so the owner can re-read it without
    a restart. The same OS user can still read it (docs/lookout.md "Inside")."""
    import os
    path = Path(path)
    tmp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (url + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))


class InsideError(Exception):
    """A home whose database can't be read for the Inside page."""


def mask(text):
    """Replace satchel's secret hits in text with [hidden] (Codex Q5: the render-time mask is in S1)."""
    if not isinstance(text, str) or not text:
        return "" if text is None else str(text)
    hits = satchel.detect(text)
    if not hits:
        return text
    out, last = [], 0
    for start, end, _kind in hits:
        out.append(text[last:start])
        out.append(HIDDEN)
        last = end
    out.append(text[last:])
    return "".join(out)


def _authorizer(action, arg1, arg2, dbname, source):
    """Deny every read outside TABLES and ROSTER_COLUMNS of roster_log, and every write; SELECT itself and functions
    are allowed. SQLite authorizes tables and columns, not rows: the self-only row filter is SELF_QUERY's."""
    if action == sqlite3.SQLITE_READ:
        if arg1 == ROSTER_LOG:
            return sqlite3.SQLITE_OK if arg2 in ROSTER_COLUMNS else sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK if arg1 in TABLES else sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def connect(home):
    """A read-only connection to ``<home>/state.sqlite3`` that can read only TABLES."""
    path = Path(home) / "state.sqlite3"
    if not path.is_file():
        raise InsideError("no state database")
    conn = sqlro.connect_ro(path)
    conn.set_authorizer(_authorizer)
    return conn


def _rows(conn, table):
    if table not in TABLES:
        raise InsideError("table not readable here: %s" % table)
    out = []
    for (data,) in conn.execute("SELECT data FROM %s ORDER BY rowid" % table):
        try:
            value = json.loads(data)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def _clean(memory):
    """The whitelisted, masked fields of one memory."""
    return {"id": memory.get("id"), "subject": mask(memory.get("subject")), "predicate": mask(memory.get("predicate")),
            "value": mask(memory.get("value") if isinstance(memory.get("value"), str) else
                          ("" if memory.get("value") is None else str(memory.get("value")))),
            "kind": memory.get("kind"), "source": mask(memory.get("source")), "created_at": memory.get("created_at"),
            "replaces": memory.get("replaces"), "superseded_by": memory.get("superseded_by")}


def self_rows(conn):
    """roster_log entries of kind 'self' (SELF_QUERY), shaped for roster.private_fold, or None when the home has no
    roster_log table (an old home)."""
    try:
        rows = conn.execute(SELF_QUERY).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return None
        raise
    out = []
    for seq, kind, at, body in rows:
        try:
            value = json.loads(body)
        except ValueError:
            continue
        if kind == "self" and isinstance(value, dict):
            out.append({"seq": seq, "id": _ENTRY % seq, "kind": kind, "at": at, "run": None, "body": value})
    return out


def live_self(ident, rows, memories):
    """The self file as a session gets it (Store.roster_rendered's "self"), entry IDs left out, masked."""
    state = roster.private_fold(rows)
    mine = [m for m in memories if m.get("subject") == ident.get("id")]
    mine.sort(key=lambda m: m.get("created_at", ""), reverse=True)
    return mask(_ENTRY_TAG.sub("", roster.render_self(ident, state, mine)))


def self_file(home):
    """(text, written_at) of the self file on disk, masked, or (None, None). Only ``roster/self.md``; never
    ``roster/views/``. Used only for a home with no self rows in roster_log: the disk copy is rewritten only by the
    roster CLI, so it can be much older, and written_at (its mtime, UTC) says how old."""
    path = Path(home).joinpath(*SELF_FILE)
    try:
        text = path.read_text(encoding="utf-8")
        at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, UnicodeDecodeError):
        return None, None
    return mask(text), at


def standing_rules(home, company_state):
    """[(label, text)] the host rules in force for this home, masked: the company host.rules policy from the
    already-folded company log, then the home's prompt.local.md (as brain.host_rules orders them)."""
    rules = []
    pol = (company_state or {}).get("policies", {}).get(brain.HOST_RULES_POLICY)
    if pol and str(pol.get("text", "")).strip():
        rules.append(("Company rule for every home", mask(str(pol["text"]).strip())))
    local = Path(home) / brain.HOST_RULES
    try:
        text = local.read_text(encoding="utf-8").strip() if local.is_file() else ""
    except (OSError, UnicodeDecodeError):
        text = ""
    if text:
        rules.append(("This home's own rules", mask(text)))
    return rules


def read(home, company_state=None):
    """Everything the S1 page shows for one home, whitelisted and masked.

    {identity {id, name, role, purpose}, profile (company profile or None), rules [(label, text)],
     working_context {value, created_at, replaced_at} or None, how [memory, newest first],
     self_file {text, at, live} (live: rendered from roster_log self rows, at = newest note; else the disk copy and
     its mtime),
     counts {active, superseded, by_kind}}"""
    conn = connect(home)
    try:
        identities = _rows(conn, "identity")
        memories = _rows(conn, "memories")
        rows = self_rows(conn)
    except sqlite3.DatabaseError as exc:
        raise InsideError(type(exc).__name__)
    finally:
        conn.close()
    ident = identities[0] if identities else {}
    me = ident.get("id")
    identity = {"id": me, "name": mask(ident.get("name")), "role": mask(ident.get("role")),
                "purpose": mask(ident.get("purpose"))}
    by_id = {m.get("id"): m for m in memories}
    active = [m for m in memories if not m.get("superseded_by")]
    by_kind = {}
    for m in active:
        by_kind[m.get("kind")] = by_kind.get(m.get("kind"), 0) + 1
    contexts = [m for m in active if m.get("predicate") == WORKING_CONTEXT and m.get("subject") == me]
    working = None
    if contexts:
        current = contexts[-1]
        old = by_id.get(current.get("replaces")) if current.get("replaces") else None
        working = {"value": mask(current.get("value") if isinstance(current.get("value"), str) else str(current.get("value"))),
                   "created_at": current.get("created_at"),
                   "replaced_at": old.get("created_at") if old else None}
    if rows:
        notes = {"text": live_self(ident, rows, memories), "at": max(r["at"] for r in rows), "live": True}
    else:
        text, at = self_file(home)
        notes = {"text": text, "at": at, "live": False}
    how = [_clean(m) for m in active if m.get("kind") in HOW_KINDS]
    how.sort(key=lambda m: m.get("created_at") or "", reverse=True)
    people = (company_state or {}).get("people", {})
    prof = people.get(me) if me else None
    profile = None
    if prof:
        aliases = sorted(a.get("alias") for a in (company_state or {}).get("aliases", {}).values()
                         if a.get("id") == me and a.get("alias"))
        profile = {"name": mask(prof.get("name")), "role": mask(prof.get("role")),
                   "aliases": [mask(a) for a in aliases], "description": mask(prof.get("description") or "")}
    return {"identity": identity, "profile": profile, "rules": standing_rules(home, company_state),
            "working_context": working, "how": how, "self_file": notes,
            "counts": {"active": len(active), "superseded": len(memories) - len(active), "by_kind": by_kind}}


def company_state(root):
    """The company fold for the profiles and host rules (from company/log.jsonl, as Lookout reads it)."""
    from . import lookout
    return lookout.company(root)

