"""Small stdio MCP boundary for one employee's durable operations.

Run with ``python -m synthetics.mcp --home PATH``. Protocol output alone goes to
stdout; both the operator and the CLI adapter may launch this process.
"""

import argparse
import fcntl
from datetime import datetime, timezone
import json
import os
import re
import sys

from . import __version__, boundedreads, browser_host, groupview, ledgerline, sharedstatus, workecho, worklist
from .store import Store


def text_property(description=""):
    return {"type": "string", "description": description}


def tool(name, description, properties=None, required=None):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object", "properties": properties or {},
            "required": required or [], "additionalProperties": False,
        },
    }


# F2: compact retrieval defaults for the model. The store returns full records unless asked (CLI, internal
# callers and tests are unchanged); the client's display limit is not measured, so 32000 is a margin we chose.
# Through MCP it is also the most a caller may ask for (#64): the client saves a result too large to show to a
# file outside the home.
SEARCH_BODY_CHARS = 500
SEARCH_MAX_BYTES = 32000
EVENT_CHUNK_CHARS = 30000

KEY = text_property("Stable descriptive key for this intended operation. Reuse after interruption; a different payload with the same key is rejected.")
TOOLS = [
    tool("employee_context", "Read budgeted context entries; sections lists selectable names. Follow next_cursor or concatenate JSON chunks. A changed source invalidates continuation.", {
        "section": text_property("Select a top-level context section."),
        "cursor": text_property("Continuation returned by this tool."),
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 32000},
    }),
    tool("event_get", "Read the original source event by ID, including messages already processed in earlier sessions. Use this to verify the evidence behind a memory. A unique ID prefix of 8+ hex characters is accepted. Without body_offset/body_chars the whole event is returned; when its body_len is over ~30 000, read it in chunks instead: body_offset=0 with body_chars, then body_offset=body_next until body_next is null.", {
        "id": text_property(),
        "body_offset": {"type": "integer", "minimum": 0, "description": "Character offset into the original body; the result has that slice plus body_len, body_offset and body_next (null at the end)."},
        "body_chars": {"type": "integer", "minimum": 1, "description": "Characters of the body to return from body_offset (default %d when only body_offset is given)." % EVENT_CHUNK_CHARS},
    }, ["id"]),
    tool("event_search", "Search original source events across sessions, including processed events. Filter by thread when tracing an ongoing conversation. With since, read in time order with a capped flag (the dream's retrieval). The result is {events, capped, truncated_from, ...}; every event has body_len and body_truncated. A body_truncated event is a preview, not a read: fetch it with event_get. Without since, bodies are cut to body_chars (default %d). Every result stops at limit and before max_bytes (default %d). capped=true means matching events exist that this result leaves out, whichever of the two cut it; capped=false means none does." % (SEARCH_BODY_CHARS, SEARCH_MAX_BYTES), {
        "query": text_property(), "thread": text_property(),
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "body_chars": {"type": "integer", "minimum": 0, "description": "Cut each body to this many characters (default %d without since; full bodies with since unless given)." % SEARCH_BODY_CHARS},
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": SEARCH_MAX_BYTES, "description": "Byte budget of the serialized result (default and maximum %d). The result stops before the item that would exceed it and returns at least one item; a single item too large alone is cut and marked body_truncated." % SEARCH_MAX_BYTES},
        "since": text_property("ISO timestamp with timezone. Only items created at or after it, oldest first, every query word required; the result is {events, since, capped, unread_from, next_cursor, truncated_from}. capped=true means the limit or max_bytes cut the page: unread_from is the created_at of the first item not returned (an omission's from); pass next_cursor as cursor to read the next page. truncated_from is the created_at of the first body_truncated item (null if none): unless you fetch that item with event_get, it bounds your coverage too."),
        "cursor": text_property("next_cursor of the previous since= page: continues strictly after its last item, so items with the same created_at are neither repeated nor skipped."),
    }),
    tool("thread_history", "Read a conversation's incoming messages and your outgoing messages/questions, including processed history. Items are chronological; the first page contains the latest items. Use next_before as before to retrieve older pages. A bound work session excludes inputs outside its captured batch.", {
        "thread": text_property("Stable conversation ID from the incoming event or your outgoing message."),
        "limit": {"type": "integer", "minimum": 1, "maximum": 500},
        "before": {"type": "integer", "minimum": 1},
    }, ["thread"]),
    tool("entity_put", "Remember a person, project, organization, or concept under a stable ID. The employee's own identity cannot be overwritten.", {
        "id": text_property(), "name": text_property(), "kind": text_property(), "description": text_property(),
    }, ["id", "name", "kind"]),
    tool("entities", "Find known people, projects, organizations, and concepts.", {"query": text_property()}),
    tool("memory_put", "Retain a sourced fact, belief, preference, or procedure about an entity. Correct older understanding with replaces. predicate working_context (subject: yourself) is the dream's one bounded working context, shown on its own in every snapshot; only a dream session writes it, replacing the active one, with kind belief or procedure (a reflection, never fact).", {
        "subject": text_property("Existing entity ID, including your identity ID for yourself."),
        "predicate": text_property("What this memory says about the subject."),
        "value": text_property(),
        "kind": {"type": "string", "enum": ["fact", "belief", "preference", "procedure"]},
        "source": text_property("Input event ID, colleague, file, or other supporting evidence."),
        "key": KEY, "replaces": text_property("ID of the obsolete memory this corrects."),
    }, ["subject", "predicate", "value", "source"]),
    tool("memory_search", "Search your memory across projects. Active memories by default; inspect superseded history explicitly when needed. A full memory ID (or a 15+ character prefix) returns that memory first. With since, read in time order with a capped flag (the dream's retrieval). The result is {memories, capped, ...}; it stops at limit and before max_bytes (default %d) with at least one memory. capped=true means matching memories exist that this result leaves out, whichever of the two cut it (narrow the query, or page with since=); capped=false means none does. With match=any, ranked matches count too. Memories are never cut. An empty query-mode page also carries active_total (and subject_total with subject=) and an empty text: no match is not an empty memory. When memories exist it also lists up to 3 newest under newest; they are not matches. A query-mode page with matches may carry more_on_subject: for up to 3 subjects of the matches, how many other active memories are filed under that subject, with a more text naming the memory_search subject= call that reads them." % SEARCH_MAX_BYTES, {
        "query": text_property(), "subject": text_property(),
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": SEARCH_MAX_BYTES, "description": "Byte budget of the serialized result (default and maximum %d)." % SEARCH_MAX_BYTES},
        "include_superseded": {"type": "boolean"},
        "match": {"type": "string", "enum": ["any", "all"],
                  "description": "any (default): every-word matches first, then ranked matches on any distinctive word. all: every word must appear."},
        "since": text_property("ISO timestamp with timezone. Only items created at or after it, oldest first, every query word required; the result is {memories, since, capped, unread_from, next_cursor, truncated_from}. capped=true means the limit or max_bytes cut the page: unread_from is the created_at of the first item not returned (an omission's from); pass next_cursor as cursor to read the next page."),
        "cursor": text_property("next_cursor of the previous since= page: continues strictly after its last item, so items with the same created_at are neither repeated nor skipped."),
    }),
    tool("work_put", "Create or update ongoing work, including commitments and progress. Pass id to update; omitted fields retain their values. Waiting needs something that will end it: an open question or need (link it, or name its ID in waiting_for), a running job, or a future wake_at; waiting_for text alone is refused. A final summary alone does not update work. id, question IDs in waiting_for and evidence refs accept a unique prefix of 8+ hex characters; the full ID is stored. The result is a short echo (under 4 KB): the work's state, set (the fields this call gave), evidence_count and evidence_added (the items this call appended); it does not repeat earlier evidence. work_get reads the whole work.", {
        "title": text_property(), "description": text_property(), "id": text_property(),
        "status": {"type": "string", "enum": ["ready", "waiting", "done", "cancelled"]},
        "waiting_for": text_property(), "wake_at": text_property("ISO 8601 timestamp with an explicit timezone."),
        "priority": {"type": "integer"}, "note": text_property("Progress, evidence, uncertainty, and the next step for a fresh session."),
        "key": KEY,
        "evidence": {
            "type": "array",
            "description": "Completion evidence appended to this work. Required to mark it done: at least one item at level observed or verified. Refs: an event, run, question, message, memory or work ID; a file path (absolute, or relative to your workspace; an ID-like name such as work-notes.md is read as an ID, so give its absolute path); or receipt:/https: references. Your own messages, memories and unanswered questions count only as attempted; cite the source a memory records, a delivered message or a colleague's reply instead. verified needs a colleague's reply or an authenticated answer. The current run is not evidence.",
            "items": {
                "type": "object",
                "properties": {
                    "level": {"type": "string", "enum": ["attempted", "observed", "verified"]},
                    "ref": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["level", "ref"],
            },
        },
        "cancel_reason": text_property("Why this work is being cancelled. Required when status is cancelled."),
        "publish": text_property("Optional: project whose Board backlog shows this work (you need a post grant). Published title, status, waiting_for, evidence refs and priority are visible to that project; description and note never are. \"\" unpublishes. Published or not, the title, status, priority, waiting_for and wake_at of every open work (not done or cancelled) also appear on the host's local Lookout status page (synthetics web); keep private details in the description or note."),
        "origin": {"type": "string", "enum": ["self", "assigned"], "description": "Optional: whether you found this work yourself or it was assigned."},
    }),
    tool("work_list", "Inspect work as trimmed rows, at most max_bytes per page. Default: open work (ready, waiting) in "
         "engine order; closed_count says how many are done or cancelled. status done, cancelled or all gives closed rows, "
         "newest change first (all: open first). title, waiting_for, description and note are cut to 300 characters "
         "(<field>_len, <field>_truncated); evidence is counted, not listed. work_get reads one work. While next_cursor "
         "is not null, pass it as cursor for the next rows.", {
        "status": {"type": "string", "enum": list(worklist.STATUSES), "description": "Default open."},
        "cursor": text_property("next_cursor of the previous page; not together with status. Refused once any listed "
                                "work has changed: then start again without it."),
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 32000},
    }),
    tool("work_get", "Read one assignment and its latest state. shared_with (present only when shared) lists, per linked "
         "question, your other waiting works that share it. At most max_bytes: a work that fits is returned whole. A "
         "larger one returns the newest evidence that fits with evidence_total and evidence_partial true; while "
         "evidence_next_cursor is not null, pass it as evidence_cursor for older items (description and note may then "
         "be cut, with <field>_len and <field>_truncated).", {
        "id": text_property(),
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 32000},
        "evidence_cursor": text_property("evidence_next_cursor of the previous work_get of this work."),
    }, ["id"]),
    tool("floor_accept", "MTG Floor F3: turn ONE promise you issued in a meeting (a cid from the meeting's wrap event, field issued) into work. The only way to record a meeting promise as work: it copies the promise text verbatim (you choose only title and priority), sets origin meeting, cites the wrap event and journal line, and is refused unless the meeting has ended, its journal chain matches the wrap head, and the human did not decline it on the panel. Repeating it for the same cid returns the same work. A promise without a cid is not accepted here: ask the human (question_ask) before recording it.", {
        "meeting": text_property("The meeting ID from the wrap event."),
        "cid": text_property("The issued cid (cid-...)."),
        "title": text_property("Short title for the work."),
        "priority": {"type": "integer", "description": "Optional priority (default 0)."},
    }, ["meeting", "cid", "title"]),
    tool("question_ask", "Queue a question addressed to a colleague and remember that you await their answer. To a human use need_open instead; only an idea that blocks no work may go to them here, starting with \"[suggest] \". Configured adapters may deliver it; queuing is not proof of receipt. Linked work waits until the answer arrives.", {
        "to": text_property(), "body": text_property(), "work_id": text_property(), "key": KEY,
        "recipient_work_id": text_property("Optional: the recipient's own work ID this concerns, if they gave you one. work_id is always your own work; recipient_work_id is theirs and only a hint to them unless the delivery is authenticated."),
        "thread": text_property("Preserve the incoming conversation ID when asking in that conversation."),
        "in_reply_to": text_property("Message/event being replied to; separate from the question ID used to correlate its eventual answer."),
        "project": text_property("Optional: one project this message is for, when you hold a write grant on it. The recipient captures it into that project only if the channel is unbound; your own body is captured too. Omitted: when work_id is your own work published to a project you can write, that project is used (the result's project_default says so, or why not). Pass \"\" for a message about several projects or none."),
        "work_ids": {"type": "array", "items": {"type": "string"}, "description": "Optional: several of your own works this one question blocks (a shared blocker). Each waits on it and any answer wakes all of them; work_id defaults to the first."},
        "relays": {"type": "array", "items": {"type": "string"}, "description": "Optional: when this question carries others onward (you ask David what a colleague asked you), the colleague's question IDs from the question-id: header of their received messages. Each asker then sees where their question is (with-<recipient>, answered-pending-relay); you still answer them yourself."},
    }, ["to", "body", "key"]),
    tool("question_relays", "Link received questions (their question-id: header IDs) to one of your own open or answered questions that carries them onward. Each asker is told the hop automatically; an answered question means you owe them the relay (relay_owed), which clears when you message the asker with in_reply_to set to their question ID. Give add, or settle with a reason for links you will not pass on that way (for example the asker already closed their question): relay_owed then skips them, the link stays on your question marked settled, and nothing is sent.", {
        "question_id": text_property("Your question that carries them."),
        "add": {"type": "array", "items": {"type": "string"}, "description": "Question IDs from received messages' question-id: headers."},
        "settle": {"type": "array", "items": {"type": "string"}, "description": "Question IDs already linked to this question that you no longer owe a relay for."},
        "reason": text_property("Required with settle (at most 300 characters): why you will not pass these answers on."),
    }, ["question_id"]),
    tool("message_send", "Queue a message from your own identity in the outbox for a configured delivery adapter. Queuing is not proof of delivery. Check earlier messages before repeating one.", {
        "to": text_property(), "body": text_property(), "work_id": text_property(), "key": KEY,
        "recipient_work_id": text_property("Optional: the recipient's own work ID this concerns, if they gave you one. work_id is always your own work; recipient_work_id is theirs and only a hint to them unless the delivery is authenticated."),
        "thread": text_property("Preserve the incoming conversation ID when replying in that conversation."),
        "in_reply_to": text_property("Message/event being replied to; this metadata does not answer an open question."),
        "project": text_property("Optional: one project this message is for, when you hold a write grant on it. The recipient captures it into that project only if the channel is unbound; your own body is captured too. Omitted: when work_id is your own work published to a project you can write, that project is used (the result's project_default says so, or why not). Pass \"\" for a message about several projects or none."),
        "level": {"type": "string", "enum": ["urgent", "normal", "background"],
                  "description": "Optional, default normal. background: the recipient reads it at their next session (within 4 h) without being woken; for receipts and status they need not act on now. urgent: failures, blockers and answers; read first. An answer to a question is never background."},
        "image": text_property("Optional: one PNG or JPEG file in your workspace (absolute path or relative to it) sent with this message, to this home's default human only; the body is its caption. At most 10 MB; width + height at most 10000. The checked bytes are copied when queued, so later edits to the file don't change what is sent. A channel that can't send images marks it failed; check outbox_list."),
    }, ["to", "body", "key"]),
    tool("question_resolve", "Record that a message you already received answers one of your open questions, when it arrived without correlation (an ordinary reply). The message must come from the question's recipient and arrive after the question; linked work wakes. Do not use it for messages from anyone else.", {
        "question_id": text_property("Your open question."),
        "event_id": text_property("The received message event that answers it."),
    }, ["question_id", "event_id"]),
    tool("question_close", "Close one of your own open questions without the recipient's answer. With event_id: someone other than the recipient answered for them (a received message after the ask); status answered_by_proxy, the answer's auth is kept as received and stays secondhand, linked work wakes. Without event_id: status withdrawn (obsolete question); work never wakes, unlinked_from lists every work it was removed from, and work_unlinked those left with no linked question, which then need a real blocker or wake_at. reason is required. The recipient's own reply belongs in question_resolve. Closing cancels the question's still-undelivered outbox message (#182); the result's outbox.outcome says what happened to it: cancelled, already_failed or none means it never goes out; delivered, in_flight or uncertain means the recipient may still see it, so send them a short note yourself if that matters.", {
        "question_id": text_property("Your open question."),
        "reason": text_property("Why it is closed: who answered for the recipient, or why the question is obsolete."),
        "event_id": text_property("Optional: the received message that answers it on the recipient's behalf."),
    }, ["question_id", "reason"]),
    tool("runtime_restart", "Ask for your own worker to restart, optionally with changed runtime settings. The worker restarts only after this session ends, at an idle point; it never kills a running session. You may change model and claude (within the allowed lists), budget (up to your baseline), timeout, poll and retry, and lower daily_limit. The first session after the restart is probation: if it fails, the previous settings return. See runtime in employee_context for current settings and request outcomes.", {
        "reason": text_property("Why the restart or change is needed."),
        "key": KEY,
        "settings": {"type": "object", "additionalProperties": True, "description": "Optional changes: model, claude, budget, timeout, poll, retry, daily_limit. Omit to restart with the current settings."},
    }, ["reason", "key"]),
    tool("outbox_list", "Inspect queued messages and questions as budgeted entries or JSON chunks. Follow next_cursor until null; older_before selects an older window. Queued does not mean delivered; each item's delivery shows pending, uncertain, failed or delivered as recorded by the channel that carries it.", {
        "status": {"type": "string", "enum": ["pending", "uncertain", "failed", "delivered"],
                   "description": "Only items whose delivery state is this."},
        "id": text_property("Select one own message ID, including older messages."),
        "before": text_property("Read messages older than this outbox ID, exclusively."),
        "cursor": text_property("Continue concatenating JSON chunks; new messages do not shift the page."),
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 32000},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Newest N items (default 50)."},
    }),
    tool("docket", "Read-only: your own open questions to one person (default: this home's default human), oldest first, with asked-age, delivery ack and age, and the works each blocks. text is a paste-ready block. Only your home's data.", {
        "person": text_property("Person ID, name or alias; default the home's default human."),
    }),
    tool("routine_rearm", "Prove a routine's review and re-arm it (RTN, docs/routines.md). Call it only after actually doing the review its guidance in routines_due asks for: goals, blockers and next steps checked, or \"no change\" and why. One call stores the review and sets the routine waiting at its next anchor-based wake (routines_due shows rearm_wake_at). Accepted only while routines_due lists the routine (fired, quarantined, or due within 15 min). work_put cannot change a routine's status or wake_at. A routine still ready when your session ends is quarantined and counted as a discipline failure.", {
        "work_id": text_property("The routine work ID from routines_due."),
        "cycle": text_property("routines_due[].cycle for this routine, unchanged. A re-arm is compare-and-set on it: a repeat or stale call (the cycle was already closed) is refused, never applied twice."),
        "review": text_property("What you reviewed and concluded (at most 2048 characters)."),
        "covered_through": text_property("Dream only: the timestamp your review actually covered up to. At most this session's evidence_cutoff (its start) and never past an omission's from; omit it to leave the checkpoint unchanged."),
        "omissions": {"type": "array", "description": "Dream only: what you did not read (a truncated, capped or since= retrieval that did not reach the cutoff). Each {reason, from?}; from = the timestamp of the earliest unread material.",
                      "items": {"type": "object", "properties": {"reason": {"type": "string"}, "from": {"type": "string"}},
                                "required": ["reason"]}},
        "current": {"type": "object", "description": "Dream only (#164 P2): today's material, recorded apart from covered_through and never moving it. through = how far you read since routines_due current_from (at most evidence_cutoff); omissions = what of it you did not read, each {reason, from?}.",
                    "properties": {"through": {"type": "string"}, "omissions": {"type": "array", "items": {"type": "object", "properties": {"reason": {"type": "string"}, "from": {"type": "string"}}, "required": ["reason"]}}},
                    "required": ["through"]},
    }, ["work_id", "review", "cycle"]),
    tool("reminder_set", "Arrange a future wake-up for something you owe. Time must have an explicit timezone. Reminders survive restarts.", {
        "at": text_property(), "reason": text_property(), "work_id": text_property(), "key": KEY,
    }, ["at", "reason", "key"]),
    tool("reminder_list", "Your pending reminders, soonest first, due but unfired ones included, as budgeted entries or JSON chunks. Follow next_cursor until null.", {
        "cursor": text_property("next_cursor of the previous page. Refused when the pending reminders changed: start again."),
        "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 32000},
    }),
    tool("reminder_cancel", "Cancel one of your pending reminders; its record stays and linked work is not changed. A fired one is refused. work_without_wake, when present, names linked work that waits with no wake_at, open question or other pending reminder: a fact, not an error (a message can still wake it).", {
        "reminder_id": text_property("From reminder_list; a unique prefix of 8+ hex characters works."),
        "reason": text_property("Why it is no longer needed."),
    }, ["reminder_id", "reason"]),
]

