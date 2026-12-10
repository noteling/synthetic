"""Project memory: pure fold over an append-only entry log (M21; design r7 + r7a + r7b).

``fold(entries)`` is deterministic: no I/O, clock, randomness or messages. Entries are dicts with
``seq, id, kind, author, run, at, body``; they are folded in seq order. The project store keeps the
materialised result of this fold and tests assert a full re-fold equals it.
"""

from __future__ import annotations

import copy
import hashlib
import uuid


def code_id(path: str, *parts: str) -> str:
    """sha256 of a module's source file as read now (plus ``parts``, the code IDs it depends on).

    Backlog 60: modules call this once at import, so the value names the fold code this process runs, not
    what is on disk later. If the file can't be read the ID is random, so it matches no stamp and that process always re-folds.
    """
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("ascii") + b"\0")
    try:
        with open(path, "rb") as fh:
            h.update(fh.read())
    except OSError:
        h.update(b"unreadable:" + uuid.uuid4().bytes)
    return h.hexdigest()


# Backlog 60: the project store stamps its materialised state with this and re-folds on mismatch.
FOLD_CODE = code_id(__file__)

ENTRY_KINDS = (
    "source", "intent", "lesson", "relate", "status", "retract",
    "confirm", "considered", "proposal", "redact", "binding", "post", "backlog",
    "ask", "ask_claim", "ask_pass", "ask_answer", "ask_close", "ask_leg",
)
# M27 (iv) Board: discussion posts and the projected backlog (owner work records, never edited here).
BOARD_KINDS = ("post", "backlog")
# Team ask T1: one question to a project's members; claims, passes and the answer are ledger entries.
# T2 (team_ask channel feature): ask_leg records that the asker's relay client sent a remote member its leg.
ASK_KINDS = ("ask", "ask_claim", "ask_pass", "ask_answer", "ask_close", "ask_leg")
ASK_STEP_KINDS = ASK_KINDS[1:]
ASK_LEVELS = ("normal", "background")
ASK_STATES = ("open", "claimed", "answered", "closed")
NOBODY = "nobody_could_answer"
BACKLOG_STATUSES = ("ready", "waiting", "done", "cancelled", "unpublished")
BACKLOG_ORIGINS = ("self", "assigned", "meeting")   # MTG F3: "meeting" only via floor_accept
POST_GIST = 160
CLAIM_RELS = ("revises", "refines", "carries", "context", "disputes")
LESSON_STATUSES = ("proposed", "accepted", "disputed", "superseded", "retired")
SOURCE_ROLES = ("human", "secretary", "out", "other")


def split_ref(ref: str) -> tuple[str, str | None]:
    """'pm-x#c2' -> ('pm-x', 'c2'); 'pm-x' -> ('pm-x', None)."""
    if "#" in ref:
        rid, cid = ref.split("#", 1)
        return rid, cid
    return ref, None


def active_entries(entries: list[dict]) -> list[dict]:
    """Entries whose effects apply: a retract removes its target unless the retract is itself retracted."""
    ordered = sorted(entries, key=lambda e: e["seq"])
    retracted_by: dict[str, list[str]] = {}
    for e in ordered:
        if e["kind"] == "retract":
            retracted_by.setdefault(e["body"]["target"], []).append(e["id"])
    active: dict[str, bool] = {}
    for e in reversed(ordered):
        active[e["id"]] = not any(active.get(r, False) for r in retracted_by.get(e["id"], ()))
    return [e for e in ordered if active[e["id"]]]


def vouch_label(vouch_id: str) -> str:
    """P4c: the label a vouched source carries wherever its role or a ceiling built on it is shown."""
    return "vouched by owner grant %s" % vouch_id


def _ceiling(source: dict) -> str:
    if source.get("redacted"):
        return "none"
    if source.get("via") and not source.get("vouched_by"):  # P4 k3(b): a token's claim is never better than observed
        return "observed"
    if source.get("quote_source") == "event" and source.get("auth"):
        return "verified"
    return "observed"


