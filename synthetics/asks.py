"""Team ask T1 ("@here"): one question to a project's members; the first claim holds it, the others stand down.

Design: reviews/team-ask freeze-r0 P0.md, Codex GO with rulings u1-u6 and additions v1-v3. The ledger is the
project log (entry kinds ask, ask_claim, ask_pass, ask_answer, ask_close; projects.ProjectStore._validate_ask);
this module is the engine side in each home:

- scan: a member home gets one local input per ask (source board:<project>, so every Board protection applies:
  never human, never captured, never a limit bypass); the asker's home turns an answer, or "nobody could answer"
  once every member has passed (v1), into the answer of its team question record, which wakes linked work; the
  team question shows who holds the ask and how many passed (v3), without waking anyone.
- settle: an input whose ask is answered, closed or passed by this home is consumed with no session.
- held (admission_held): a member input starts or joins a session only while this home holds a live claim.
- claim: right before a session starts, open asks among the pending inputs are claimed (one transaction per ask
  in the project log, so two homes never both win); release undoes a claim when no session started.
- end_session: when the session ends (finished or failed), every claim it still holds is passed with reason
  session_ended; the lease (30 min) is only the backstop for a dead engine.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import capture, sharedstatus
from .projects import (ASK_LEASE_SECONDS, ASK_LEG_FAILED, ASK_NOT_ON_THIS_HOST, ASK_ROUTED_CAP_SECONDS, ProjectError,
                       ProjectStore)

SETTLED = "team-ask-settled"  # processed_run of a member input consumed without a session
TEAM = "team:"
SESSION_ENDED = "session_ended"
NOBODY_TEXT = "Nobody could answer: every member passed."
PASS_LINES = 5
NOT_ON_THIS_HOST = ASK_NOT_ON_THIS_HOST


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _opener(store):
    def opener(project):
        path = capture.project_path(store, project)
        if not path.exists():
            raise LookupError("unknown_project: no project %s" % project)
        return ProjectStore(path, project)
    return opener


def _me(store) -> str:
    return capture.home_id(store)


def team_of(event: dict):
    """(project, ask_id, role) of a team-ask input, else None. role: member | answer."""
    t = event.get("team_ask") if isinstance(event, dict) else None
    if not isinstance(t, dict) or not t.get("project") or not t.get("ask"):
        return None
    return t["project"], t["ask"], t.get("role") or "member"


def _ask(store, project: str, ask_id: str, opener=None):
    with (opener or _opener(store))(project) as ps:
        return (ps.state().get("asks") or {}).get(ask_id)


def live_holder(ask: dict, now: str | None = None):
    """The home holding a live claim, else None (an expired lease holds nothing)."""
    if not ask or ask.get("state") != "claimed":
        return None
    return ask["holder"] if (ask.get("lease_until") or "") > (now or _now()) else None


def _pending_inputs(store):
    rows = store.db.execute("SELECT data FROM events WHERE processed_run IS NULL "
                            "AND json_extract(data,'$.team_ask.role')='member' ORDER BY seq").fetchall()
    return [json.loads(r[0]) for r in rows]


def hosted_members(store) -> set:
    """Employee IDs with a home on this host: this home, and every sibling home whose engine published
    shared/status.json (the export Lookout reads; no other home's database is opened)."""
    here = {_me(store)}
    root = Path(store.home).parent
    try:
        children = list(root.iterdir())
    except OSError:
        return here
    for child in children:
        if child.is_dir():
            employee = (sharedstatus.read(child) or {}).get("employee")
            if isinstance(employee, str) and employee:
                here.add(employee)
    return here


def _due(ask: dict, seconds: int = ASK_LEASE_SECONDS) -> str:
    made = datetime.strptime(ask["at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    return (made + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


ROUTED_KEY = "team_ask_routed"  # capture_meta: {"members": [...], "at": stamp} = the client's last asks-out --member list


def routed_members(store) -> set:
    """T2 r-1 (Codex 12-10): the members this home's relay client last said it routes (asks-out --member). Such a
    member is never counted not_on_this_host: it waits for its leg, or is passed leg_failed after the cap."""
    store.db.execute("CREATE TABLE IF NOT EXISTS capture_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    row = store.db.execute("SELECT v FROM capture_meta WHERE k=?", (ROUTED_KEY,)).fetchone()
    try:
        members = json.loads(row[0]).get("members") if row is not None else None
    except (ValueError, AttributeError):
        return set()
    return {m for m in members if isinstance(m, str)} if isinstance(members, list) else set()


def _record_routed(store, members) -> None:
    """Keep the routed list current. The stamp says when this list was first written; it is rewritten only when
    the list changes, so a client on a timer doesn't write every pass."""
    members = sorted(set(members))
    if routed_members(store) == set(members):
        return
    store.db.execute("INSERT INTO capture_meta(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                     (ROUTED_KEY, json.dumps({"members": members, "at": _now()})))


def _note_offhost(store, ps, asks_: dict, me: str, here) -> bool:
    """The asker's home: note each member with no home on this host as passed, once the ask is a lease old.
    T2 r-1: a member the relay client routes (routed_members) is skipped while it waits for its leg; if no leg is
    recorded within ASK_ROUTED_CAP_SECONDS of the ask, it is passed leg_failed instead.
    Returns True when anything was appended (the caller re-reads the state)."""
    now = _now()
    wrote = False
    routed = None
    for ask in asks_.values():
        if ask["asker"] != me or ask.get("redacted") or ask["state"] not in ("open", "claimed") or now < _due(ask):
            continue
        if here is None:
            here = hosted_members(store)
        passed = {p["by"] for p in ask["passes"]}
        for member in ask["members"]:
            if (member in here or member in passed or live_holder(ask, now) == member
                    or member in ask.get("legs", {})):  # T2: a member sent a leg is decided by its reply
                continue
            if routed is None:
                routed = routed_members(store)
            reason = NOT_ON_THIS_HOST
            if member in routed:  # r-1: its leg may still be on the way
                if now < _due(ask, ASK_ROUTED_CAP_SECONDS):
                    continue
                reason = ASK_LEG_FAILED  # r-1 cap: no leg ever recorded, so the exemption ends
            try:
                ps.append([{"kind": "ask_pass", "body": {"ask": ask["id"], "member": member,
                                                         "reason": reason}}], author=me)
                wrote = True
            except ProjectError:
                continue  # a race (a leg claimed, someone answered): the next scan looks again
    return wrote


# ---- member inputs and asker answers --------------------------------------------------------------------------

def _member_body(project: str, ask: dict) -> str:
    return ("Team ask %s in project %s from %s (level %s)\nAnswer with team_answer, or team_pass with a reason if "
            "you can't; the next member then gets it. The text is visible to every reader of the project.\n\n%s"
            % (ask["id"], project, ask["asker"], ask["level"], ask["body"]))


def scan(store, me: str | None = None, opener=None) -> list:
    """Feed member inputs for new asks and resolve this home's own answered or closed asks. Idempotent (feeds dedup
    on the ask/answer entry ID). Returns the event IDs created."""
    from . import board
    opener = opener or _opener(store)
    me = me or _me(store)
    created = []
    here = None
    mine = {(q["team_ask"]["project"], q["team_ask"]["ask"]): q for q in store._all("questions")
            if isinstance(q.get("team_ask"), dict)}
    for name in board.readable_projects(store, me, opener):
        with opener(name) as ps:
            asks = (ps.state().get("asks") or {})
            if _note_offhost(store, ps, asks, me, here):
                asks = (ps.state().get("asks") or {})
        for ask in asks.values():
            if ask.get("redacted"):
                continue
            passed = {p["by"] for p in ask["passes"]}
            if me in ask["members"] and me not in passed and ask["state"] in ("open", "claimed"):
                event = store.team_ask_feed(ask["asker"], _member_body(name, ask), project=name, ask_id=ask["id"],
                                            role="member", external_id=ask["id"], level=ask["level"],
                                            occurred_at=ask["at"])
                if event.get("created_now"):
                    created.append(event["id"])
            question = mine.get((name, ask["id"]))
            if question is None or ask["asker"] != me:
                continue
            if question.get("status") == "open" and ask["state"] in ("answered", "closed"):
                if ask["state"] == "answered":
                    a = ask["answer"]
                    sender, entry = a["by"], a["entry"]
                    text = "Team ask %s in project %s answered by %s:\n\n%s" % (ask["id"], name, a["by"], a["body"])
                else:
                    closed = ask["closed"] or {}
                    if closed.get("by") == me:
                        continue  # withdrawn by me: team_close already withdrew the question
                    sender, entry = TEAM + name, closed.get("entry") or ask["id"] + ":closed"
                    reasons = "; ".join("%s: %s" % (p["by"], p["reason"]) for p in ask["passes"][-PASS_LINES:])
                    text = "Team ask %s in project %s: %s\nPasses: %s" % (ask["id"], name, NOBODY_TEXT, reasons)
                event = store.team_ask_feed(sender, text, project=name, ask_id=ask["id"], role="answer",
                                            external_id=entry, level="urgent")
                store.team_ask_answered(question["id"], event["id"],
                                        outcome="answered" if ask["state"] == "answered" else "nobody")
                created.append(event["id"])
            elif question.get("status") == "open":
                store.team_ask_progress(question["id"], holder=live_holder(ask), passes=len(ask["passes"]))
    return created


def settle(store, me: str | None = None, opener=None) -> list:
    """Consume member inputs whose ask no longer needs this home (answered, closed, passed by me). No session."""
    opener = opener or _opener(store)
    me = me or _me(store)
    done = []
    for event in _pending_inputs(store):
        project, ask_id, _ = team_of(event)
        try:
            ask = _ask(store, project, ask_id, opener)
        except LookupError:
            ask = None
        passed = {p["by"] for p in (ask or {}).get("passes", [])}
        if ask is None or ask.get("redacted") or ask["state"] in ("answered", "closed") or me in passed:
            store.team_ask_settle(event["id"], ask["state"] if ask else "gone")
            done.append(event["id"])
    return done


def held(store, event: dict, me: str | None = None, opener=None) -> bool:
    """admission_held for a member input: held unless this home holds a live claim on its ask."""
    found = team_of(event)
    if found is None or found[2] != "member":
        return False
    try:
        ask = _ask(store, found[0], found[1], opener)
    except LookupError:
        return True
    return live_holder(ask) != (me or _me(store))


def claim(store, me: str | None = None, opener=None) -> list:
    """Claim every open ask among this home's pending inputs (one project transaction each). Returns the claimed
    (project, ask_id) pairs; a lost race or a live claim elsewhere leaves the input held."""
    opener = opener or _opener(store)
    me = me or _me(store)
    got = []
    for event in _pending_inputs(store):
        project, ask_id, _ = team_of(event)
        if not store.event_wakes(event) and not store.runnable_work() and not _other_waking(store):
            continue  # #170: a young background ask waits for a session that starts anyway
        try:
            with opener(project) as ps:
                ask = (ps.state().get("asks") or {}).get(ask_id)
                if ask is None or live_holder(ask) == me:
                    continue
                ps.append([{"kind": "ask_claim", "body": {"ask": ask_id}}], author=me)
        except (ProjectError, LookupError):
            continue
        got.append((project, ask_id))
    return got


def _other_waking(store) -> bool:
    return bool(store.event_pending_select(lambda e: team_of(e) is None and not store.admission_held(e)
                                           and store.event_wakes(e), limit=1))


def release(store, claimed: list, me: str | None = None, opener=None) -> None:
    """No session started after claim(): give the claims back without counting a pass (v1 counts real passes)."""
    opener = opener or _opener(store)
    me = me or _me(store)
    for project, ask_id in claimed:
        try:
            with opener(project) as ps:
                ps.append([{"kind": "ask_pass", "body": {"ask": ask_id, "release": True}}], author=me)
        except (ProjectError, LookupError):
            continue


def end_session(store, run: dict, me: str | None = None, opener=None) -> list:
    """The session ended: pass every ask this run carried that this home still holds (reason session_ended)."""
    opener = opener or _opener(store)
    me = me or _me(store)
    passed = []
    for event in run.get("events") or []:
        found = team_of(event)
        if found is None or found[2] != "member":
            continue
        project, ask_id, _ = found
        try:
            with opener(project) as ps:
                ask = (ps.state().get("asks") or {}).get(ask_id)
                if ask is None or ask["state"] != "claimed" or ask["holder"] != me:
                    continue
                ps.append([{"kind": "ask_pass", "body": {"ask": ask_id, "reason": SESSION_ENDED}}], author=me)
        except (ProjectError, LookupError):
            continue
        passed.append(ask_id)
    return passed


def snapshot_lines(store, me: str | None = None, opener=None) -> list:
    """v2: one line per ask this home holds now, with the earlier pass reasons so it doesn't repeat a dead end."""
    from . import board
    opener = opener or _opener(store)
    me = me or _me(store)
    out = []
    for name in board.readable_projects(store, me, opener):
        with opener(name) as ps:
            asks = ps.state().get("asks") or {}
        for ask in asks.values():
            if live_holder(ask) != me or ask.get("redacted"):
                continue
            line = {"ask": ask["id"], "project": name, "asker": ask["asker"], "until": ask["lease_until"],
                    "do": "team_answer, or team_pass with a reason"}
            if ask["passes"]:
                line["passed"] = ["%s: %s" % (p["by"], p["reason"]) for p in ask["passes"][-PASS_LINES:]]
            out.append(line)
    return out


# ---- T2: legs to remote members through the asker's relay client (channel feature team_ask) -------------------
# Codex t1 R-a (12-10): the asker's ledger is the only truth. The client names the members it routes (condition b:
# nobody else ever gets the body), records each leg it sent, and brings back the member's answer or structured pass
# (condition a: a text-only reply is an answer; the engine never parses "pass:").

LEG_FAILED = ASK_LEG_FAILED
LEG_KINDS = ("answer", "pass", "failed")


def legs_out(store, members, me: str | None = None, opener=None) -> list:
    """Lines for the client: a leg to send per (ask, routed member), and an `ended` line per leg still to stand down."""
    from . import board
    opener = opener or _opener(store)
    me = me or _me(store)
    routed = set(members)
    _record_routed(store, routed)  # r-1: these members are exempt from the 30-min not_on_this_host pass
    here = None
    out = []
    for name in board.readable_projects(store, me, opener):
        with opener(name) as ps:
            asks_ = ps.state().get("asks") or {}
        for ask in asks_.values():
            if ask["asker"] != me or ask.get("redacted"):
                continue
            legs = ask.get("legs") or {}
            if ask["state"] in ("answered", "closed"):
                for member, leg in sorted(legs.items()):
                    if not leg.get("handled"):
                        out.append({"project": name, "ask": ask["id"], "member": member, "ended": ask["state"],
                                    "envelope": leg.get("envelope")})
                continue
            if here is None:
                here = hosted_members(store)
            passed = {p["by"] for p in ask["passes"]}
            for member in ask["members"]:
                if member in routed and member not in here and member not in passed and member not in legs:
                    out.append({"project": name, "ask": ask["id"], "member": member, "level": ask["level"],
                                "at": ask["at"], "body": _leg_body(name, ask)})
    return out


def _leg_body(project: str, ask: dict) -> str:
    return ("Team ask %s in project %s from %s (level %s)\nReply to this message to answer; the first answer from "
            "anyone on the team is final. If you can't, use team_pass with event=<this event> and a reason.\n\n%s"
            % (ask["id"], project, ask["asker"], ask["level"], ask["body"]))


def _project_ask(item):
    for field in ("project", "ask", "member"):
        if not isinstance(item.get(field), str) or not item[field].strip():
            raise ValueError("%s is required nonempty text" % field)
    return item["project"], item["ask"], item["member"]


def leg_record(store, item, me: str | None = None, opener=None) -> str:
    """Record one sent leg ({project, ask, member, envelope_id}) or stand one down ({..., handled: true}).
    Returns recorded | duplicate | final. Raises ProjectError/LookupError/ValueError for the caller to map."""
    opener = opener or _opener(store)
    me = me or _me(store)
    project, ask_id, member = _project_ask(item)
    handled = item.get("handled")
    if handled is not None and handled is not True:
        raise ValueError("handled must be true or absent")
    with opener(project) as ps:
        ask = (ps.state().get("asks") or {}).get(ask_id)
        leg = ((ask or {}).get("legs") or {}).get(member)
        if handled:
            if leg is not None and leg.get("handled"):
                return "duplicate"
            ps.append([{"kind": "ask_leg", "body": {"ask": ask_id, "member": member, "handled": True}}], author=me)
            return "recorded"
        envelope = item.get("envelope_id")
        if leg is not None and leg.get("envelope") == envelope:
            return "duplicate"
        if ask is not None and ask["state"] in ("answered", "closed") and leg is None:
            return "final"
        ps.append([{"kind": "ask_leg", "body": {"ask": ask_id, "member": member, "envelope": envelope}}], author=me)
        return "recorded"


def leg_in(store, item, me: str | None = None, opener=None) -> str:
    """A remote member's reply on its leg: kind answer (body), pass (reason) or failed (the relay rejected or
    expired the leg). Returns recorded | duplicate | late (the ask had already ended: feed the text as a plain
    message). Raises ProjectError/LookupError/ValueError for the caller to map."""
    opener = opener or _opener(store)
    me = me or _me(store)
    project, ask_id, member = _project_ask(item)
    kind = item.get("kind")
    if kind not in LEG_KINDS:
        raise ValueError("kind must be one of %s" % ", ".join(LEG_KINDS))
    if kind == "answer":
        entry = {"kind": "ask_answer", "body": {"ask": ask_id, "member": member, "body": item.get("body")}}
    else:
        reason = item.get("reason") if kind == "pass" else LEG_FAILED
        entry = {"kind": "ask_pass", "body": {"ask": ask_id, "member": member, "reason": reason}}
    with opener(project) as ps:
        ask = (ps.state().get("asks") or {}).get(ask_id)
        if ask is not None:
            answer = ask.get("answer") or {}
            if kind == "answer" and answer.get("by") == member and answer.get("body") == item.get("body"):
                return "duplicate"
            if kind != "answer" and any(p["by"] == member and p["reason"] == entry["body"]["reason"]
                                        for p in ask["passes"]):
                return "duplicate"
        try:
            ps.append([entry], author=me)
        except ProjectError as exc:
            if exc.code in ("already_answered", "ask_final", "already_passed"):
                return "late"
            raise
    return "recorded"


def leg_claim(store, item, me: str | None = None, opener=None) -> dict:
    """C2b (Codex e3): a remote member's claim on its leg, from its relay client before the leg is fed. Returns
    {result: granted, lease_until} (noted in the project log as that member's claim; a repeat while it holds is
    granted again), {result: held_by, held_by: {employee, until}} (another live holder: the leg waits) or
    {result: final, state} (the ask ended or the member passed: the asker's client stands the leg down)."""
    opener = opener or _opener(store)
    me = me or _me(store)
    project, ask_id, member = _project_ask(item)
    with opener(project) as ps:
        ask = (ps.state().get("asks") or {}).get(ask_id)
        if ask is None:
            raise LookupError("unknown_ask: %s is not a team ask in %s" % (ask_id, project))
        if ask["asker"] != me:
            raise ValueError("this home did not ask %s" % ask_id)
        if ask["state"] in ("answered", "closed") or member in {p["by"] for p in ask["passes"]}:
            return {"result": "final", "state": ask["state"] if ask["state"] in ("answered", "closed") else "passed"}
        if live_holder(ask) == member:
            return {"result": "granted", "lease_until": ask["lease_until"]}
        try:
            ps.append([{"kind": "ask_claim", "body": {"ask": ask_id, "member": member}}], author=me)
        except ProjectError as exc:
            if exc.code == "held":
                return {"result": "held_by", "held_by": {"employee": exc.detail.get("holder"),
                                                          "until": exc.detail.get("lease_until")}}
            raise
        ask = (ps.state().get("asks") or {}).get(ask_id)
    return {"result": "granted", "lease_until": ask["lease_until"]}