from . import projecttools  # noqa: E402  (M21 project memory tools)

TOOLS.extend(projecttools.TOOLS)
from . import rostertools  # noqa: E402  (M26 roster tools)

TOOLS.extend(rostertools.TOOLS)
from . import glance  # noqa: E402  (RW-1 Glance)

TOOLS.extend(glance.TOOLS)
from . import click  # noqa: E402  (stage 2: one approved, named click)

TOOLS.extend(click.TOOLS)
from . import deskhand  # noqa: E402  (slice B: one approved plan in one allow-listed Mac app)

TOOLS.extend(deskhand.TOOLS)
from . import formhand  # noqa: E402  (browser forms f2: fill a signed-in page's fields by label; deskhand.json opt-in)

TOOLS.extend(formhand.TOOLS)
from . import formprepare  # noqa: E402  (fill a public page's form in our own Chrome window; form-prepare.json opt-in)

TOOLS.extend(formprepare.TOOLS)
from . import spyglass  # noqa: E402  (P100 see: page_read, opt-in page.json)

TOOLS.extend(spyglass.TOOLS)
from . import meetingread  # noqa: E402  (#172: bounded journal reader; ordinary runs, not in MEETING_TOOLS)

TOOLS.extend(meetingread.TOOLS)
from . import homeread  # noqa: E402  (D2c-2: another home's memories/self/works under the owner's preset)