def fold(entries: list[dict]) -> dict:
    """Return the project state derived from ``entries``."""
    state: dict = {
        "through": max((e["seq"] for e in entries), default=0),
        "sources": {},
        "records": {},
        "claims": {},      # "pm-x#c1" -> {record, cid, text, head, superseded_by, confirmed, links}
        "coverage": {},    # source id -> [considered entry ids]
        "bindings": {},
        "posts": {},       # post id -> {author, topic, gist, mentions, reply_to, root, refs, seq, at, replies}
        "backlog": {},     # "<owner>|<work_id>" -> latest projected row
        "asks": {},        # team ask id -> {asker, body, level, members, state, holder, lease_until, passes, answer}
        "retracted": sorted(e["body"]["target"] for e in entries if e["kind"] == "retract"),
    }
    live = active_entries(entries)
    redacted = {e["body"]["target"] for e in live if e["kind"] == "redact"}
    for e in live:
        kind, body = e["kind"], e["body"]
        if kind == "source":
            origin = body.get("origin", {})
            role = origin.get("role", "other")
            # P4 k3(b): a source a company server took in through an employee's token carries capture.via (the
            # server stamps it and overwrites any client value). It is judged on that employee, never on the role
            # it claims: it is never a human-role source. The claimed role stays visible as claimed_role.
            cap = body.get("capture")
            via = cap.get("via") if isinstance(cap, dict) and isinstance(cap.get("via"), str) and cap.get("via") \
                else None
            claimed = None
            # P4c: the server also stamps capture.vouched_by (an owner vouch for this employee in this project) on an
            # authenticated capture claiming role human. Only with via (a server stamp) and non-null auth does it
            # count; such a source is human, its via kept. vouched_by without via (a local log) is ignored.
            vouched = cap.get("vouched_by") if via is not None and isinstance(cap.get("vouched_by"), str) \
                and cap.get("vouched_by") and role == "human" and origin.get("auth") else None
            if via is not None and vouched is None:
                claimed, role = role, "other"
            qs = body.get("quote_source", "event")
            if role == "secretary":
                qs = "secondhand"
            src = {
                "id": e["id"], "seq": e["seq"], "role": role, "direction": origin.get("direction", "in"),
                "thread": origin.get("thread"), "sender": origin.get("sender"),
                "auth": copy.deepcopy(origin.get("auth")),
                "quote_source": qs, "capture": copy.deepcopy(body.get("capture", {})),
                "part": copy.deepcopy(body.get("part")), "redacted": e["id"] in redacted,
            }
            if via is not None:
                src["via"], src["claimed_role"] = via, claimed if vouched is None else role
            if vouched is not None:
                src["vouched_by"] = vouched
            src["ceiling"] = _ceiling(src)
            state["sources"][e["id"]] = src
            state["coverage"].setdefault(e["id"], [])
        elif kind in ("intent", "lesson"):
            rec = {
                "id": e["id"], "kind": kind, "seq": e["seq"], "author": e["author"],
                "title": body.get("title", ""), "sources": list(body.get("sources", [])),
                "flags": [], "claims": [],
            }
            if kind == "intent":
                rec["act"] = body.get("act")
                rec["open"] = copy.deepcopy(body.get("open"))
                for c in body.get("claims", []):
                    ref = f"{e['id']}#{c['cid']}"
                    state["claims"][ref] = {
                        "record": e["id"], "cid": c["cid"], "text": c["text"], "head": ref,
                        "superseded_by": None, "confirmed": None, "links": [],
                    }
                    rec["claims"].append(c["cid"])
            else:
                rec["lesson_kind"] = body.get("lesson_kind")
                rec["statement"] = body.get("statement", "")
                rec["status"] = "proposed"
                rec["disputed_with"] = []
            state["records"][e["id"]] = rec
        elif kind == "relate":
            _apply_relate(state, body, e)
        elif kind == "status":
            rec = state["records"].get(body["target"])
            if rec and rec["kind"] == "lesson":
                rec["status"] = body["to"]
                if body["to"] != "disputed":
                    rec["disputed_with"] = []
        elif kind == "confirm":
            claim = state["claims"].get(body["target"])
            if claim:
                claim["confirmed"] = {"entry": e["id"], "source": body.get("source")}
        elif kind == "considered":
            state["coverage"].setdefault(body["source"], []).append(e["id"])
        elif kind == "binding":
            state["bindings"][body["binding_id"]] = copy.deepcopy(body)
        elif kind == "post":
            parent = state["posts"].get(body.get("reply_to") or "")
            gone = bool(body.get("redacted")) or e["id"] in redacted  # backlog 27: placeholder keeps the thread
            state["posts"][e["id"]] = {
                "id": e["id"], "author": e["author"], "topic": "(redacted)" if gone else body.get("topic", ""),
                "gist": "" if gone else _post_gist(body.get("body", "")),
                "mentions": [] if gone else list(body.get("mentions", [])),
                "reply_to": body.get("reply_to"), "root": parent["root"] if parent else e["id"],
                "refs": [] if gone else list(body.get("refs", [])), "seq": e["seq"], "at": e["at"], "replies": [],
                "redacted": gone,
            }
            if parent:
                parent["replies"].append(e["id"])
        elif kind == "backlog":
            row = {k: copy.deepcopy(body.get(k)) for k in (
                "work_id", "title", "origin", "status", "waiting_for", "evidence", "priority")}
            if body.get("blocked_by"):
                row["blocked_by"] = copy.deepcopy(body["blocked_by"])
            row.update({"owner": e["author"], "entry": e["id"], "seq": e["seq"], "at": e["at"]})
            k = f"{e['author']}|{body.get('work_id')}"
            if body.get("status") == "unpublished":
                state["backlog"].pop(k, None)
            else:
                state["backlog"][k] = row
        elif kind == "ask":
            gone = bool(body.get("redacted")) or e["id"] in redacted
            state["asks"][e["id"]] = {
                "id": e["id"], "asker": e["author"], "body": "" if gone else body.get("body", ""),
                "gist": "" if gone else _post_gist(body.get("body", "")), "level": body.get("level", "normal"),
                "origin_event": body.get("origin_event"), "work_id": body.get("work_id"),
                "members": list(body.get("members", [])), "seq": e["seq"], "at": e["at"], "state": "open",
                "holder": None, "lease_until": None, "passes": [], "answer": None, "closed": None, "redacted": gone,
                "legs": {},
            }
        elif kind in ASK_STEP_KINDS:
            _apply_ask_step(state["asks"].get(body.get("ask") or ""), kind, body, e, redacted)
    _finish(state)
    return state


