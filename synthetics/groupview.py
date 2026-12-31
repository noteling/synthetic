"""What a Desk group turn is told about requests the employee opened elsewhere: that they exist, never their text.

Only the snapshot and the MCP results are trimmed. Stored records, the CLI, status.json and every other session keep
everything. This keeps one conversation's requests out of another; it is not isolation: memory, notes, conversation
history and the shell stay available in a group turn (docs/answer-desk.md).
"""
TEXT = "(not shown in a group turn)"
NOTE = ("Your open questions, needs and approvals, and what your works wait for, are left out of a group turn. "
        "They are still open; nothing here means they were settled.")
NEED = ("id", "status", "state", "kind", "to", "work_ids", "question_ids", "opened_at", "updated_at", "closed_at",
        "question_id", "message_id", "work_ready", "already")
QUESTION = ("id", "status", "to", "to_id", "need_id", "approval_id", "message_id", "work_id", "work_ids", "created_at",
            "answered_at", "answer_event_id", "already", "work_unlinked", "unlinked_from")
QUESTION_TOOLS = ("question_ask", "question_relays", "question_resolve", "question_close")


def is_group(run):
    return any(e.get("group_turn") for e in (run or {}).get("events") or [])


def turn(store):
    """The group turn this store's session is, or None for any other session. mcp.Server settles it before the first
    tool runs, so nothing is read here after a tool has done its work."""
    return store.group_run


def _kept(record, fields):
    return dict({k: record[k] for k in fields if k in record}, withheld=TEXT)


def need(record, run):
    return record if record.get("opened_by_run") == run["id"] else _kept(record, NEED)


def _find(store, table, record_id):
    """The tool has already done its work here: a failed read hides the text, it doesn't fail the call."""
    try:
        return store._find(table, record_id) or {}
    except Exception:  # noqa: BLE001
        return {}


def _need_here(store, need_id, run):
    return _find(store, "needs", need_id).get("opened_by_run") == run["id"]


def _asked_here(store, question, run):
    """A need's question belongs to the need, so asking an old one again keeps it private."""
    if question.get("need_id"):
        return _need_here(store, question["need_id"], run)
    return question.get("created_at", "") >= run["started_at"]


def question(store, record, run):
    return record if _asked_here(store, record, run) else _kept(record, QUESTION)


def work(record):
    record = dict(record)
    if record.get("waiting_for"):
        record["waiting_for"] = TEXT
    for field in ("woken_by_answer", "woken_by_ref"):
        if (record.get(field) or {}).get("prior_waiting_for"):
            record[field] = dict(record[field], prior_waiting_for=TEXT)
    return record


def works(store, records):
    return [work(r) for r in records] if turn(store) else records


def outbox(store, messages):
    """A question's message carries its whole text."""
    run = turn(store)
    if run is None:
        return messages
    out = []
    for message in messages:
        shown = message.get("kind") != "question" or _asked_here(
            store, _find(store, "questions", message.get("question_id") or ""), run)
        out.append(message if shown else dict(message, body=TEXT))
    return out


def _docket(store, view, run):
    from . import docket
    items = [item if _asked_here(store, _find(store, "questions", item["question_id"]), run)
             else dict(item, summary=TEXT, approval=None, need=None) for item in view["items"]]
    check = [n if _need_here(store, n["id"], run) else dict(n, title=TEXT)
             for n in view["needs_to_check"]]
    view = dict(view, items=items, needs_to_check=check)
    return dict(view, text=docket.render(view))


def result(store, name, value):
    """An MCP result as this session may see it. Pages (work_list, work_get, outbox_list) are trimmed before they are
    cut to size, and employee_context by the snapshot itself."""
    run = turn(store)
    if run is None:
        return value
    if name == "need_list":
        return dict(value, needs=[need(n, run) for n in value["needs"]])
    if name in ("need_open", "need_ask_again", "need_close"):
        return need(value, run)
    if name in QUESTION_TOOLS:
        return question(store, value, run)
    if name == "docket":
        return _docket(store, value, run)
    return value


def refusal(store, name, arguments, text):
    """need_close quotes the need's done_when when nobody has answered it."""
    if name != "need_close" or turn(store) is None:
        return text
    from . import needs
    try:
        record = needs.get(store, arguments.get("need_id"))
    except ValueError:  # no such need: nothing of it is quoted
        return text
    except Exception:  # noqa: BLE001 - can't tell what the refusal quotes
        return "need_close was refused; the reason is " + TEXT[1:-1] + "."
    return text if need(record, turn(store)) is record else text.replace(record["done_when"], TEXT)