TOOLS.extend(homeread.TOOLS)
from . import hire  # noqa: E402  (D2c-3: hire and retire employees under the owner's preset)

TOOLS.extend(hire.TOOLS)
from . import requestclaims  # noqa: E402  (claim C1: who's on a shared human request)

TOOLS.extend(requestclaims.TOOLS)
from . import needs  # noqa: E402  (needs from a human)

TOOLS.extend(needs.TOOLS)
from . import inboxtake  # noqa: E402  (colleague messages that arrive during a session)

TOOLS.extend(inboxtake.TOOLS)
from . import floortools  # noqa: E402  (MTG F2: meeting runs only)

from . import browser_tools  # noqa: E402

BROWSER_TOOLS = {"browser_session_request", "browser_session"}
TOOLS.extend(browser_tools.schemas(tool, text_property))

METHODS = {entry["name"]: entry for entry in TOOLS + floortools.TOOLS}
MUTATIONS = {"entity_put", "memory_put", "work_put", "floor_accept", "question_ask", "question_resolve", "question_close", "question_relays", "message_send", "reminder_set", "reminder_cancel", "routine_rearm",
             "runtime_restart"} | projecttools.MUTATIONS | rostertools.MUTATIONS | glance.MUTATIONS \
    | click.MUTATIONS | deskhand.MUTATIONS | formhand.MUTATIONS | formprepare.MUTATIONS | floortools.MUTATIONS | requestclaims.MUTATIONS | needs.MUTATIONS | inboxtake.MUTATIONS | {"page_read"} | BROWSER_TOOLS


