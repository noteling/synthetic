"""inbox_take: a running session takes in the colleague messages that arrived after it started (docs/inbox-take.md).

Without it, a message that arrives during a session waits for the next one, even when the session saw it through
event_search and dealt with it. That next session then starts only to find nothing left to do.

A taken message joins the run's inputs as if it had been there at the start: it is processed when the run finishes
and stays pending when the run fails. Only authenticated messages from employees can be taken. A person's message,
Board posts, team asks, meetings, Desk group turns, and clock, job and engine events always get their own session.
"""

from __future__ import annotations

import json

from .flooraccept import WRAP_SOURCE_SUFFIX
from .ids import EMPLOYEE_ID
from .store import LEVELS, event_level, timestamp

RUN_LIMIT = 20            # messages one session can take in: a busy inbox must not keep a session going for ever
MAX_BYTES = 30000         # of the serialized messages in one result, so the client never spills it to a file


def takeable(store, event, cfg) -> bool:
    """An authenticated message from another employee that nothing else has a claim on."""
    from . import capture
    auth = event.get("auth")
    if event.get("kind") != "message" or not isinstance(auth, dict) or not auth.get("channel"):
        return False
    if not EMPLOYEE_ID.fullmatch(str(event.get("sender") or "")) or capture.is_board(event):
        return False
    if capture.role_of(event, "in", cfg) != "other":
        return False
    if event.get("group_turn") or event.get("desk_request") or store.admission_held(event):
        return False
    if event.get("team_ask") or event.get("team_leg"):  # team_leg: a team ask from another host
        return False
    if str(event.get("source") or "").endswith(WRAP_SOURCE_SUFFIX):  # a meeting to read, maybe a whole transcript
        return False
    ref = event.get("work_ref") if isinstance(event.get("work_ref"), dict) else {}
    work = store._find("works", ref["id"]) if ref.get("found") and ref.get("valid") and ref.get("id") else None
    # A routine left ready when its run ends is quarantined, so a message for one waits for a session of its own.
    return not (work and isinstance(work.get("routine"), dict))


def take(store) -> dict:
    """Move the waiting colleague messages into this run's inputs and return them, urgent first."""
    from . import capture
    if store.run_id is None:
        raise ValueError("inbox_take works only inside a session.")
    cfg = capture.humans(store)  # a malformed humans.json raises: then nobody can be told apart from a person
    with store._tx():
        run = store._get("runs", store.run_id)
        if run["status"] != "running" or run.get("kind") == "meeting":
            raise ValueError("inbox_take needs an active ordinary session.")
        if any(e.get("group_turn") for e in run["events"]):
            raise ValueError("inbox_take isn't available in a Desk group turn.")
        if run.get("inputs_restricted"):
            raise ValueError("This session was started for selected messages only (usage limit); the others wait.")
        pending = store.meeting_pending()
        if pending and pending.get("yield_run") == run["id"]:
            raise ValueError("A meeting is starting: take in nothing new, save your next step and end.")
        earlier = [t["event"] for t in run.get("taken") or []]
        waiting = store.event_pending_select(
            lambda e: e["id"] not in run["event_ids"] and takeable(store, e, cfg), limit=1000)
        waiting.sort(key=lambda e: LEVELS.index(event_level(e)))  # stable: sequence order within a level
        chosen, too_long, size = [], [], 0
        for event in waiting:
            length = len(json.dumps(event, ensure_ascii=False).encode("utf-8"))
            if length > MAX_BYTES:
                too_long.append(event["id"])  # never taken unread
            elif len(earlier) + len(chosen) < RUN_LIMIT and size + length <= MAX_BYTES:
                chosen.append(event)
                size += length
            else:
                break  # keep the order: nothing later goes ahead of one that waits
        if chosen:
            now = timestamp()
            run["event_ids"] = run["event_ids"] + [e["id"] for e in chosen]
            run["events"] = run["events"] + chosen
            run["taken"] = list(run.get("taken") or []) + [dict(event=e["id"], at=now) for e in chosen]
            levels = dict(run.get("levels") or {})
            for event in chosen:
                levels[event_level(event)] = levels.get(event_level(event), 0) + 1
            run["levels"] = levels
            store._save("runs", run, "run.inputs_taken")
    result = dict(taken=chosen, left=len(waiting) - len(chosen))
    if earlier:
        result["taken_earlier"] = earlier
    if too_long:
        result["too_long"] = too_long
    return result


TOOLS = [{
    "name": "inbox_take",
    "description": "Take in the messages from colleagues that arrived after this session started. They become inputs "
                   "of this session: handle each one now, or record it in a work left ready. They won't wake you "
                   "again once this session finishes; if it fails, they stay pending. taken holds the full messages, "
                   "urgent first; left counts those still waiting for the next session (at most %d per session; "
                   "too_long lists the ones too large to take). taken_earlier lists what this session already took. "
                   "Messages from people, Board posts, team asks, meetings and scheduled work are never taken: they "
                   "start a session of their own." % RUN_LIMIT,
    "inputSchema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
}]
NAMES = {t["name"] for t in TOOLS}
MUTATIONS = set(NAMES)


def call(store, name, arguments):
    if name != "inbox_take":
        raise ValueError("Unknown tool: %s" % name)
    return take(store)
