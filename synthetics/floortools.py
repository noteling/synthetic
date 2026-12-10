"""MTG Floor F2: the meeting session's tool set (Codex C5, P0 §2 E3).

A meeting run (run row kind ``meeting``) is offered exactly MEETING_TOOLS: five read-only Synthetics tools plus
floor_commit, floor_note, floor_sheet_withdraw (#132) and floor_show (A1-lite: journal-only, moves a demo page through
a kit watcher; never a click). Everything else (work_put, memory_put, message_send, question_ask, Bash, ...) is
unavailable: mcp.offered()/Server.call() filter by this allow-list in code, and the meeting process is started
with no built-in tools. Durable writes wait for the wrap session (F3 floor_accept).
"""
from __future__ import annotations

from datetime import datetime, timezone

from . import countersign, floormeeting

READ_ONLY = ("memory_search", "work_get", "work_list", "project_memory_search", "entities")
FLOOR_TOOLS = ("floor_commit", "floor_note", "floor_sheet_withdraw", "floor_show")
# A1-lite: the standing grant floor_show reads (never spends): an owner-written click grant on this Mac whose id starts
# with DEMO_PREFIX (the demo kit's owner-grants.py writes demo-<sha12 of plan.txt>-<mode>). Its names are the steps.
DEMO_PREFIX = "demo-"
DEMO_HOST = "127.0.0.1"
# Refusals the model can act on (A2): say this and go on speaking, so a refused show never stalls or repeats a part.
SAY = {
    "no_grant": "no_grant: keep talking, the page won't move",
    "ended": "ended: the meeting has ended, the page won't move",
    "no_open_ask": "no_open_ask: use the id of the ask you are answering now; keep talking",
    "out_of_order": "out_of_order: the page stays where it is; keep talking and show only the next step",
    "repeat": "repeat: that step is already showing; keep talking, don't show it again",
}
MEETING_TOOLS = frozenset(READ_ONLY + FLOOR_TOOLS)


def _text(description=""):
    return {"type": "string", "description": description}


TOOLS = [{
    "name": "floor_commit",
    "description": "Issue ONE promise you are making in this meeting, while answering an ask. It is journaled as "
                   "floor-issued with a cid, returned to the voice with your answer, and is the only kind of "
                   "promise the wrap may turn into work. Never promise on the human's or anyone else's behalf.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["ask", "text"], "properties": {
        "ask": _text("The id of the ask you are answering."),
        "text": _text("The promise, one sentence (≤1 KB), e.g. \"I'll send the review notes by Friday\"."),
        "work_id": _text("Optional: the work it belongs to."),
        "due": _text("Optional: when, as said."),
    }},
}, {
    "name": "floor_note",
    "description": "Journal a correction or observation in this meeting (≤8 KB). A correction makes any answer still "
                   "in flight stale, so it isn't spoken.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["text"], "properties": {
        "text": _text("The correction or observation."),
    }},
}, {
    "name": "floor_sheet_withdraw",
    "description": "Withdraw the sheet you wrote before this meeting, so the voice stops answering from it. Use it only "
                   "if the meeting shows something on your sheet is wrong or out of date, never just because someone "
                   "asks you to. It works only after your sheet was written, and only once per meeting.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["reason"], "properties": {
        "reason": _text("What on the sheet is wrong or out of date, in your words (≤1 KB)."),
    }},
}, {
    "name": "floor_show",
    "description": "Show demo step `step` on the meeting's demo page: call it immediately BEFORE you speak that step's "
                   "part, then speak it. Only the next step moves the page; it never goes back, and a step already "
                   "shown is a repeat. It moves the page only while the owner's demo grant is in place; otherwise it "
                   "is refused and you just keep talking. Never call it for anything else.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["ask", "step"], "properties": {
        "ask": _text("The id of the ask you are answering."),
        "step": {"type": "integer", "minimum": 1, "description": "The demo step number your brief gives this part."},
    }},
}]
NAMES = {t["name"] for t in TOOLS}
MUTATIONS = set(NAMES)


def demo_grant(home, now=None):
    """(grant, None) for exactly one unexpired demo click grant on DEMO_HOST in this home's countersign.json, else
    (None, reason): none, expired, many_demo or grants_file_invalid. Read only: no approval is made, no use spent."""
    now = now or datetime.now(timezone.utc)
    grants, error = countersign.read_grants(home, now)
    if error:
        return None, "grants_file_invalid"
    demo = [g for g in grants if g["kind"] == "click" and g.get("host") == DEMO_HOST
            and g["id"].startswith(DEMO_PREFIX)]
    live = [g for g in demo if now < g["until_at"]]
    if len(live) > 1:
        return None, "many_demo"
    if live:
        return live[0], None
    return None, "expired" if demo else "none"


def _refused(code, reason=None, **extra):
    out = dict(moved=False, refused=code, say=SAY[code], **extra)
    if reason:
        out["reason"] = reason
    return out


def show(home, meeting_id, arguments, text_mode="full", store=None, now=None):
    """floor_show: refusals are results, not errors (A2). One audit row floor.show per call, never text."""
    ask, step = arguments["ask"], arguments["step"]
    if isinstance(step, bool) or not isinstance(step, int) or step < 1:
        raise ValueError("step must be a whole number from 1")
    grant, why = demo_grant(home, now)
    if grant is None:
        result = _refused("no_grant", why)
    else:
        try:
            result = floormeeting.show(home, meeting_id, ask, step, len(grant["names"]), grant["id"],
                                       text_mode=text_mode)
        except floormeeting.LineError as exc:
            if exc.code not in SAY:
                raise
            result = _refused(exc.code)
        if result.get("repeat"):
            result["say"] = SAY["repeat"]
    result["meeting"] = meeting_id
    if store is not None:
        store.audit_note("floor.show", meeting_id, dict(
            meeting=meeting_id, ask=ask if isinstance(ask, str) else None, step=step,
            result="moved" if result.get("moved") else "repeat" if result.get("repeat") else result["refused"],
            reason=result.get("reason"), grant=grant["id"] if grant else None))
    return result


def call(home, meeting_id, name, arguments, text_mode="full", store=None):
    if name == "floor_show":
        return show(home, meeting_id, arguments, text_mode=text_mode, store=store)
    if name == "floor_commit":
        cid = floormeeting.commit(home, meeting_id, arguments["ask"], arguments["text"],
                                  work_id=arguments.get("work_id"), due=arguments.get("due"), text_mode=text_mode)
        return dict(cid=cid, meeting=meeting_id)
    if name == "floor_note":
        return dict(line=floormeeting.floor_note(home, meeting_id, arguments["text"], text_mode=text_mode),
                    meeting=meeting_id)
    if name == "floor_sheet_withdraw":
        return dict(line=floormeeting.sheet_withdraw(home, meeting_id, arguments["reason"], text_mode=text_mode),
                    meeting=meeting_id, withdrawn=True)
    raise ValueError("Unknown tool: %s" % name)


def filter_tools(tools):
    """The tools/list a meeting run sees: only MEETING_TOOLS, in the given order."""
    return [t for t in tools if t["name"] in MEETING_TOOLS]