def validate_arguments(specification, arguments):
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be an object.")
    schema = specification["inputSchema"]
    for name in schema["required"]:
        if name not in arguments:
            raise ValueError("Missing required argument: %s" % name)
    for name, value in arguments.items():
        if name not in schema["properties"]:
            raise ValueError("Unexpected argument: %s" % name)
        validate_value(name, schema["properties"][name], value)


def validate_value(name, field, value):
    if "anyOf" in field:
        for choice in field["anyOf"]:
            try:
                return validate_value(name, choice, value)
            except ValueError:
                continue
        raise ValueError("Invalid value for %s." % name)
    expected = field["type"]
    correct_type = (
        (expected == "string" and isinstance(value, str))
        or (expected == "integer" and isinstance(value, int) and not isinstance(value, bool))
        or (expected == "boolean" and isinstance(value, bool))
        or (expected == "array" and isinstance(value, list))
        or (expected == "object" and isinstance(value, dict))
    )
    if not correct_type:
        raise ValueError("Argument %s must be %s." % (name, expected))
    if "enum" in field and value not in field["enum"]:
        raise ValueError("Invalid value for %s." % name)
    if "minimum" in field and value < field["minimum"]:
        raise ValueError("Argument %s is too small." % name)
    if "maximum" in field and value > field["maximum"]:
        raise ValueError("Argument %s is too large." % name)
    if expected == "array":
        for index, item in enumerate(value):
            validate_value("%s[%d]" % (name, index), field["items"], item)
    if expected == "object":
        properties = field.get("properties", {})
        for required in field.get("required", []):
            if required not in value:
                raise ValueError("Argument %s is missing %s." % (name, required))
        for key, item in value.items():
            if key not in properties and field.get("additionalProperties") is True:
                continue  # Free-form object, validated by the store method.
            if key not in properties:
                raise ValueError("Unexpected field %s in %s." % (key, name))
            validate_value("%s.%s" % (name, key), properties[key], item)


