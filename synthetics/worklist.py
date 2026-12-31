"""#64: the MCP work_list as a bounded page of trimmed rows. Store.work_list is unchanged; work_get is the full read."""
import hashlib
import json

from . import groupview
from .boundedreads import dump, token, untoken


NAMES = ("work_list",)
STATUSES = ("open", "ready", "waiting", "done", "cancelled", "all")
OPEN = ("ready", "waiting")
CLOSED = ("done", "cancelled")
CUT = 300  # characters of title, waiting_for, description and note kept in a row
TEXT = ("title", "waiting_for", "description", "note")
KEEP = ("status", "priority", "origin", "waiting_question_ids", "wake_at", "updated_at", "publish")
CURSOR = {"v", "status", "hash", "index"}


def row(work):
    """One trimmed row: whole short fields, texts cut to CUT characters with <field>_len and <field>_truncated."""
    out = {"id": work["id"]}
    for field in TEXT:
        value = work.get(field) or ""
        out[field] = value[:CUT]
        if len(value) > CUT:
            out[field + "_len"] = len(value)
            out[field + "_truncated"] = True
    for field in KEEP:
        if work.get(field) is not None:
            out[field] = work[field]
    routine = work.get("routine")
    if routine:
        out["routine"] = {"kind": routine.get("kind"), "quarantined": bool(routine.get("quarantine"))}
    out["evidence_count"] = len(work.get("evidence") or [])
    return out


def rows(store, status):
    """Open rows in engine order (Store.work_list's); closed rows newest change first."""
    works = groupview.works(store, store.work_list())
    opened = [w for w in works if w["status"] in OPEN and status in ("open", "all", w["status"])]
    closed = [w for w in works if w["status"] in CLOSED and status in ("all", w["status"])]
    closed.sort(key=lambda w: (w["updated_at"], w["id"]), reverse=True)
    return [row(w) for w in opened + closed], sum(1 for w in works if w["status"] in CLOSED)


def page(store, args, notice=None):
    budget = args.get("max_bytes", 32000)
    if type(budget) is not int or not 1024 <= budget <= 32000:
        raise ValueError("max_bytes must be an integer between 1024 and 32000.")
    cursor = args.get("cursor")
    if cursor:
        if set(args) - {"cursor", "max_bytes"}:
            raise ValueError("A cursor cannot be combined with status.")
        state = untoken(cursor)
        if (set(state) != CURSOR or state["v"] != 1 or state["status"] not in STATUSES
                or type(state["index"]) is not int or state["index"] < 1):
            raise ValueError("Invalid continuation cursor.")
    else:
        status = args.get("status", "open")
        if status not in STATUSES:
            raise ValueError("Unknown status: use one of %s." % ", ".join(STATUSES))
        state = {"v": 1, "status": status, "hash": None, "index": 0}
    entries, closed_count = rows(store, state["status"])
    # No clock value: identical calls give identical bytes (test_e4_stream).
    digest = hashlib.sha256(dump(entries).encode("utf-8")).hexdigest()
    if cursor and state["hash"] != digest:
        raise ValueError("Stale continuation cursor: a work changed; start again without the cursor.")
    state["hash"] = digest
    index = state["index"]
    if index > len(entries):
        raise ValueError("Invalid continuation cursor.")
    result = {"kind": "work_list", "status": state["status"], "total": len(entries), "closed_count": closed_count,
              "index": index, "entries": [], "next_cursor": None}
    if notice is not None:
        result["yield"] = notice
    for pos in range(index, len(entries)):
        trial = dict(result, entries=result["entries"] + [entries[pos]],
                     next_cursor=token(dict(state, index=pos + 1)) if pos + 1 < len(entries) else None)
        if len(dump(trial).encode("utf-8")) > budget:
            break
        result = trial
    if index < len(entries) and not result["entries"]:
        raise ValueError("max_bytes %d cannot fit the next row; use a larger max_bytes or work_get %s."
                         % (budget, entries[index]["id"]))
    if len(dump(result).encode("utf-8")) > budget:
        raise ValueError("Byte budget cannot fit continuation metadata.")
    return result
