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
from .projects import ASK_LEASE_SECONDS, ASK_NOT_ON_THIS_HOST, ProjectError, ProjectStore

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


def _due(ask: dict) -> str:
    made = datetime.strptime(ask["at"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    return (made + timedelta(seconds=ASK_LEASE_SECONDS)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _note_offhost(store, ps, asks_: dict, me: str, here) -> bool:
    """The asker's home: note each member with no home on this host as passed, once the ask is a lease old.
    Returns True when anything was appended (the caller re-reads the state)."""
    now = _now()
    wrote = False
    for ask in asks_.values():
        if ask["asker"] != me or ask.get("redacted") or ask["state"] not in ("open", "claimed") or now < _due(ask):
            continue
        if here is None:
            here = hosted_members(store)
        passed = {p["by"] for p in ask["passes"]}
        for member in ask["members"]:
            if member in here or member in passed or live_holder(ask, now) == member:
                continue
            try:
                ps.append([{"kind": "ask_pass", "body": {"ask": ask["id"], "member": member,
                                                         "reason": NOT_ON_THIS_HOST}}], author=me)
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