def offered(home):
    """The tools this home is offered: screen_glance only when the home opts in (RW-1 C1, glance.json), the click
    tools only when it opts in to clicks (click.json)."""
    hidden = (set() if glance.enabled(home) else glance.NAMES) | (set() if click.enabled(home) else click.NAMES) \
        | (set() if spyglass.enabled(home) else spyglass.NAMES) \
        | (set() if deskhand.enabled(home) else deskhand.NAMES | formhand.NAMES) \
        | (set() if formprepare.enabled(home) else formprepare.NAMES)
    if not browser_host.browser_available():
        hidden = hidden | BROWSER_TOOLS
    return [entry for entry in TOOLS if entry["name"] not in hidden]


# VIS C1: tools whose success rewrites <home>/shared/status.json.
STATUS_TOOLS = frozenset({"work_put", "floor_accept", "routine_rearm", "question_ask", "question_close", "question_resolve", "question_relays",
                          "need_open", "need_ask_again", "need_close",
                          "screen_glance",  # RW-1: Lookout's Recent glances
                          "screen_click_request", "screen_click"})  # stage 2: Lookout's Recent clicks


GROUP_HISTORY = tool("desk_group_history", "Older rows in this group turn only. Pass older as before.",
                     {"before": {"type": "integer"}}, ["before"])

SAY = tool("say", "Speak one lookup answer in this meeting. Never retry. Played is not listener confirmation.",
           {"text": text_property("Short printable answer for the room.")}, ["text"])


