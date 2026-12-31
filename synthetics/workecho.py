"""#64: compact MCP work_put results and a bounded MCP work_get.

Store.work_put and Store.work_get are unchanged (engine, CLI, floor_accept and Lookout keep the full record). Only
the MCP layer shortens what a session sees: work_put echoes what the call set plus the items it appended, not the
work's whole evidence history; work_get returns a work that fits whole and pages the evidence of a larger one.
"""
from . import groupview
from .boundedreads import dump, token, untoken


GET_NAMES = ("work_get",)
ECHO_MAX = 4096  # bytes of a work_put echo (before resolved and yield, which Server.call adds as before)
ADDED_MAX = 3000  # bytes of evidence_added
CUT = 300  # characters of title, waiting_for and a cancellation reason kept in the echo
KEEP = ("status", "priority", "wake_at", "waiting_question_ids", "updated_at")
OPTIONAL = ("evidence_floor", "reopened_at", "publish", "warning")
NOT_SET = ("id", "key")
GET_CURSOR = {"v", "id", "end"}


def size(value):
    return len(dump(value).encode("utf-8"))


def _cut(out, field, value):
    value = value if isinstance(value, str) else ""
    out[field] = value[:CUT]
    if len(value) > CUT:
        out[field + "_len"] = len(value)
        out[field + "_truncated"] = True


def echo(record, arguments):
    """The work_put result: the work's short state, the argument fields this call set, and the evidence items it
    appended (newest kept within ADDED_MAX). The full record is work_get's."""
    out = {"id": record["id"]}
    _cut(out, "title", record.get("title"))
    for field in KEEP:
        out[field] = record.get(field)
    _cut(out, "waiting_for", record.get("waiting_for"))
    out["set"] = sorted(name for name in arguments if name not in NOT_SET)
    history = record.get("evidence") or []
    out["evidence_count"] = len(history)
    for field in OPTIONAL:
        if record.get(field) is not None:
            out[field] = record[field]
    cancellation = record.get("cancellation")
    if isinstance(cancellation, dict):
        short = {k: v for k, v in cancellation.items() if k != "reason"}
        _cut(short, "reason", cancellation.get("reason"))
        out["cancellation"] = short
    given = arguments.get("evidence")
    appended = history[len(history) - len(given):] if isinstance(given, list) and given else []
    out["evidence_added_count"] = len(appended)
    out["full_record"] = "work_get"
    shown = []
    for item in reversed(appended):  # newest first, so a cut keeps the newest
        trial = [item] + shown
        if size(trial) > ADDED_MAX or size(dict(out, evidence_added=trial, evidence_added_truncated=True)) > ECHO_MAX:
            break
        shown = trial
    out["evidence_added"] = shown
    if len(shown) < len(appended):
        out["evidence_added_truncated"] = True
    return out


def _budget(args):
    budget = args.get("max_bytes", 32000)
    if type(budget) is not int or not 1024 <= budget <= 32000:
        raise ValueError("max_bytes must be an integer between 1024 and 32000.")
    return budget


def _short_item(item):
    note = item.get("note")
    if isinstance(note, str) and len(note) > CUT:
        return dict(item, note=note[:CUT], note_len=len(note), note_truncated=True)
    return item


def get(store, args, notice=None):
    """MCP work_get: the whole work when it fits max_bytes (identical to Store.work_get); otherwise the work with
    the newest evidence that fits, evidence_total, evidence_partial and evidence_next_cursor for older items."""
    budget = _budget(args)
    record, = groupview.works(store, [store.work_get(args["id"])])
    whole = dict(record, **{"yield": notice}) if notice is not None else record
    cursor = args.get("evidence_cursor")
    history = list(record.get("evidence") or [])
    total = len(history)
    if cursor:
        state = untoken(cursor)
        if (set(state) != GET_CURSOR or state["v"] != 1 or state["id"] != record["id"]
                or type(state["end"]) is not int or not 1 <= state["end"] <= total):
            raise ValueError("Invalid evidence cursor.")
        end = state["end"]
    else:
        if size(whole) <= budget:
            return whole
        end = total
    base = {k: v for k, v in whole.items() if k != "evidence"}
    base.update(evidence_total=total, evidence_partial=True, evidence_from=end, evidence=[],
                evidence_next_cursor=None)
    if size(base) > budget // 2:
        for field in ("description", "note"):
            value = base.get(field)
            if isinstance(value, str) and len(value) > CUT:
                base[field] = value[:CUT]
                base[field + "_len"] = len(value)
                base[field + "_truncated"] = True
    result = base
    start = end
    while start > 0:
        item = history[start - 1]
        for candidate in (item, _short_item(item)):
            trial = dict(result, evidence=[candidate] + result["evidence"], evidence_from=start - 1,
                         evidence_next_cursor=token({"v": 1, "id": record["id"], "end": start - 1})
                         if start - 1 > 0 else None)
            if size(trial) <= budget:
                break
        else:
            break
        result = trial
        start -= 1
    if start == end and end > 0:
        raise ValueError("max_bytes %d cannot fit evidence item %d of %s; use a larger max_bytes."
                         % (budget, end - 1, record["id"]))
    result["evidence_partial"] = result["evidence_from"] > 0 or end < total
    if size(result) > budget:
        raise ValueError("max_bytes %d cannot fit this work's fields; use a larger max_bytes." % budget)
    return result