def _apply_ask_step(ask, kind: str, body: dict, e: dict, redacted: set) -> None:
    """Team ask T1: claim -> claimed by the author until lease_until; pass -> open again (closed as nobody could
    answer once every member has passed, v1); answer -> answered (final); close -> closed (final)."""
    if ask is None:
        return
    if kind == "ask_leg":  # T2: a leg is sent while the ask is live; it is stood down (handled) once it ended
        member = body.get("member") or ""
        if body.get("handled"):
            if member in ask["legs"]:
                ask["legs"][member]["handled"] = e["at"]
        elif ask["state"] not in ("answered", "closed"):
            ask["legs"][member] = {"envelope": body.get("envelope"), "at": e["at"], "handled": None}
        return
    if ask["state"] in ("answered", "closed"):
        return
    if kind == "ask_claim":
        # C2b: the asker's home notes a remote member's leg claim (body member); otherwise the author claims.
        ask.update(state="claimed", holder=body.get("member") or e["author"], lease_until=body.get("lease_until"))
    elif kind == "ask_pass":
        member = body.get("member")
        if member:  # T1 gap: the asker noted a member with no home on this host (projects._validate_offhost_pass)
            if ask["holder"] == member:
                ask.update(state="open", holder=None, lease_until=None)
            ask["passes"].append({"by": member, "reason": body.get("reason", ""), "at": e["at"],
                                  "noted_by": e["author"]})
        else:
            if ask["holder"] == e["author"]:
                ask.update(state="open", holder=None, lease_until=None)
            if body.get("release"):
                return  # the engine gave a claim back because no session started: not a pass (v1)
            ask["passes"].append({"by": e["author"], "reason": body.get("reason", ""), "at": e["at"]})
        passed = {p["by"] for p in ask["passes"]}
        if ask["members"] and set(ask["members"]) <= passed:
            ask.update(state="closed", holder=None, lease_until=None,
                       closed={"reason": NOBODY, "by": None, "at": e["at"], "entry": e["id"]})
    elif kind == "ask_answer":
        gone = bool(body.get("redacted")) or e["id"] in redacted
        by = body.get("member") or e["author"]  # T2: the asker notes a remote member's answer (noted_by)
        ask.update(state="answered", holder=by, lease_until=None,
                   answer={"by": by, "body": "" if gone else body.get("body", ""), "at": e["at"],
                           "entry": e["id"], "redacted": gone})
        if body.get("member"):
            ask["answer"]["noted_by"] = e["author"]
    elif kind == "ask_close":
        ask.update(state="closed", holder=None, lease_until=None,
                   closed={"reason": body.get("reason", ""), "by": e["author"], "at": e["at"], "entry": e["id"]})