BOX = tool("boxed_shell", "Run /bin/sh in workspace with current grants; no network. "
           "Available: cat chmod cp date echo expr ln ls mkdir mv pwd rm rmdir sleep test "
           "and shell builtins. 5 seconds, 64 KiB combined. Check returncode.",
           {"command": text_property("Shell command; never include credentials.")}, ["command"])


class Server:
    def __init__(self, store, run_id=None, supervised=False, boxed=False):
        self.boxed = boxed and bool(run_id)
        self.supervised = supervised
        self.browser = None
        self.store = store
        self.run_id = run_id
        self.tool_use_id = None  # E4a: set by respond() for the duration of one tools/call
        self.group = False
        self.meeting = None
        self.text_mode = "full"
        self.say_grant = None
        store.group_run = None
        self.run_read = not run_id
        self.run_known = False
        try:
            self._settle()
        except Exception:  # noqa: BLE001 - tools() and call() try again; no tool runs before it is settled
            pass

    def _settle(self):
        """Read the run once and set what this session may see and do. MTG F2 (C5): a meeting run sees only
        floortools.MEETING_TOOLS. Decided from the run row the attach created, never from anything the model sends."""
        if self.run_read:
            return
        try:
            run = self.store.run_get(self.run_id)
        except ValueError:  # unknown run: ordinary tools; ownership is checked on each write
            run = None
        self.run_known = run is not None
        self.store.group_run = run if groupview.is_group(run) else None
        if run and run.get("status") == "running":
            self.group = any(e.get("group_turn") for e in run.get("events", []))
        if run and run.get("kind") == "meeting":
            self.meeting = run.get("meeting")
            self.text_mode = run.get("text_mode") or "full"  # C8: the meeting's heard-text mode
        self.say_grant = os.environ.get("SYNTHETICS_SAY_GRANT") if self.meeting else None
        self.run_read = True

    def tools(self):
        try:
            self._settle()
        except Exception:  # noqa: BLE001 - listed as a meeting below; call() refuses every tool until it is read
            pass
        if self.meeting or not self.run_read:  # unread: it may be a meeting, so never offer more than one gets
            tools = floortools.filter_tools(TOOLS + floortools.TOOLS)
            return tools + [SAY] if self.say_grant else tools
        return (offered(self.store.home) + ([BOX] if self.boxed else [])
                + ([GROUP_HISTORY] if self.group else []))

    def call(self, name, arguments):
        try:
            self._settle()  # before any tool, so a failed first read never widens a session or fails a finished call
        except Exception:
            self.receipt(name, {}, success=False, error="The run could not be read; the tool did not run.")
            raise
        if name == "desk_group_history" and self.group and not self.meeting:
            try:
                validate_arguments(GROUP_HISTORY, arguments)
                from .group_paging import read
                value = read(self.store.home, self.run_id, arguments["before"])
            except Exception:
                self.receipt(name, {}, success=False, error="Group history unavailable.")
                raise ValueError("Group history unavailable.") from None
            self.receipt(name, {}, success=True)
            return value
        if name == "boxed_shell":
            try:
                if not self.boxed or self.meeting:
                    raise ValueError("Unknown tool: boxed_shell")
                run = self.store.run_get(self.run_id)
                if run["status"] != "running" or run.get("kind") == "meeting":
                    raise ValueError("boxed_shell requires an active ordinary run")
                validate_arguments(BOX, arguments)
                from .boxed_shell import run as execute
                result = execute(self.store, arguments["command"])
                value = dict(returncode=result.returncode, stdout=result.stdout.decode(errors="replace"),
                             stderr=result.stderr.decode(errors="replace"))
            except Exception:
                self.receipt(name, {}, success=False, error="Boxed shell call failed.")
                raise
            self.receipt(name, {}, success=True, value=value)
            return value
        if name == "say":
            try:
                if not self.say_grant:
                    raise ValueError("Unknown tool: say")
                validate_arguments(SAY, arguments)
                from .saybridge import lookup
                value = lookup(self.say_grant, self.store, self.run_id, self.meeting, arguments["text"])
            except Exception:
                self.receipt(name, {}, success=False, error="Speech call failed.")
                raise
            self.receipt(name, {}, success=True, value=value)
            return value
        # #64 S1e: a board_read result counts the notice in its byte bound, so it gets the one read here and no later one.
        early = self._yield_notice() if name == "board_read" else self._NO_VALUE
        try:
            if (name not in METHODS or (name in BROWSER_TOOLS and not browser_host.browser_available())
                    or (name in glance.NAMES and not glance.enabled(self.store.home))
                    or (name in click.NAMES and not click.enabled(self.store.home))
                    or (name in spyglass.NAMES and not spyglass.enabled(self.store.home))
                    or (name in formprepare.NAMES and not formprepare.enabled(self.store.home))
                    or (name in (deskhand.NAMES | formhand.NAMES) and not deskhand.enabled(self.store.home))):
                raise ValueError("Unknown tool: %s" % name)
            if (self.meeting and name not in floortools.MEETING_TOOLS) or (
                    not self.meeting and name in floortools.NAMES):
                raise ValueError("Unknown tool: %s" % name)  # MTG F2 C5: the meeting allow-list, in code
            validate_arguments(METHODS[name], arguments)
            self.store.resolved = {}
            # Store(home, run_id=...) validates run ownership within the same write
            # transaction. A separate read here would race recovery of an orphan run.
            if name in BROWSER_TOOLS:
                if not self.run_id or self.store.run_get(self.run_id)["status"] != "running":
                    raise ValueError("Browser requires an active run.")
                if self.browser is None:
                    if self.supervised:
                        from .browser_ipc import Client
                        self.browser = Client(self.store.home, self.run_id)
                    else:
                        from .browser_host import BrowserHost
                        self.browser = BrowserHost(self.store.home, self.run_id)
                value = self.browser.call(name, arguments)
            elif name in projecttools.NAMES:
                value = projecttools.call(self.store, name, arguments,
                                          notice=early if name == "board_read" else None)
            elif name in rostertools.NAMES:
                value = rostertools.call(self.store, name, arguments)
            elif name in needs.NAMES:
                value = needs.call(self.store, name, arguments)
            elif name in inboxtake.NAMES:
                value = inboxtake.call(self.store, name, arguments)
            elif name in requestclaims.NAMES:
                value = requestclaims.call(self.store, name, arguments)
            elif name in glance.NAMES:
                value = glance.call(self.store, name, arguments)
            elif name in click.NAMES:
                value = click.call(self.store, name, arguments)
            elif name in deskhand.NAMES:
                value = deskhand.call(self.store, name, arguments)
            elif name in formhand.NAMES:
                value = formhand.call(self.store, name, arguments)
            elif name in formprepare.NAMES:
                value = formprepare.call(self.store, name, arguments)
            elif name in spyglass.NAMES:
                value = spyglass.call(self.store, name, arguments)
            elif name in meetingread.NAMES:
                value = meetingread.call(self.store, self.run_id, name, arguments)
            elif name in homeread.NAMES:
                value = homeread.call(self.store, self.run_id, name, arguments)
            elif name in hire.NAMES:
                value = hire.call(self.store, self.run_id, name, arguments)
            elif name in floortools.NAMES:
                value = floortools.call(self.store.home, self.meeting, name, arguments, text_mode=self.text_mode,
                                        store=self.store)
            elif name in boundedreads.NAMES:
                value = boundedreads.page(self.store, name, arguments, self._yield_notice())
            elif name in worklist.NAMES:
                value = worklist.page(self.store, arguments, self._yield_notice())  # #64: the notice counts in the bound
            elif name in workecho.GET_NAMES:
                value = workecho.get(self.store, arguments, self._yield_notice())  # #64: bounded, the notice counts
            else:
                method = getattr(self.store, name)
                arguments = self._compact_defaults(name, arguments)
                self.store.employee_tools = True  # needs.py: the rules for a session's waits and questions
                try:
                    value = method(**arguments)
                finally:
                    self.store.employee_tools = False
                if name == "work_put":
                    if "waiting_for" not in arguments:
                        value, = groupview.works(self.store, [value])
                    value = workecho.echo(value, arguments)  # #64: the MCP result, not the whole stored work
            value = groupview.result(self.store, name, value)
        except Exception as exc:
            text = groupview.refusal(self.store, name, arguments, str(exc))
            self.receipt(name, arguments, success=False, error=text)
            if text != str(exc):
                raise ValueError(text) from None
            raise
        if name in STATUS_TOOLS:
            sharedstatus.write(self.store)  # VIS C1: Lookout sees in-session work/question changes; never fails the call
        if self.store.resolved and isinstance(value, dict):
            # Backlog 24 (K6): show the full IDs short prefixes were expanded to.
            value = dict(value, resolved=dict(self.store.resolved))
        if (isinstance(value, dict) and name not in boundedreads.NAMES and name not in worklist.NAMES
                and name not in workecho.GET_NAMES):
            notice = self._yield_notice() if early is self._NO_VALUE else early
            if notice is not None:
                value = dict(value, **{"yield": notice})  # MTG F1 (C2): before the receipt, so it records it
        self.receipt(name, arguments, success=True, value=value)  # i17 E1: after the value is final
        return value

    YIELD_TEXT = ("a meeting is starting: start no new outbound action (message, question, push); save your next "
                  "step with work_put and end now (stopped at %s)")  # MTG F2: Rowan G6

    def _yield_notice(self):
        """MTG F1: the yield notice when a pending meeting names this session's run. None otherwise (C1: then the
        result is unchanged). A failure to read it never fails the tool call."""
        try:
            pending = self.store.meeting_pending()
        except Exception:  # noqa: BLE001
            return None
        if not pending or self.store.run_id is None or pending.get("yield_run") != self.store.run_id:
            return None
        return self.YIELD_TEXT % pending.get("deadline")

    @staticmethod
    def _compact_defaults(name, arguments):
        """F2: search results fit tool output. Event bodies are previews in query/thread mode (since= pages keep
        full bodies), every search result has a byte budget, and a bare body_offset reads one chunk."""
        if name in ("event_search", "memory_search"):
            arguments = dict({"max_bytes": SEARCH_MAX_BYTES}, **arguments)
        if name == "event_search" and arguments.get("since") is None and arguments.get("cursor") is None:
            arguments = dict({"body_chars": SEARCH_BODY_CHARS}, **arguments)
        if name == "event_get" and "body_offset" in arguments and "body_chars" not in arguments:
            arguments = dict(arguments, body_chars=EVENT_CHUNK_CHARS)
        return arguments

    PRIVATE_TOOLS = ("view_put", "self_note")

    @staticmethod
    def _redact(value):
        """M26 A7: private view/self text never reaches runs/*.mcp.jsonl; keep shape, IDs and sources only."""
        if isinstance(value, dict):
            return {k: (Server._redact(v) if k not in ("text", "note", "reason") or not isinstance(v, str)
                        else "<redacted %d bytes>" % len(v.encode("utf-8"))) for k, v in value.items()}
        if isinstance(value, list):
            return [Server._redact(v) for v in value]
        return value

    _NO_VALUE = object()

    @staticmethod
    def _result_facts(name, value):
        """i17 E1: facts about the text tools/call sends for this value (respond() serialises it the same way).
        Never raises: a failure is recorded as result_error and the call's result is untouched (C4)."""
        try:
            return ledgerline.result_facts(name, value, json.dumps(value, ensure_ascii=False)), None
        except Exception as exc:  # noqa: BLE001 - evidence must never change the tool result
            return None, type(exc).__name__

    def receipt(self, name, arguments, success, error=None, value=_NO_VALUE):
        """Diagnostic evidence of attempted tools, separate from committed effects.

        A successful read receipt proves that a source was requested. It does not
        prove the employee understood it. Durable state remains in SQLite; a log
        failure is visible on stderr without undoing an already-committed effect.
        """
        if not isinstance(self.run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", self.run_id):
            return
        try:
            self.store.run_get(self.run_id)
        except ValueError:
            return
        except Exception as exc:  # noqa: BLE001 - the call is over: a failed read must not turn it into a failure
            if not self.run_known:
                print("synthetics MCP receipt failed: %s" % type(exc).__name__, file=sys.stderr)
                return
        if name in BROWSER_TOOLS:
            arguments = {"private": True}
            if error is not None:
                error = "Browser call failed."
        record = {
            "at": datetime.now(timezone.utc).isoformat(), "run_id": self.run_id,
            "tool": name, "arguments": self._redact(arguments) if name in self.PRIVATE_TOOLS else arguments,
            "success": bool(success),
        }
        if getattr(self, "tool_use_id", None):
            record["tool_use_id"] = self.tool_use_id
        if error is not None:
            record["error"] = error[:1000]
        if value is not self._NO_VALUE:
            facts, problem = self._result_facts(name, value)
            if facts is not None:
                record["result"] = facts
            else:
                record["result_error"] = problem
            if success:
                try:  # #164 P2 D2: returned IDs only (task use), never values; never alters the call
                    from . import contextbudget
                    returned = contextbudget.returned_ids(name, value)
                except Exception:  # noqa: BLE001
                    returned = None
                if returned:
                    record["returned_ids"] = returned
        try:
            folder = self.store.home / "runs"
            folder.mkdir(exist_ok=True, mode=0o700)
            path = folder / (self.run_id + ".mcp.jsonl")
            descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                os.fchmod(output.fileno(), 0o600)
                fcntl.flock(output.fileno(), fcntl.LOCK_EX)  # i17 E1: read the tail and append as one step
                previous = ledgerline.last_line(path)
                record["prev_sha256"] = ledgerline.sha256_text(previous) if previous is not None else None
                output.write(json.dumps(record, ensure_ascii=False) + "\n")
                output.flush()
                os.fsync(output.fileno())
        except Exception as exc:  # noqa: BLE001 - i17 C4: a receipt failure never fails or alters the call
            print("synthetics MCP receipt failed: %s" % type(exc).__name__, file=sys.stderr)

    def respond(self, message):
        identifier = message.get("id")
        method = message.get("method")
        # Notifications, including cancellation and initialized, have no response.
        if "id" not in message:
            return None
        if message.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32600, "message": "Invalid JSON-RPC request."}}
        if method == "initialize":
            requested = (message.get("params") or {}).get("protocolVersion")
            protocol = requested if requested in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25") else "2024-11-05"
            result = {"protocolVersion": protocol, "capabilities": {"tools": {}},
                      "serverInfo": {"name": "synthetics", "version": __version__}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.tools()}
        elif method == "tools/call":
            params = message.get("params") or {}
            # E4a: the client's tool_use_id joins this call's receipt to what the executor stream shows it
            # displayed. Read only; the response bytes are the same with or without _meta.
            meta = params.get("_meta") if isinstance(params, dict) else None
            use_id = meta.get("claudecode/toolUseId") if isinstance(meta, dict) else None
            self.tool_use_id = use_id if isinstance(use_id, str) and ledgerline.TOOL_USE_ID.fullmatch(use_id) else None
            try:
                value = self.call(params.get("name"), params.get("arguments", {}))
                result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
            except (ValueError, TypeError, KeyError) as exc:
                result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
            finally:
                self.tool_use_id = None
        else:
            return {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32601, "message": "Method not found."}}
        return {"jsonrpc": "2.0", "id": identifier, "result": result}


def serve(home, run_id=None, input_stream=None, output_stream=None, supervised=False, boxed=False):
    incoming = input_stream or sys.stdin
    outgoing = output_stream or sys.stdout
    store = Store(home, run_id=run_id)
    server = Server(store, run_id=run_id, supervised=supervised, boxed=boxed)
    try:
        for line in incoming:
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("Request must be an object.")
                response = server.respond(message)
            except (ValueError, TypeError):
                response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error."}}
            except Exception as exc:
                # Keep the service available after a tool/storage failure, while
                # not dumping tracebacks or internal content into protocol output.
                print("synthetics MCP: %s" % type(exc).__name__, file=sys.stderr)
                response = {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32603, "message": "Internal server error."}}
            if response is not None:
                outgoing.write(json.dumps(response, ensure_ascii=False) + "\n")
                outgoing.flush()
    finally:
        try:
            if server.browser:
                server.browser.close()
        finally:
            store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--browser-worker", action="store_true")
    parser.add_argument("--boxed-shell", action="store_true")
    args = parser.parse_args()
    serve(args.home, args.run_id, supervised=args.browser_worker, boxed=args.boxed_shell)


if __name__ == "__main__":
    main()
