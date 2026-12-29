"""Project memory store (M21 phase 1, step 2): append-only log + materialised fold + JSONL export.

One SQLite file per project at ``<root>/<project>/memory.sqlite3``. Entries are never updated or deleted
(two exceptions, both operator redaction, which leaves a hash tombstone: (1) a source's bytes are emptied;
(2) backlog 27: a post's ``entries.body`` is rewritten in place to an empty placeholder that keeps
``reply_to``, and any ``keys.payload`` holding the post is replaced by its sha256). Redaction covers this
project DB and its log.jsonl only; copies already fed into homes as ``board:<p>`` events are not touched.
After every committed batch the full fold (``projectlog.fold``) is materialised into the ``state`` table in
the same transaction; test 9 asserts that a fresh re-fold equals it. Reads accept ``as_of`` (a log seq).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .projectlog import (ASK_KINDS, ASK_LEVELS, ASK_STEP_KINDS, BACKLOG_ORIGINS, BACKLOG_STATUSES, CLAIM_RELS,
                         ENTRY_KINDS, FOLD_CODE, SOURCE_ROLES, fold, split_ref)
from .projectstore import SCHEMA, SqliteProjectBackend  # noqa: F401 (SCHEMA re-exported for older importers)

# Backlog 60: name of the state row that records which fold code wrote the rest (never a fold key).
FOLD_STAMP = "__fold_code__"
QUOTE_MAX = 65536
EXCERPT_GET = 2048
EXCERPT_FLOOR = 512
CHUNK_MAX = 4096
GET_BUDGET = 8192
LESSON_TEXT_GET = 600
LESSON_NOTE_GET = 200
MAX_CLAIMS = 8
CLAIM_TEXT_MAX = 300
TITLE_MAX = 120
SCOPE_MAX = 300
MAX_RELATIONS = 16
AS_OF_CAP = 20000
OPERATOR_KINDS = ("redact", "binding")
EXPORT_TMP = ".log.jsonl.tmp"  # a full rewrite of log.jsonl before it takes the name; written under the export lock

GRANT_MODES = ("read", "post", "write")
GRANT_RANK = {"read": 0, "post": 1, "write": 2}
# M27 (iv): kinds a `post` grant may append; everything else needs write.
POST_KINDS = ("post", "backlog", "considered")
POST_TOPIC_MAX = 120
POST_BODY_MAX = 2048
POST_LIST_MAX = 8
BACKLOG_TITLE_MAX = 200
BACKLOG_WAITING_MAX = 200
# Team ask T1: the ask needs a post grant (like board_post); claim, pass and answer need any grant (u3: members are
# every grant holder minus the asker). Lease = the session timeout; the engine passes at session end before that.
ASK_BODY_MAX = 2048
ASK_REASON_MAX = 300
ASK_LEASE_SECONDS = 1800
ASK_NOT_ON_THIS_HOST = "not_on_this_host"  # T1 gap: the asker notes a member with no home on this host as passed
ASK_LEG_FAILED = "leg_failed"  # T2: a routed member whose leg the relay could not deliver (or never got sent)
# T2 r-1 cap (Codex 12-10): a member on the client's routed list with no leg recorded this long after the ask
# is passed as leg_failed. Fixed, = the relay's envelope expiry (relay core.EXPIRE_AFTER, 7 days): the engine
# never talks to the relay, and a leg sent later would be past that expiry anyway (its sent_at is the ask's at).
ASK_ROUTED_CAP_SECONDS = 7 * 24 * 3600


class ProjectError(ValueError):
    """A rejected append or read. ``code`` is a stable machine-readable reason."""

    def __init__(self, code: str, message: str, **detail):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def utf8_cut(data: bytes, limit: int) -> int:
    """Largest n <= limit such that data[:n] ends on a UTF-8 character boundary."""
    n = min(limit, len(data))
    while 0 < n < len(data) and (data[n] & 0xC0) == 0x80:
        n -= 1
    return n


def is_boundary(data: bytes, offset: int) -> bool:
    return 0 <= offset <= len(data) and (offset == len(data) or (data[offset] & 0xC0) != 0x80)


class ProjectStore:
    # Storage P4c: True only on the company server's copy (projectservice), which stamps capture.vouched_by itself.
    server_stamps = False

    # M26: subclasses (roster.CompanyStore) swap the fold and override _validate.
    _fold = staticmethod(fold)
    # Backlog 60: the code ID of ``_fold`` as loaded in this process. The materialised state carries it in a
    # FOLD_STAMP row of the ``state`` table; state() re-folds when the stamp differs or is missing.
    _fold_code = FOLD_CODE

    def __init__(self, path: str | os.PathLike, project: str, backend=None):
        # Storage P1: every row lives in ``self.backend``; this class keeps the rules. Single box = one SQLite
        # file per project, as before. Storage P2: ``backend`` injects another one (Postgres in company mode);
        # ``path`` then only places this host's exports (log.jsonl, view.md).
        self.path = Path(path)
        self.project = project
        if backend is None:
            backend = SqliteProjectBackend(self.path)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)  # the exports' folder (SQLite makes it itself)
        self.backend = backend
        self.export_path = self.path.parent / "log.jsonl"
        self.view_path = self.path.parent / "view.md"

    @property
    def db(self):
        """The SQLite connection of the single-box backend: ATTACH-based fences and warrants (authority.py) and
        tests use it. Not part of the backend contract."""
        return self.backend.conn

    def close(self) -> None:
        self.backend.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ---- log access -------------------------------------------------------------------------
    def entries(self, as_of: int | None = None) -> list[dict]:
        return self.backend.entries(as_of)

    def head_seq(self) -> int:
        return self.backend.head_seq()

    def entries_after(self, after: int) -> list[dict]:
        """Entries with seq > ``after`` (the board scan's read; RemoteProject has the same method)."""
        return [e for e in self.entries() if e["seq"] > after]

    def last_at(self) -> str | None:
        """Time of the newest entry, or None for an empty log."""
        return self.backend.last_at()

    def source_bytes(self, entry_id: str) -> bytes:
        data = self.backend.source_get(entry_id)
        if data is None:
            raise ProjectError("not_found", f"no source entry {entry_id}")
        return data

    def _materialised_rows(self) -> tuple[dict, str | None]:
        st = {name: json.loads(value) for name, value in self.backend.state_rows()}
        return st, st.pop(FOLD_STAMP, None)

    def materialised(self) -> dict:
        return self._materialised_rows()[0]

    def fold_stamp(self) -> str | None:
        """Code ID of the fold that last materialised ``state``; None if written by code without stamps."""
        return self._materialised_rows()[1]

    def state(self, as_of: int | None = None) -> dict:
        head = self.head_seq()
        if as_of is None or as_of >= head:
            # Backlog 60: a long-lived process running older fold code (or code from before stamps, whose
            # DELETE FROM state also drops the stamp) may have appended last. Serve its cache only when it was
            # written by the fold this process runs; otherwise fold in memory. Reads never write the cache;
            # the next append from current code re-materialises it with a matching stamp.
            st, stamp = self._materialised_rows()
            if stamp == self._fold_code:
                return st
            return self._fold(self.entries())
        if as_of < 0:
            raise ProjectError("bad_as_of", "as_of must be >= 0")
        if as_of > AS_OF_CAP:
            raise ProjectError("too_large", f"as_of fold over {AS_OF_CAP} entries")
        return self._fold(self.entries(as_of))

    # ---- append -----------------------------------------------------------------------------
    def append(self, batch: list[dict], *, author: str, run: str | None = None, key: str | None = None,
               operator: bool = False, expected_seq: int | None = None, guard=None,
               fence: str | os.PathLike | None = None, warrant: dict | None = None) -> dict:
        """Append ``batch`` atomically. Each item: {kind, body, bytes?}. Returns {batch, ids, seq_from, seq_to}.

        ``fence`` = path of the caller's employee Store: it is ATTACHed and the run must be ``running`` inside the
        same BEGIN IMMEDIATE transaction (r6 5.1). Non-operator appends need a write grant once grants are on.
        ``guard(conn)`` runs inside the write transaction before validation (test hook).
        """
        if not batch:
            raise ProjectError("empty_batch", "batch has no entries")
        payload = _canon({"author": author, "run": run, "batch": batch_payload(batch)})
        be = self.backend
        if warrant is not None:  # M28 D4: re-check the delegated actor inside this write transaction
            guard = self._warrant_guard(warrant, guard)
            self._warrant_attach(warrant)
        if fence is not None:
            # r6 5.1: the caller's run register is opened before the write transaction, so the run-active check
            # and the project write share one transaction (SQLite: ATTACH before BEGIN IMMEDIATE).
            be.fence_open(fence)
        try:
            self._append_tx(be, batch, payload, author=author, run=run, key=key, operator=operator,
                            expected_seq=expected_seq, guard=guard, fenced=fence is not None)
            result = self._last_result
        finally:
            if fence is not None:
                be.fence_close()
            if warrant is not None:
                self._warrant_detach(warrant)
        if not result.get("replayed"):
            self.export()
        return result

    def _append_tx(self, be, batch, payload, *, author, run, key, operator, expected_seq, guard, fenced):
        be.begin()
        try:
            if fenced:
                self._check_fence(be, author, run)
            elif run and any(item.get("kind") == "post" for item in batch):
                # M27 Q4: a post's run marks it fenced (the board wake event is then auth {channel: board}).
                raise ProjectError("not_fenced", "a post carrying a run must be a fenced append")
            if not operator:
                self._check_grant(be, author, self._need(batch))
            if guard is not None:
                guard(self.db)  # test hook and M28 warrant re-check: SQLite connection inside the transaction
            if key is not None:
                row = be.key_get(key)
                if row is not None:
                    if row[0] != payload and row[0] != _hashed(payload):
                        raise ProjectError("key_conflict", f"key {key} was used with a different payload")
                    be.rollback()
                    out = json.loads(row[1])
                    out["replayed"] = True
                    self._last_result = out
                    return
            head = be.head_seq()
            if expected_seq is not None and expected_seq != head:
                raise ProjectError("stale_seq", "log moved", expected=expected_seq, actual=head)
            existing = self.entries()
            staged = self._validate(existing, batch, author=author, operator=operator)
            batch_id = "batch-" + uuid.uuid4().hex
            at = _now()
            ids = []
            for i, (item, body, data) in enumerate(staged):
                seq = head + 1 + i
                eid = item["id"]
                be.insert_entry(seq, eid, batch_id, item["kind"], author, run, at, _canon(body))
                if data is not None:
                    be.source_put(eid, data)
                if item["kind"] == "redact":
                    _apply_redaction(be, body["target"])
                ids.append(eid)
            self._materialise(be)
            counts: dict[str, int] = {}
            for item, _, _ in staged:
                counts[item["kind"]] = counts.get(item["kind"], 0) + 1
            result = {"batch": batch_id, "ids": ids, "seq_from": head + 1, "seq_to": head + len(ids)}
            be.audit(at, "append", _canon({**result, "author": author, "run": run, "kinds": counts}))
            if key is not None:
                be.key_put(key, payload, _canon(result))
            be.commit()
        except BaseException:
            if be.in_transaction:
                be.rollback()
            raise
        self._last_result = result

    @staticmethod
    def _check_fence(be, author: str, run: str | None) -> None:
        if not run:
            raise ProjectError("not_fenced", "a fenced append needs the session run ID")
        if be.fence_run_status(run) != "running":
            raise ProjectError("run_inactive",
                               "This run is no longer active; stale work cannot modify project memory.", run=run)

    def _members(self, asker: str) -> list[str]:
        """u3: every employee with any grant on this project, minus the asker (sorted, so the ask is stable)."""
        return sorted(g[0] for g in self.backend.grants() if g[0] != asker)

    def _validate_ask(self, kind: str, body: dict, state: dict, author: str, where: str) -> dict:
        """Team ask T1 ledger rules. The clock is read here, inside the append's BEGIN IMMEDIATE, so a claim is
        decided against the live lease atomically across homes."""
        if kind == "ask":
            text = body.get("body")
            if not isinstance(text, str) or not text.strip():
                raise ProjectError("bad_ask", f"{where}: body is required")
            _check_text(text, ASK_BODY_MAX, where, "body")
            level = body.get("level", "normal")
            if level == "urgent":
                raise ProjectError("urgent_needs_a_person", f"{where}: a team ask can't be urgent; ask one person "
                                                            "with question_ask")
            if level not in ASK_LEVELS:
                raise ProjectError("bad_ask", f"{where}: level must be one of {ASK_LEVELS}")
            for f in ("origin_event", "work_id"):
                if body.get(f) is not None and not isinstance(body[f], str):
                    raise ProjectError("bad_ask", f"{where}: {f} must be a string")
            members = self._members(author)
            if not members:
                raise ProjectError("no_members", f"{where}: project {self.project} has nobody else to ask")
            return dict(body, level=level, members=members)
        ask = state["asks"].get(body.get("ask") or "")
        if ask is None:
            raise ProjectError("unknown_ask", f"{where}: {body.get('ask')!r} is not a team ask")
        if kind == "ask_close":
            if author != ask["asker"]:
                raise ProjectError("not_asker", f"{where}: only the asker withdraws a team ask")
            if ask["state"] in ("answered", "closed"):
                raise ProjectError("ask_final", f"{where}: {ask['id']} is already {ask['state']}", state=ask["state"])
            _check_text(body.get("reason") or "", ASK_REASON_MAX, where, "reason")
            return body
        if kind == "ask_leg":
            return self._validate_leg(body, ask, author, where)
        if kind == "ask_pass" and "member" in body:
            if (body.get("member") in ask.get("legs", {}) and body.get("reason") != ASK_NOT_ON_THIS_HOST):
                return self._validate_leg_step(kind, body, ask, author, where)
            return self._validate_offhost_pass(body, ask, author, where)
        if kind == "ask_answer" and "member" in body:
            return self._validate_leg_step(kind, body, ask, author, where)
        if kind == "ask_claim" and "member" in body:
            return self._validate_leg_claim(body, ask, author, where)
        if author not in ask["members"]:
            raise ProjectError("not_member", f"{where}: {author} was not asked {ask['id']}")
        if ask["state"] == "answered":
            a = ask["answer"] or {}
            raise ProjectError("already_answered", f"{where}: {ask['id']} was answered by {a.get('by')} at "
                               f"{a.get('at')}; send a correction as a Board reply", by=a.get("by"), at=a.get("at"))
        if ask["state"] == "closed":
            raise ProjectError("ask_final", f"{where}: {ask['id']} is closed", state="closed")
        now = _now()
        live_other = (ask["state"] == "claimed" and ask["holder"] != author
                      and (ask["lease_until"] or "") > now)
        passed = {p["by"] for p in ask["passes"]}
        if kind == "ask_claim":
            if author in passed:
                raise ProjectError("already_passed", f"{where}: {author} passed {ask['id']} and isn't asked again")
            if live_other:
                raise ProjectError("held", f"{where}: {ask['id']} is held by {ask['holder']} until "
                                   f"{ask['lease_until']}", holder=ask["holder"], lease_until=ask["lease_until"])
            lease = int(body.get("lease_s") or ASK_LEASE_SECONDS)
            if not 60 <= lease <= ASK_LEASE_SECONDS:
                raise ProjectError("bad_ask", f"{where}: lease_s must be 60..{ASK_LEASE_SECONDS}")
            until = datetime.now(timezone.utc).timestamp() + lease
            stamp = datetime.fromtimestamp(until, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            return {"ask": ask["id"], "lease_until": stamp}
        if kind == "ask_pass":
            if ask["state"] != "claimed" or ask["holder"] != author:
                raise ProjectError("not_holder", f"{where}: only the holder passes {ask['id']}",
                                   holder=ask["holder"])
            if body.get("release") is True:
                return {"ask": ask["id"], "release": True}
            reason = body.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ProjectError("bad_ask", f"{where}: a pass needs a reason (the next member sees it)")
            _check_text(reason, ASK_REASON_MAX, where, "reason")
            return {"ask": ask["id"], "reason": reason}
        # ask_answer: the holder, or any member while nobody holds a live claim (claims and answers in one step).
        if live_other:
            raise ProjectError("held", f"{where}: {ask['id']} is held by {ask['holder']} until "
                               f"{ask['lease_until']}", holder=ask["holder"], lease_until=ask["lease_until"])
        text = body.get("body")
        if not isinstance(text, str) or not text.strip():
            raise ProjectError("bad_ask", f"{where}: an answer needs a body")
        _check_text(text, ASK_BODY_MAX, where, "body")
        return {"ask": ask["id"], "body": text}

    @staticmethod
    def _validate_leg(body: dict, ask: dict, author: str, where: str) -> dict:
        """T2 (Codex t1 R-a, 12-10): only the asker's home records a leg its relay client sent to a remote member
        (never one that passed, never after the ask ended), and stands it down (handled) once the ask ended."""
        if author != ask["asker"]:
            raise ProjectError("not_asker", f"{where}: only the asker's home records a leg")
        member = body.get("member")
        if member not in ask["members"]:
            raise ProjectError("not_member", f"{where}: {member!r} was not asked {ask['id']}")
        legs = ask.get("legs", {})
        if body.get("handled") is True:
            if member not in legs:
                raise ProjectError("no_leg", f"{where}: {member} has no leg on {ask['id']}")
            if ask["state"] not in ("answered", "closed"):
                raise ProjectError("bad_ask", f"{where}: {ask['id']} is still {ask['state']}; a leg is stood down "
                                              "only once the ask ended")
            if legs[member].get("handled"):
                raise ProjectError("already_handled", f"{where}: {member}'s leg on {ask['id']} is already stood down")
            return {"ask": ask["id"], "member": member, "handled": True}
        if ask["state"] in ("answered", "closed"):
            raise ProjectError("ask_final", f"{where}: {ask['id']} is {ask['state']}", state=ask["state"])
        if member in {p["by"] for p in ask["passes"]}:
            raise ProjectError("already_passed", f"{where}: {member} passed {ask['id']} and isn't asked again")
        if member in legs:
            raise ProjectError("already_legged", f"{where}: {member} already has a leg on {ask['id']}")
        envelope = body.get("envelope")
        if not isinstance(envelope, str) or not envelope.strip() or len(envelope) > 128:
            raise ProjectError("bad_ask", f"{where}: envelope is the relay envelope id (1..128 characters)")
        return {"ask": ask["id"], "member": member, "envelope": envelope}

    @staticmethod
    def _validate_leg_step(kind: str, body: dict, ask: dict, author: str, where: str) -> dict:
        """T2: the asker's home notes a remote member's answer or structured pass that came back on its leg. A
        remote answer is taken even while a local member holds a claim (no remote lock, P0 u1): first answer wins."""
        if author != ask["asker"]:
            raise ProjectError("not_asker", f"{where}: only the asker's home notes a remote member's reply")
        member = body.get("member")
        if member not in ask.get("legs", {}):
            raise ProjectError("no_leg", f"{where}: {member!r} has no leg on {ask['id']}")
        if ask["state"] == "answered":
            a = ask["answer"] or {}
            raise ProjectError("already_answered", f"{where}: {ask['id']} was answered by {a.get('by')} at "
                               f"{a.get('at')}", by=a.get("by"), at=a.get("at"))
        if ask["state"] == "closed":
            raise ProjectError("ask_final", f"{where}: {ask['id']} is closed", state="closed")
        if member in {p["by"] for p in ask["passes"]}:
            raise ProjectError("already_passed", f"{where}: {member} already passed {ask['id']}")
        field, cap = ("body", ASK_BODY_MAX) if kind == "ask_answer" else ("reason", ASK_REASON_MAX)
        text = body.get(field)
        if not isinstance(text, str) or not text.strip():
            raise ProjectError("bad_ask", f"{where}: a remote {'answer' if field == 'body' else 'pass'} needs a {field}")
        _check_text(text, cap, where, field)
        return {"ask": ask["id"], "member": member, field: text}

    @staticmethod
    def _validate_leg_claim(body: dict, ask: dict, author: str, where: str) -> dict:
        """C2b (Codex e3, 12-10): the asker's home notes a remote member's claim on its leg, which that member's relay
        client asks for before feeding the leg. Same rules as a member's own claim: never over another live holder,
        never after a pass, never once the ask ended."""
        if author != ask["asker"]:
            raise ProjectError("not_asker", f"{where}: only the asker's home notes a remote member's claim")
        member = body.get("member")
        if member not in ask.get("legs", {}):
            raise ProjectError("no_leg", f"{where}: {member!r} has no leg on {ask['id']}")
        if ask["state"] == "answered":
            a = ask["answer"] or {}
            raise ProjectError("already_answered", f"{where}: {ask['id']} was answered by {a.get('by')} at "
                               f"{a.get('at')}", by=a.get("by"), at=a.get("at"))
        if ask["state"] == "closed":
            raise ProjectError("ask_final", f"{where}: {ask['id']} is closed", state="closed")
        if member in {p["by"] for p in ask["passes"]}:
            raise ProjectError("already_passed", f"{where}: {member} passed {ask['id']} and isn't asked again")
        if ask["state"] == "claimed" and ask["holder"] != member and (ask["lease_until"] or "") > _now():
            raise ProjectError("held", f"{where}: {ask['id']} is held by {ask['holder']} until "
                               f"{ask['lease_until']}", holder=ask["holder"], lease_until=ask["lease_until"])
        until = datetime.now(timezone.utc) + timedelta(seconds=ASK_LEASE_SECONDS)
        return {"ask": ask["id"], "member": member, "lease_until": until.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}

    @staticmethod
    def _validate_offhost_pass(body: dict, ask: dict, author: str, where: str) -> dict:
        """T1 gap (Codex t3, 12-10): the asker's home records that a member with no home on this host passed
        (reason not_on_this_host), so the ask can still close as "nobody could answer". Only the asker, only once
        the ask is a lease old (a routed leg may claim before that), never over a live claim. T2 r-1: a routed
        member that never got a leg is passed instead with reason leg_failed, only once the ask is
        ASK_ROUTED_CAP_SECONDS old."""
        if author != ask["asker"]:
            raise ProjectError("not_asker", f"{where}: only the asker's home notes a member not on this host")
        member = body.get("member")
        if member not in ask["members"]:
            raise ProjectError("not_member", f"{where}: {member!r} was not asked {ask['id']}")
        reason = body.get("reason")
        if reason not in (ASK_NOT_ON_THIS_HOST, ASK_LEG_FAILED):
            raise ProjectError("bad_ask", f"{where}: a pass for another member has reason {ASK_NOT_ON_THIS_HOST} "
                                          f"(or {ASK_LEG_FAILED} for a routed member)")
        if ask["state"] == "answered":
            raise ProjectError("already_answered", f"{where}: {ask['id']} is answered")
        if ask["state"] == "closed":
            raise ProjectError("ask_final", f"{where}: {ask['id']} is closed", state="closed")
        if member in {p["by"] for p in ask["passes"]}:
            raise ProjectError("already_passed", f"{where}: {member} already passed {ask['id']}")
        if member in ask.get("legs", {}):
            raise ProjectError("has_leg", f"{where}: {member} was sent a leg on {ask['id']}; its reply decides")
        now = _now()
        if ask["state"] == "claimed" and ask["holder"] == member and (ask["lease_until"] or "") > now:
            raise ProjectError("held", f"{where}: {member} holds {ask['id']} until {ask['lease_until']}",
                               holder=member, lease_until=ask["lease_until"])
        made = datetime.strptime(ask["at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        wait = ASK_ROUTED_CAP_SECONDS if reason == ASK_LEG_FAILED else ASK_LEASE_SECONDS
        due = (made + timedelta(seconds=wait)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if now < due:
            raise ProjectError("too_soon", f"{where}: {member} may still be reached until {due}", due=due)
        return {"ask": ask["id"], "member": member, "reason": reason}

    def _need(self, batch: list[dict]) -> str:
        """Strongest grant the batch needs: post kinds (and retracting a post) need post, the rest write."""
        need = "read"
        posts = None
        for raw in batch:
            kind = raw.get("kind")
            if kind == "retract":
                if posts is None:
                    posts = {e["id"] for e in self.entries() if e["kind"] == "post"}
                    posts |= {r.get("id") for r in batch if r.get("kind") == "post" and r.get("id")}
                k = "post" if (raw.get("body") or {}).get("target") in posts else "write"
            elif kind == "ask":
                k = "post"
            elif kind in ASK_STEP_KINDS:
                k = "read"
            else:
                k = "post" if kind in POST_KINDS else "write"
            if GRANT_RANK[k] > GRANT_RANK[need]:
                need = k
        return need

    def _check_grant(self, be, employee: str, need: str) -> None:
        if not self.grants_enforced():
            return
        mode = be.grant_mode(employee)
        if mode is None or GRANT_RANK.get(mode, -1) < GRANT_RANK[need]:
            raise ProjectError("no_grant", f"{employee} has no {need} grant on project {self.project}",
                               employee=employee, need=need)

    def grant_mode(self, employee: str) -> str | None:
        """The employee's grant mode on this project, or None (whether or not grants are enforced)."""
        return self.backend.grant_mode(employee)

    def grants_enforced(self, db=None) -> bool:
        """Grants are enforced once the operator has provisioned the project (meta grants=on). ``db`` is
        accepted for older callers and ignored: the backend's connection is the transaction's."""
        return self.backend.meta_get("grants") == "on"

    # ---- grants (operator only; never via MCP) -----------------------------------------------
    # ---- M28 D4: delegated writes re-check run + delegation chain inside the target transaction --------
    def _company_is_main(self, warrant) -> bool:
        return Path(warrant["company_path"]).resolve() == self.path.resolve()

    def _warrant_attach(self, warrant) -> None:
        from . import authority
        authority.attach(self.db, warrant, company_is_main=self._company_is_main(warrant))

    def _warrant_detach(self, warrant) -> None:
        from . import authority
        authority.detach(self.db, warrant, company_is_main=self._company_is_main(warrant))

    def _warrant_guard(self, warrant, inner=None, key=None):
        from . import authority

        def guard(db):
            authority.recheck(db, warrant, company_is_main=self._company_is_main(warrant))
            self.backend.audit(_now(), "warrant", _canon(authority.receipt(warrant, key)))
            if inner is not None:
                inner(db)
        return guard

    def _warranted(self, warrant, body, key=None):
        """Run body(backend) in a write transaction; with a warrant, attach + re-check + receipt in the same
        transaction."""
        be = self.backend
        if warrant is not None:
            self._warrant_attach(warrant)
        try:
            be.begin()
            try:
                if warrant is not None:
                    self._warrant_guard(warrant, key=key)(self.db)
                out = body(be)
                be.commit()
                return out
            except BaseException:
                if be.in_transaction:
                    be.rollback()
                raise
        finally:
            if warrant is not None:
                self._warrant_detach(warrant)

    def grant(self, employee: str, mode: str, *, by: str, warrant: dict | None = None) -> dict:
        if mode not in GRANT_MODES:
            raise ProjectError("bad_mode", f"mode must be one of {GRANT_MODES}")
        at = _now()

        def body(be):
            be.meta_put("grants", "on")
            be.grant_put(employee, mode, by, at)
            be.audit(at, "grant", _canon({"employee": employee, "mode": mode, "by": by}))
        self._warranted(warrant, body)
        return {"project": self.project, "employee": employee, "mode": mode, "by": by, "at": at}

    def revoke(self, employee: str, *, by: str, warrant: dict | None = None) -> bool:
        at = _now()

        def body(be):
            existed = be.grant_del(employee)
            be.audit(at, "revoke", _canon({"employee": employee, "by": by, "existed": existed}))
            return existed
        return self._warranted(warrant, body)

    def grants(self) -> list[dict]:
        return [{"employee": r[0], "mode": r[1], "by": r[2], "at": r[3]} for r in self.backend.grants()]

    def may_read(self, employee: str) -> bool:
        if not self.grants_enforced():
            return True
        return self.backend.grant_mode(employee) is not None

    def _materialise(self, be) -> None:
        st = self._fold(self.entries())
        be.replace_state([(name, _canon(value)) for name, value in st.items()]
                         + [(FOLD_STAMP, _canon(self._fold_code))])

    def _validate(self, existing: list[dict], batch: list[dict], *, author: str, operator: bool):
        sim = list(existing)
        staged = []
        seq = existing[-1]["seq"] if existing else 0
        for n, raw in enumerate(batch):
            kind = raw.get("kind")
            where = f"entry {n}"
            if kind not in ENTRY_KINDS:
                raise ProjectError("bad_kind", f"{where}: unknown kind {kind!r}")
            if kind in OPERATOR_KINDS and not operator:
                raise ProjectError("operator_only", f"{where}: {kind} is an operator operation")
            body = json.loads(_canon(raw.get("body", {})))
            eid = raw.get("id") or "pm-" + uuid.uuid4().hex
            state = fold(sim)
            data = None
            if kind == "source":
                text = raw.get("bytes")
                if not isinstance(text, (str, bytes)):
                    raise ProjectError("bad_source", f"{where}: source needs bytes")
                data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
                if len(data) > QUOTE_MAX:
                    raise ProjectError("quote_too_large", f"{where}: {len(data)} bytes > {QUOTE_MAX}",
                                       size=len(data), limit=QUOTE_MAX)
                try:
                    data.decode("utf-8")
                except UnicodeDecodeError:
                    raise ProjectError("bad_source", f"{where}: bytes are not UTF-8")
                origin = body.setdefault("origin", {})
                role = origin.get("role", "other")
                if role not in SOURCE_ROLES:
                    raise ProjectError("bad_role", f"{where}: role {role!r}")
                body["size"] = len(data)
                cap = body.get("capture")
                if isinstance(cap, dict) and "vouched_by" in cap and not self.server_stamps:
                    # P4c: only the company server stamps vouched_by (at ingest, from an owner vouch).
                    raise ProjectError("server_stamp", f"{where}: capture.vouched_by is stamped by the company "
                                       "server, never supplied")
                body["sha256"] = hashlib.sha256(data).hexdigest()
            elif kind == "intent":
                # Issue #3 low (a): wrong types are refused as bad_intent/bad_claims, never an AttributeError.
                for f in ("title", "scope_note"):
                    if body.get(f) is not None and not isinstance(body[f], str):
                        raise ProjectError("bad_intent", f"{where}: {f} must be a string")
                _check_text(body.get("title") or "", TITLE_MAX, where, "title")
                _check_text(body.get("scope_note") or "", SCOPE_MAX, where, "scope_note")
                claims = body.get("claims", [])
                if not isinstance(claims, list) or not claims or len(claims) > MAX_CLAIMS:
                    raise ProjectError("bad_claims", f"{where}: 1..{MAX_CLAIMS} claims required")
                cids = set()
                for c in claims:
                    if (not isinstance(c, dict) or not isinstance(c.get("text", ""), str)
                            or not isinstance(c.get("cid"), str)):
                        raise ProjectError("bad_claims", f"{where}: each claim is {{cid, text}} with string values")
                    _check_text(c.get("text", ""), CLAIM_TEXT_MAX, where, "claim text")
                    if not c.get("cid") or c["cid"] in cids:
                        raise ProjectError("bad_claims", f"{where}: claim ids must be unique and non-empty")
                    cids.add(c["cid"])
                srcs = body.get("sources", [])
                if not srcs:
                    raise ProjectError("no_source", f"{where}: an intent cites at least one source entry")
                for s in srcs:
                    src = state["sources"].get(s)
                    if src is None:
                        raise ProjectError("unknown_source", f"{where}: {s} is not a source entry")
                    if src.get("via") and not src.get("vouched_by"):
                        raise ProjectError("not_human_source",
                                           f"{where}: {s} was taken in through {src['via']}'s token (it claims role "
                                           f"{src.get('claimed_role')}); only the owner's own sources, or a "
                                           "capture the owner vouched for (relay `company vouch`), count as "
                                           "human here. Cite it as context instead",
                                           source=s, role=src["role"], via=src["via"])
                    if src["role"] != "human":
                        raise ProjectError("not_human_source",
                                           f"{where}: {s} has role {src['role']}; cite it as context instead",
                                           source=s, role=src["role"])
            elif kind == "lesson":
                missing = [f for f in ("statement", "applies_when", "uncertainty") if not body.get(f)]
                if missing:
                    raise ProjectError("bad_lesson", f"{where}: {', '.join(missing)} required (lesson body: "
                                       "statement, applies_when, uncertainty; optional lesson_kind, evidence)",
                                       missing=missing)
                # Issue #3: fold and view read these after commit, so a wrong type must be refused here.
                for f in ("statement", "applies_when", "uncertainty", "title", "lesson_kind"):
                    if body.get(f) is not None and not isinstance(body[f], str):
                        raise ProjectError("bad_lesson", f"{where}: {f} must be text")
                ev = body.get("evidence")
                if not (ev is None or isinstance(ev, str) or (isinstance(ev, list) and all(
                        isinstance(x, dict) and isinstance(x.get("ref"), str) and x["ref"] for x in ev))):
                    raise ProjectError("bad_lesson", f"{where}: evidence is a list of {{ref, level?, note?}} "
                                                     "objects (or one line of text)")
            elif kind == "relate":
                rel = body.get("rel")
                if rel not in CLAIM_RELS:
                    raise ProjectError("bad_rel", f"{where}: rel {rel!r}")
                # Issue #3: `from` names an existing record (pm-...) or claim (pm-...#cN); fold splits it.
                src = body.get("from")
                if not isinstance(src, str) or not src:
                    raise ProjectError("bad_rel", f"{where}: from must be a record or claim ID (pm-...[#cN])")
                sid, scid = split_ref(src)
                if sid not in state["records"] or (scid is not None and src not in state["claims"]):
                    raise ProjectError("unknown_target", f"{where}: from {src} is not a record or claim")
                target = body.get("target", "")
                if not isinstance(target, str) or not target:
                    raise ProjectError("unknown_target", f"{where}: target {target!r}")
                tid, tcid = split_ref(target)
                if tid not in state["records"] and tid not in state["sources"]:
                    raise ProjectError("unknown_target", f"{where}: {target}")
                if tcid is not None and target not in state["claims"]:
                    raise ProjectError("unknown_target", f"{where}: {target}")
                if rel == "revises" and tcid is not None:
                    actual = state["claims"][target]["head"]
                    expected = body.get("expected_head")
                    if expected != actual:
                        raise ProjectError("stale_head", f"{where}: {target} head is {actual}",
                                           target=target, expected=expected, actual=actual)
            elif kind in ("retract", "redact"):
                target = body.get("target")
                hit = next((e for e in sim if e["id"] == target), None)
                if hit is None:
                    raise ProjectError("unknown_target", f"{where}: {target}")
                if kind == "retract" and hit["kind"] == "post" and hit["author"] != author:
                    raise ProjectError("not_author", f"{where}: only the author retracts a post",
                                       target=target, author=hit["author"])
                if kind == "retract" and hit["kind"] in ASK_KINDS and not operator:
                    raise ProjectError("ledger_only", f"{where}: a team ask changes only through ask_close, "
                                                      "ask_pass and ask_answer")
                if kind == "retract" and hit["kind"] == "backlog" and not operator:
                    raise ProjectError("projection_only",
                                       f"{where}: backlog rows change only through the owner's work record")
                if kind == "redact":
                    if hit["kind"] not in ("source", "post", "ask", "ask_answer"):
                        raise ProjectError("unknown_target", f"{where}: redact targets a source, post, ask or "
                                                             "ask_answer entry",
                                           target=target, target_kind=hit["kind"])
                    if any(e["kind"] == "redact" and e["body"].get("target") == target for e in sim):
                        raise ProjectError("already_redacted", f"{where}: {target} is already redacted",
                                           target=target)
            elif kind == "post":
                _check_text(body.get("topic", ""), POST_TOPIC_MAX, where, "topic")
                if not body.get("topic") or not body.get("body"):
                    raise ProjectError("bad_post", f"{where}: topic and body are required")
                _check_text(body.get("body", ""), POST_BODY_MAX, where, "body")
                for field in ("mentions", "refs"):
                    vals = body.setdefault(field, [])
                    if not isinstance(vals, list) or len(vals) > POST_LIST_MAX or not all(
                            isinstance(v, str) and v for v in vals):
                        raise ProjectError("bad_post", f"{where}: {field} is a list of ≤{POST_LIST_MAX} IDs")
                body["mentions"] = [m for m in dict.fromkeys(body["mentions"]) if m != author]
                rt = body.get("reply_to")
                if rt is not None and rt not in state["posts"]:
                    raise ProjectError("unknown_target", f"{where}: reply_to {rt} is not a live post")
                body["reply_to"] = rt
            elif kind == "backlog":
                if not isinstance(body.get("work_id"), str) or not body["work_id"].startswith("work-"):
                    raise ProjectError("bad_backlog", f"{where}: work_id must be a work ID")
                if body.get("status") not in BACKLOG_STATUSES:
                    raise ProjectError("bad_backlog", f"{where}: status must be one of {BACKLOG_STATUSES}")
                if body.get("origin") not in (None,) + BACKLOG_ORIGINS:
                    raise ProjectError("bad_backlog", f"{where}: origin must be one of {BACKLOG_ORIGINS}")
                _check_text(body.get("title") or "", BACKLOG_TITLE_MAX, where, "title")
                _check_text(body.get("waiting_for") or "", BACKLOG_WAITING_MAX, where, "waiting_for")
                ev = body.setdefault("evidence", [])
                if not isinstance(ev, list) or len(ev) > POST_LIST_MAX or not all(isinstance(v, str) for v in ev):
                    raise ProjectError("bad_backlog", f"{where}: evidence is a list of ≤{POST_LIST_MAX} refs")
                if not isinstance(body.get("priority", 0), int):
                    raise ProjectError("bad_backlog", f"{where}: priority must be an integer")
                bb = body.get("blocked_by")
                if bb is not None:
                    # Docket P1b: question ID + hop only, never question text.
                    from .board import BLOCKED_BY
                    if (not isinstance(bb, list) or len(bb) > POST_LIST_MAX
                            or not all(isinstance(v, str) and BLOCKED_BY.fullmatch(v) for v in bb)):
                        raise ProjectError("bad_backlog", f"{where}: blocked_by is a list of "
                                                          f"\"<question ID> <hop>\" lines")
            elif kind in ASK_KINDS:
                body = self._validate_ask(kind, body, state, author, where)
            elif kind == "considered":
                if body.get("source") not in state["sources"]:
                    raise ProjectError("unknown_source", f"{where}: {body.get('source')}")
            elif kind == "status":
                rec = state["records"].get(body.get("target"))
                if rec is None or rec["kind"] != "lesson" or body.get("to") not in (
                        "accepted", "disputed", "retired"):
                    raise ProjectError("bad_status", f"{where}: status targets a lesson")
            elif kind == "confirm":
                if body.get("target") not in state["claims"]:
                    raise ProjectError("unknown_target", f"{where}: {body.get('target')}")
            seq += 1
            item = {"kind": kind, "id": eid}
            sim.append({"seq": seq, "id": eid, "batch": "", "kind": kind, "author": author, "run": None,
                        "at": "", "body": body})
            staged.append((item, body, data))
        return staged

    # ---- redaction (operator CLI only; refuses in sessions at the CLI layer) -----------------
    def redact(self, entry_id: str, *, reason: str, by: str, warrant: dict | None = None) -> dict:
        """Empty a source entry's bytes or a post's body, append a ``redact`` tombstone {target, sha256, size,
        reason, by} and regenerate log.jsonl so the removed text leaves the export too (D3.7, backlog 27).

        For a post, sha256/size are over the exact canonical bytes stored in ``entries.body`` (B1)."""
        if not reason or not by:
            raise ProjectError("bad_redact", "redact needs --reason and --by")
        row = self.backend.entry_raw(entry_id)
        if row is not None and row[0] == "post":
            data = row[1].encode("utf-8")
        elif row is not None and row[0] == "source":
            data = self.source_bytes(entry_id)
        else:
            data = b""  # _validate raises unknown_target
        body = {"target": entry_id, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                "reason": reason, "by": by}
        # M28: a delegated redaction is authored by the session actor itself, never a forgeable operator:* label.
        author = warrant["actor"] if warrant is not None else "operator:" + by
        try:
            result = self.append([{"kind": "redact", "body": body}], author=author, operator=True, warrant=warrant)
        except BaseException as exc:
            # Issue #3: rebuild even if something after the commit raised, so the removed text never stays in
            # log.jsonl. A refused append committed nothing, and the rebuild then rewrites the same lines.
            # Low (c): a failing rebuild must not mask the original error; report both.
            try:
                self.rebuild_export()
            except Exception as rebuild_exc:
                raise ProjectError("redact_rebuild_failed",
                                   f"redact failed ({type(exc).__name__}: {exc}) and the log.jsonl rebuild also "
                                   f"failed ({type(rebuild_exc).__name__}: {rebuild_exc}); log.jsonl may still "
                                   "hold the removed text") from exc
            raise
        try:
            self.rebuild_export()
        except ProjectError as exc:
            raise ProjectError("redact_rebuild_failed",
                               f"{entry_id} is redacted in the project log, but {exc}") from exc
        out = dict(result, redacted=entry_id, kind=row[0], sha256=body["sha256"], size=body["size"])
        if row[0] == "post":
            readers = [g["employee"] for g in self.grants()] if self.grants_enforced() else None
            out["copies"] = {
                "removed": False,
                "scope": "shared project log and its log.jsonl export only",
                "note": ("Copies already fed into homes as board:%s events, and transcripts of sessions that saw "
                         "the post, are not removed. This store does not record which homes received a copy; any "
                         "home with read access may hold one. Quoted text inside replies is not redacted."
                         % self.project),
                "read_access": readers,  # grant holders (None: grants not enforced, so every home may read)
            }
        return out

    # ---- export / import --------------------------------------------------------------------
    def export(self, rebuild: bool = False) -> int:
        """Append entries after export_through to log.jsonl. Returns the new export_through.

        A file error never fails the append behind it: the next export catches up from export_through."""
        try:
            last = self._write_export(rebuild)
        except OSError:
            last = int(self.backend.meta_get("export_through") or 0)
        self.write_view()
        return last

    def rebuild_export(self) -> int:
        """export(rebuild=True) for a caller who must know that log.jsonl was really rewritten."""
        try:
            last = self._write_export(True)
        except OSError as exc:
            raise ProjectError("export_rebuild_failed",
                               f"log.jsonl was not rebuilt ({type(exc).__name__}: {exc}) and may still hold removed "
                               "text; fix the file problem, then run the export again with --rebuild") from exc
        finally:
            self.write_view()
        return last

    def _write_export(self, rebuild: bool) -> int:
        """Reading export_through, writing the rows and storing the new value is one step under a file lock: every
        employee's process exports the same project, and two at once used to write the same rows twice.

        A full rewrite goes to a temp file first, so one cut short leaves the old log.jsonl whole. A redaction not
        yet exported always means a full rewrite: the old file still holds the removed text, and the redact that
        should have rewritten it may have been killed."""
        tmp = self.export_path.with_name(EXPORT_TMP)
        try:
            with self._export_lock():
                last = through = 0 if rebuild else int(self.backend.meta_get("export_through") or 0)
                rows = self.entries()
                if any(e["kind"] == "redact" and e["seq"] > through for e in rows):
                    last = through = 0
                new = [e for e in rows if e["seq"] > through]
                with open(self.export_path if through else tmp, "a" if through else "w", encoding="utf-8",
                          opener=lambda path, flags: os.open(path, flags, 0o600)) as fh:
                    for e in new:
                        line = dict(e)
                        if e["kind"] == "source":
                            line["bytes"] = self.source_bytes(e["id"]).decode("utf-8")
                        fh.write(_canon(line) + "\n")
                if not through:
                    os.replace(tmp, self.export_path)
                if new:
                    last = new[-1]["seq"]
                self.backend.meta_put("export_through", str(last))
                return last
        except OSError:
            if rebuild:
                self.backend.meta_put("export_through", "0")  # The next export rewrites the whole file.
            raise

    @contextmanager
    def _export_lock(self):
        """Not projectmirror's lock file: the mirror drain holds that one while it calls export."""
        fd = os.open(str(self.export_path.with_name(".export.lock")), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing the descriptor releases the flock

    # ---- generated read-only view (M21 phase 3) ---------------------------------------------
    def view(self, as_of: int | None = None) -> str:
        """Markdown view of the log as of ``as_of`` (default head); a pure function of the log."""
        from .projectview import render
        if as_of is not None and as_of < 0:
            raise ProjectError("bad_as_of", "as_of must be >= 0")
        gone = set(self.backend.redact_targets())

        def excerpt(entry_id: str):
            if entry_id in gone:
                return None
            return self.backend.source_get(entry_id)
        return render(self.entries(as_of), self.project, excerpt)

    def write_view(self) -> bool:
        """Rewrite view.md (0600, temp file + rename) outside any write transaction. A failure never fails the
        append that triggered it; the next write or `project view --write` regenerates it. Returns success."""
        tmp = self.view_path.with_name(".view.md.%d.tmp" % os.getpid())
        try:
            text = self.view()
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(str(tmp), str(self.view_path))
            return True
        except Exception:  # Issue #3: any render error, not only I/O, must leave the committed append alone.
            try:
                tmp.unlink()
            except OSError:
                pass
            return False

    @classmethod
    def import_jsonl(cls, jsonl: str | os.PathLike, path: str | os.PathLike, project: str) -> "ProjectStore":
        """Load an exported log into an empty store, keeping seq/id/author/at, and re-fold. A row repeated exactly
        (older exports have them, and a crash before export_through is stored can still leave some) loads once."""
        store = cls(path, project)
        if store.head_seq():
            store.close()
            raise ProjectError("not_empty", "import target must be empty")
        be = store.backend
        be.begin()
        loaded: dict[int, str] = {}  # seq -> sha256 of its line
        try:
            with open(jsonl, encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    e = json.loads(line)
                    digest = hashlib.sha256(line.rstrip("\n").encode("utf-8")).hexdigest()
                    if e["seq"] in loaded:
                        if loaded[e["seq"]] != digest:
                            raise ProjectError("conflicting_rows", f"two different rows have seq {e['seq']}")
                        continue
                    loaded[e["seq"]] = digest
                    be.insert_entry(e["seq"], e["id"], e["batch"], e["kind"], e["author"], e["run"], e["at"],
                                    _canon(e["body"]))
                    if e["kind"] == "source":
                        be.source_put(e["id"], e.get("bytes", "").encode("utf-8"))
            # B5: an older export may predate a tombstone it carries; apply every redaction after loading.
            for target in be.redact_targets():
                _apply_redaction(be, target)
            store._materialise(be)
            be.audit(_now(), "import", _canon({"from": str(jsonl), "head": store.head_seq()}))
            be.commit()
        except BaseException:
            be.rollback()
            store.close()
            raise
        store.export(rebuild=True)
        return store

    # ---- reads ------------------------------------------------------------------------------
    def quote_chunk(self, entry_id: str, cursor: int = 0) -> dict:
        data = self.source_bytes(entry_id)
        if not is_boundary(data, cursor):
            raise ProjectError("bad_cursor", f"cursor {cursor} is not a character boundary")
        end = cursor + utf8_cut(data[cursor:], CHUNK_MAX)
        return {"id": entry_id, "quote_bytes": len(data), "offset": cursor,
                "chunk": data[cursor:end].decode("utf-8"), "next_cursor": end if end < len(data) else None}

    def get(self, ref: str, *, history: int = 5, cursor: int = 0, part: str | None = None,
            as_of: int | None = None) -> dict:
        if part == "quote":
            return self.quote_chunk(ref, cursor)
        st = self.state(as_of)
        as_of_seq = st["through"]
        if ref in st["sources"]:
            src = st["sources"][ref]
            data = self.source_bytes(ref)
            n = utf8_cut(data, EXCERPT_GET)
            return {"as_of_seq": as_of_seq, "source": src, **_excerpt(data, n)}
        rec = st["records"].get(ref)
        if rec is None:
            raise ProjectError("not_found", f"no record {ref}")
        claims = [dict(st["claims"][f"{ref}#{c}"], ref=f"{ref}#{c}") for c in rec["claims"]]
        quote_src = rec["sources"][0] if rec["sources"] else None
        data = self.source_bytes(quote_src) if quote_src else b""
        heads = [{"claim": c["ref"], "head": c["head"],
                  "gist": _gist(st["claims"].get(c["head"], {}).get("text", ""))} for c in claims]
        hist_all = _history(st, ref)
        page = hist_all[cursor:cursor + history]
        excerpt_cap = EXCERPT_GET
        # A lesson's applies_when, uncertainty and evidence live only in its entry body (the fold keeps the
        # statement), so they were invisible here and a "no evidence refs" check read wrong (pm-3c8d97c7).
        lesson = self._lesson_body(ref) if rec["kind"] == "lesson" else None
        out = None
        while True:
            out = {"as_of_seq": as_of_seq, "record": rec, "claims": claims, "quote_source": quote_src,
                   **_excerpt(data, utf8_cut(data, excerpt_cap)), "heads": heads, "history": page,
                   "next_cursor": cursor + len(page) if cursor + len(page) < len(hist_all) else None,
                   "history_truncated": len(page) < min(history, len(hist_all) - cursor)}
            if lesson is not None:
                out["lesson"] = lesson
            if len(_canon(out).encode("utf-8")) <= GET_BUDGET:
                return out
            if page:
                page = page[:-1]
                continue
            if any("gist" in h for h in heads):
                heads = [{"claim": h["claim"], "head": h["head"]} for h in heads]
                continue
            if lesson is not None and _shrink_lesson(lesson):
                continue
            if excerpt_cap > EXCERPT_FLOOR:
                excerpt_cap = max(EXCERPT_FLOOR, excerpt_cap - 256)
                continue
            fixed = {"as_of_seq": as_of_seq, "record": rec, "claims": claims, "quote_source": quote_src,
                     "quote_bytes": len(data), "quote_cursor": 0 if data else None, "budget_exceeded": True}
            if lesson is not None:
                fixed["lesson"] = lesson
            return fixed

    def _lesson_body(self, entry_id: str) -> dict:
        """The lesson fields project_memory_get shows besides the folded statement: applies_when, uncertainty
        and evidence. Evidence keeps its stored shape: a list of {ref, level?, note?} (only those keys), or one
        line of free text (as projectview shows it). Each text is cut to LESSON_TEXT_GET characters."""
        row = self.backend.entry_raw(entry_id)
        body = json.loads(row[1]) if row else {}
        out = {f: _cut_text(body.get(f) or "", LESSON_TEXT_GET) for f in ("applies_when", "uncertainty")}
        ev = body.get("evidence")
        if isinstance(ev, str):
            out["evidence"] = _cut_text(ev, LESSON_TEXT_GET)
            out["evidence_count"] = 1 if ev.strip() else 0
        else:
            items = []
            for x in ev or []:
                if isinstance(x, dict) and x.get("ref"):
                    item = {"ref": str(x["ref"])}
                    for k in ("level", "note"):
                        if isinstance(x.get(k), str) and x[k]:
                            item[k] = _cut_text(x[k], LESSON_NOTE_GET if k == "note" else LESSON_TEXT_GET)
                    items.append(item)
            out["evidence"] = items
            out["evidence_count"] = len(items)
        return out

    def search(self, query: str, *, kind: str | None = None, status: str | None = None, limit: int = 10,
               as_of: int | None = None) -> dict:
        st = self.state(as_of)
        q = query.strip()
        words = [w for w in q.lower().split() if len(w) >= 3]
        hits = []
        for rid, rec in st["records"].items():
            if kind and rec["kind"] != kind:
                continue
            rstatus = rec.get("status")
            if status is None and rstatus in ("superseded", "retired", "withdrawn"):
                continue
            if status is not None and rstatus != status:
                continue
            text = " ".join([rec.get("title", ""), rec.get("statement", "")] + [st["claims"][f"{rid}#{c}"]["text"] for c in rec["claims"]])
            body_text = text.lower()
            if len(q) >= 15 and rid.startswith(q):
                score = 1000.0
            else:
                score = float(sum(body_text.count(w) for w in words))
            if score > 0:
                hits.append((score, rec["seq"], rid, rec))
        hits.sort(key=lambda h: (-h[0], -h[1]))
        return {"as_of_seq": st["through"], "results": [
            {"id": rid, "kind": rec["kind"], "status": rec.get("status"), "title": rec.get("title", ""),
             "flags": rec["flags"]} for _, _, rid, rec in hits[:limit]]}


REDACTED_POST_FIELDS = ("topic", "body", "mentions", "refs")


def _hashed(payload: str) -> str:
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _apply_redaction(be, target: str) -> None:
    """Remove the target's text inside the open transaction: a source's bytes, or a post's body (rewritten to an
    empty placeholder keeping reply_to, so replies keep their parent). Any keys.payload whose batch produced the
    target is replaced by its sha256, so key replay still matches but the text is gone (B2)."""
    row = be.entry_raw(target)
    if row is None:
        return
    if row[0] == "source":
        be.source_clear(target)
    elif row[0] in ("ask", "ask_answer"):  # team ask T1: the text goes, the ledger shape stays
        old = json.loads(row[1])
        keep = ("level", "members", "work_id") if row[0] == "ask" else ("ask",)
        new = dict({k: old[k] for k in keep if k in old}, body="", redacted=True)
        be.entry_set_body(target, _canon(new))
    elif row[0] == "post":
        old = json.loads(row[1])
        new = {"topic": "", "body": "", "mentions": [], "refs": [], "reply_to": old.get("reply_to"),
               "redacted": True}
        be.entry_set_body(target, _canon(new))
    for key, payload in be.keys_naming(target):
        if not payload.startswith("sha256:"):
            be.key_set_payload(key, _hashed(payload))


def batch_payload(batch: list[dict]) -> list[dict]:
    out = []
    for item in batch:
        x = {"kind": item.get("kind"), "body": item.get("body", {})}
        if "bytes" in item:
            b = item["bytes"]
            x["bytes_sha"] = hashlib.sha256(b.encode("utf-8") if isinstance(b, str) else bytes(b)).hexdigest()
        out.append(x)
    return out


def _check_text(text: str, limit: int, where: str, field: str) -> None:
    if len(text.encode("utf-8")) > limit:
        raise ProjectError("too_long", f"{where}: {field} over {limit} bytes")


def _gist(text: str) -> str:
    data = " ".join(text.split()).encode("utf-8")
    return data[:utf8_cut(data, 80)].decode("utf-8")


def _cut_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _shrink_lesson(lesson: dict) -> bool:
    """One step of trimming the lesson block to fit GET_BUDGET: notes go first, then evidence items from the
    end. evidence_count keeps the full number; evidence_truncated marks omitted notes as well as refs.
    False when nothing is left to trim."""
    ev = lesson.get("evidence")
    if isinstance(ev, list):
        noted = [x for x in ev if "note" in x]
        if noted:
            for x in ev:
                x.pop("note", None)
            lesson["evidence_truncated"] = True
            return True
        if ev:
            ev.pop()
            lesson["evidence_truncated"] = True
            return True
    return False


def _excerpt(data: bytes, n: int) -> dict:
    return {"quote_excerpt": data[:n].decode("utf-8"), "quote_bytes": len(data),
            "quote_truncated": n < len(data), "quote_cursor": n if n < len(data) else None}


def _history(st: dict, rid: str) -> list[dict]:
    """Revisions linked to rid's claims, in either direction, nearest (by seq distance) first."""
    rec = st["records"][rid]
    related: dict[str, str] = {}
    for c in rec["claims"]:
        claim = st["claims"][f"{rid}#{c}"]
        for link in claim["links"]:
            related.setdefault(split_ref(link["from"])[0], link["rel"])
    for ref, claim in st["claims"].items():
        for link in claim["links"]:
            if split_ref(link["from"])[0] == rid:
                related.setdefault(claim["record"], link["rel"] + "-of")
    items = []
    for other, rel in related.items():
        o = st["records"].get(other)
        if o is None or other == rid:
            continue
        first = o["claims"][0] if o["claims"] else None
        items.append({"id": other, "rel": rel, "act": o.get("act") or o.get("lesson_kind"),
                      "gist": _gist(st["claims"][f"{other}#{first}"]["text"]) if first else _gist(o.get("title", "")),
                      "distance": abs(o["seq"] - rec["seq"]), "seq": o["seq"]})
    items.sort(key=lambda i: (i["distance"], i["seq"]))
    return items