def _post_gist(text: str) -> str:
    data = " ".join(str(text).split()).encode("utf-8")
    if len(data) <= POST_GIST:
        return data.decode("utf-8")
    return data[:POST_GIST].decode("utf-8", "ignore") + "…"


def _head(state: dict, ref: str) -> str:
    seen = set()
    while ref in state["claims"] and state["claims"][ref]["head"] != ref and ref not in seen:
        seen.add(ref)
        ref = state["claims"][ref]["head"]
    return ref


def _apply_relate(state: dict, body: dict, e: dict) -> None:
    rel, src, target = body.get("rel"), body.get("from"), body.get("target")
    if not isinstance(src, str) or not isinstance(target, str):
        return  # Issue #3: a malformed relate written before validation existed has no effect (never crash).
    tid, tcid = split_ref(target)
    if rel == "revises" and tcid is not None:
        claim = state["claims"].get(target)
        if claim is not None:
            claim["head"] = src
            claim["superseded_by"] = src
    elif rel == "revises":
        rec = state["records"].get(tid)
        if rec and rec["kind"] == "lesson":
            rec["status"] = "superseded"
    elif rel == "disputes":
        sid, _ = split_ref(src)
        for a, b in ((tid, sid), (sid, tid)):
            rec = state["records"].get(a)
            if rec and rec["kind"] == "lesson" and rec["status"] not in ("superseded", "retired"):
                rec["status"] = "disputed"
                rec["disputed_with"].append(b)
    if tcid is not None and target in state["claims"]:
        state["claims"][target]["links"].append({"rel": rel, "from": src, "entry": e["id"]})


def _finish(state: dict) -> None:
    sources = state["sources"]
    for ref, claim in state["claims"].items():
        claim["head"] = _head(state, ref)
        claim["status"] = "current" if claim["head"] == ref else "superseded"
    for rec in state["records"].values():
        cited = [sources[s] for s in rec["sources"] if s in sources]
        flags = set()
        if cited and all(s["redacted"] for s in cited):
            flags.add("withdrawn")
        if any(s["quote_source"] == "secondhand" for s in cited):
            flags.add("secondhand")
        for vid in sorted({s["vouched_by"] for s in cited if s.get("vouched_by") and not s["redacted"]}):
            flags.add(vouch_label(vid))  # P4c: never mistaken for a local human (Codex, event-611e8651)
        if rec["kind"] == "intent" and any(s.get("via") and not s.get("vouched_by") for s in cited):
            flags.add("token-claimed-source")  # P4 k3(b): never written now; kept visible if a log holds one
        live = [s for s in cited if not s["redacted"]]
        rec["ceiling"] = "verified" if live and all(s["ceiling"] == "verified" for s in live) else (
            "observed" if live else "none")
        if rec["ceiling"] == "observed":
            flags.add("observed-only")
        if rec["kind"] == "intent":
            current = [c for c in rec["claims"] if state["claims"][f"{rec['id']}#{c}"]["status"] == "current"]
            rec["status"] = "withdrawn" if "withdrawn" in flags else ("current" if current else "superseded")
            if rec.get("open"):
                flags.add("open")
            threads = {s["thread"] for s in cited}
            if len(threads) == 1 and None not in threads:
                (thread,) = threads
                last = max(s["seq"] for s in cited)
                # Backlog 47: only a later uncovered message from a human the intent already cites counts;
                # replies by employees or relays in the same thread are noise. Cited sources with no
                # human sender (files, legacy entries) keep the old rule: any later uncovered source.
                people = {s["sender"] for s in cited if s["role"] == "human" and s["sender"]}
                if any(s["thread"] == thread and s["seq"] > last and not state["coverage"].get(sid)
                       and (not people or (s["role"] == "human" and s["sender"] in people))
                       for sid, s in sources.items()):
                    flags.add("newer-source-exists")
        elif rec["status"] == "disputed":
            flags.add("disputed")
        rec["flags"] = sorted(flags)
