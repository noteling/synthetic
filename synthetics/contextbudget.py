"""#164 P1: per-layer context budgets for the normal-session snapshot.

Three modes, set by the operator-only runtime key ``context_budget`` (Codex Q4/Q7):

- ``off``: the snapshot is today's, nothing is measured.
- ``measure`` (default): the snapshot the model sees is today's, byte for byte. The accounting of that snapshot and
  of the layered view it *would* get is recorded on the run record and shown on status surfaces only.
- ``enforce``: the model gets the layered view: bounded memory layers, capped work/runs/threads/event bodies, and a
  ``context_budget`` section naming every capped field's continuation tool.

Sizes are estimates: ``est_tokens = ceil(utf8 bytes / R)``, one stated R everywhere (default 3.0). Nothing here
counts real tokens; executor telemetry (first-call usage) is recorded beside it for calibration. Nothing here
deletes or changes stored records: the view only shortens what one session is shown, and every cut names the tool
that reads the rest.
"""

import json
import math

MODES = ("off", "measure", "enforce")
METHOD = "estimate (utf8 bytes / R)"
DEFAULT_R = 3.0
# Starting targets in est. tokens (#164 issue table; Codex Q1 event-f7216409). Tunable, not owner tradeoffs.
DEFAULT_CAPS = {
    "working": 3000, "long_term": 2000, "project": 4000, "index": 1000, "memory": 10000,
    "work": 5000, "events": 6000, "runs": 1500, "rest": 1500,
}
DEFAULT_TOTAL = 24000
EVENT_BODY_BYTES = 8 * 1024  # Codex Q2: per-event body cap; the input is never dropped
WORK_DESCRIPTION_CHARS = 600
WORK_NOTE_CHARS = 1200
WORK_EVIDENCE_SHOWN = 2
RUN_SUMMARY_CHARS = 300
MAX_PROJECTS = 3  # Codex Q6
PROJECT_LINE_CHARS = 240
INDEX_PREDICATE_CHARS = 90
CAP_BOUNDS = (100, 200000)
R_BOUNDS = (1.0, 8.0)

# Which snapshot keys belong to which layer (accounting). Keys not listed count as "rest".
MEMORY_KEYS = {
    "working": ("working_context", "since_dream"),
    "long_term": ("self", "people", "people_index", "people_truncated", "views", "views_index", "views_truncated",
                  "views_stale", "long_term"),
    "project": ("project_knowledge",),
    "index": ("memory_index", "memory_index_truncated", "memory_count", "memory_context_truncated", "memories"),
}
WORK_KEYS = ("work", "questions")
EVENT_KEYS = ("events", "pending_events", "threads", "run")
RUN_KEYS = ("recent_runs",)


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))


def estimate(nbytes, r):
    return int(math.ceil(nbytes / float(r)))


# ---------------------------------------------------------------------------------------------------------------
# Configuration: lenient. A bad value never fails a session; it falls back to the default and is reported.

def parse(raw):
    """``raw`` = the runtime key's value (or None). Returns {mode, R, total, caps, problems}."""
    config = {"mode": "measure", "R": DEFAULT_R, "total": DEFAULT_TOTAL, "caps": dict(DEFAULT_CAPS), "problems": []}
    if raw is None:
        return config
    problems = config["problems"]
    if not isinstance(raw, dict):
        problems.append("context_budget must be an object; defaults used")
        return config
    for name in sorted(set(raw) - {"mode", "R", "total", "caps"}):
        problems.append("context_budget.%s is not a known setting; ignored" % name)
    mode = raw.get("mode", "measure")
    if mode in MODES:
        config["mode"] = mode
    else:
        problems.append("context_budget.mode must be off, measure or enforce; measure used")
    if "R" in raw:
        r = raw["R"]
        if (isinstance(r, bool) or not isinstance(r, (int, float)) or not math.isfinite(r)
                or not R_BOUNDS[0] <= r <= R_BOUNDS[1]):
            problems.append("context_budget.R must be a number from %s to %s; %s used" % (R_BOUNDS + (DEFAULT_R,)))
        else:
            config["R"] = float(r)
    if "total" in raw:
        if _cap_ok(raw["total"]):
            config["total"] = int(raw["total"])
        else:
            problems.append("context_budget.total must be an integer from %d to %d; %d used"
                            % (CAP_BOUNDS + (DEFAULT_TOTAL,)))
    caps = raw.get("caps")
    if caps is not None:
        if not isinstance(caps, dict):
            problems.append("context_budget.caps must be an object; defaults used")
        else:
            for name, value in sorted(caps.items()):
                if name not in DEFAULT_CAPS:
                    problems.append("context_budget.caps.%s is not a layer; ignored" % name)
                elif not _cap_ok(value):
                    problems.append("context_budget.caps.%s must be an integer from %d to %d; %d used"
                                    % ((name,) + CAP_BOUNDS + (DEFAULT_CAPS[name],)))
                else:
                    config["caps"][name] = int(value)
    return config


def _cap_ok(value):
    return (isinstance(value, int) and not isinstance(value, bool) and CAP_BOUNDS[0] <= value <= CAP_BOUNDS[1])


def load(home):
    """The effective context_budget: the running worker's effective runtime settings, else runtime.json as written,
    else defaults. Never raises."""
    from . import runtime
    raw = None
    try:
        state = runtime.read_state(home)
        sources = [state.get("effective")] if state and isinstance(state.get("effective"), dict) else []
        if not sources:
            from pathlib import Path
            try:
                file_config = json.loads((Path(home) / runtime.CONFIG_FILE).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                file_config = None
            if isinstance(file_config, dict):
                sources = [file_config]
        for source in sources:
            if "context_budget" in source:
                raw = source["context_budget"]
                break
    except Exception:  # noqa: BLE001 - a broken runtime file never blocks a session
        raw = None
    return parse(raw)


# ---------------------------------------------------------------------------------------------------------------
# Accounting

def account(context, config, rendered_bytes=None):
    """Per-layer bytes and est. tokens of ``context`` as the model would see it (after the lossless reference
    dedupe of promptcontext, so a list shown once is counted once). ``rendered_bytes`` (the whole message) makes
    the envelope/overhead visible: total = rendered, overhead = rendered - sum of fields."""
    from .promptcontext import project_context
    view, _references = project_context(context)
    r = config["R"]
    fields = {key: _size(value) for key, value in view.items()}
    layers = {name: 0 for name in DEFAULT_CAPS}
    for key, nbytes in fields.items():
        layers[_layer_of(key)] += nbytes
    layers["memory"] = sum(layers[name] for name in MEMORY_KEYS)
    field_sum = sum(fields.values())
    total_bytes = rendered_bytes if rendered_bytes is not None else field_sum
    out_layers = {}
    for name, cap in config["caps"].items():
        est = estimate(layers[name], r)
        out_layers[name] = {"bytes": layers[name], "est_tokens": est, "cap": cap, "over": est > cap}
    total_est = estimate(total_bytes, r)
    return {
        "method": METHOD, "R": r,
        "layers": out_layers,
        "fields": {key: fields[key] for key in sorted(fields, key=lambda k: -fields[k])[:12]},
        "overhead_bytes": max(0, total_bytes - field_sum),
        "total": {"bytes": total_bytes, "est_tokens": total_est, "cap": config["total"],
                  "over": total_est > config["total"]},
    }


def _layer_of(key):
    for name, keys in MEMORY_KEYS.items():
        if key in keys:
            return name
    if key in WORK_KEYS:
        return "work"
    if key in EVENT_KEYS:
        return "events"
    if key in RUN_KEYS:
        return "runs"
    return "rest"


# ---------------------------------------------------------------------------------------------------------------
# The layered view (enforce). Input: the full snapshot from Store.context plus the engine's extras.

def layered(store, full, config):
    """A new dict; ``full`` is not modified. Returns (view, cuts) where cuts lists every capped field with its
    continuation."""
    r, caps = config["R"], config["caps"]
    view = dict(full)
    cuts = []
    view.pop("memories", None)

    # Working: the dream's working_context + every memory written since it (newest first), so answers and
    # corrections that arrived after the dream are visible at once.
    working = full.get("working_context")
    since_at = working.get("created_at") if isinstance(working, dict) else None
    shown_ids = set()
    if isinstance(working, dict):
        shown_ids.add(working.get("id"))
    room = caps["working"] * r - _size(working)
    since, since_more = [], 0
    for memory in _active_newest(store):
        if since_at is not None and str(memory.get("created_at", "")) <= since_at:
            break
        if memory["id"] in shown_ids:
            continue
        item = _memory_full(memory)
        cost = _size(item) + 4
        if room - cost < 0:
            since_more += 1
            continue
        since.append(item)
        shown_ids.add(memory["id"])
        room -= cost
    view["since_dream"] = {"since": since_at, "memories": since, "more": since_more}
    while since and _size(working) + _size(view["since_dream"]) > caps["working"] * r:  # exact, as rendered
        shown_ids.discard(since.pop()["id"])
        view["since_dream"]["more"] = since_more = since_more + 1
    if since_more:
        cuts.append(_cut("since_dream", "%d newer memories left out" % since_more,
                         "memory_search", {"since": since_at or "", "limit": 50}))

    # Long-term: self/people/views as rendered today, then procedures and preferences newest first.
    fixed = sum(_size(full.get(key)) for key in MEMORY_KEYS["long_term"] if key in full and key != "long_term")
    room = caps["long_term"] * r - fixed
    long_term, lt_more = [], 0
    in_self = _self_ids(full)
    for memory in _active_newest(store):
        if memory.get("kind") not in ("procedure", "preference") or memory["id"] in shown_ids:
            continue
        if memory["id"] in in_self:
            continue
        item = _memory_full(memory)
        cost = _size(item) + 4
        if room - cost < 0:
            lt_more += 1
            continue
        long_term.append(item)
        shown_ids.add(memory["id"])
        room -= cost
    view["long_term"] = long_term
    while long_term and fixed + _size(long_term) > caps["long_term"] * r:
        shown_ids.discard(long_term.pop()["id"])
        lt_more += 1
    if lt_more:
        cuts.append(_cut("long_term", "%d procedures/preferences left out" % lt_more,
                         "memory_search", {"query": "procedure"}))

    # Project knowledge: a deterministic digest per relevant readable project (max 3).
    view["project_knowledge"], project_cuts = _project_digests(store, full, caps["project"] * r)
    cuts.extend(project_cuts)

    # Retrieval index: compact one-line pointers to active memories not shown, newest first.
    index, index_more = [], 0
    room = caps["index"] * r
    hidden = 0
    for memory in _active_newest(store):
        if memory["id"] in shown_ids or memory["id"] in in_self:
            continue
        hidden += 1
        line = "%s %s %s: %s" % (memory["id"], str(memory.get("created_at", ""))[:10], memory.get("kind"),
                                 _clip(" ".join(str(memory.get("predicate", "")).split()), INDEX_PREDICATE_CHARS))
        cost = len(line.encode("utf-8")) + 8
        if room - cost < 0:
            index_more += 1
            continue
        index.append(line)
        room -= cost
    while index and _size(index) > caps["index"] * r:
        index.pop()
        index_more += 1
    view["memory_index"] = index
    view["memory_index_truncated"] = bool(index_more)
    view["memory_context_truncated"] = bool(hidden)
    if index_more:
        cuts.append(_cut("memory_index", "%d of %d hidden memories not listed" % (index_more, hidden),
                         "memory_search", {"since": "1970-01-01T00:00:00Z", "limit": 50}))

    # Work: every open work row stays, with its status, waits and links; long text and evidence are cut.
    view["work"] = [_work_row(work, cuts) for work in full.get("work") or []]
    if _size(view["work"]) > caps["work"] * r:
        for row in view["work"]:
            for key in ("description", "note"):
                if isinstance(row.get(key), str) and len(row[key]) > 200:
                    row[key] = row[key][:200] + "…"
                    row["text_cut"] = True
            row.pop("evidence", None)
        cuts.append(_cut("work", "descriptions/notes cut to 200 chars, evidence lists dropped (counts kept)",
                         "work_get", {"id": "<work id>"}))
    if _size(view["work"]) > caps["work"] * r:  # still over: notes to 120 chars, descriptions only by work_get
        for row in view["work"]:
            if "description" in row:
                row["description"] = None
                row["text_cut"] = True
            if isinstance(row.get("note"), str) and len(row["note"]) > 120:
                row["note"] = row["note"][:120] + "…"
                row["text_cut"] = True
        cuts.append(_cut("work", "descriptions left out, notes cut to 120 chars", "work_get", {"id": "<work id>"}))

    # Recent runs: summary head, events reduced to pointers.
    runs = []
    for run in full.get("recent_runs") or []:
        row = {key: run.get(key) for key in ("id", "status", "created_at", "finished_at", "cost", "error",
                                             "failed_tool_count") if key in run}
        summary = run.get("summary") or ""
        row["summary"] = _clip(summary, RUN_SUMMARY_CHARS)
        row["summary_len"] = len(summary)
        row["event_ids"] = run.get("event_ids") or []
        runs.append(row)
    while runs and _size(runs) > caps["runs"] * r:
        runs.pop()
    view["recent_runs"] = runs
    if len(runs) < len(full.get("recent_runs") or []) or any(row["summary_len"] > RUN_SUMMARY_CHARS for row in runs):
        cuts.append(_cut("recent_runs", "summaries cut to %d chars; %d of %d runs listed"
                         % (RUN_SUMMARY_CHARS, len(runs), len(full.get("recent_runs") or [])),
                         "employee_context", {"section": "recent_runs"}))

    # Current events: never dropped; a long body is a head + body_len + event_get pointer.
    long_events = []
    for key in ("events", "pending_events"):
        if isinstance(full.get(key), list):
            view[key] = [_event_head(event, long_events) for event in full[key]]
    if isinstance(full.get("run"), dict) and isinstance(full["run"].get("events"), list):
        view["run"] = dict(full["run"], events=[_event_head(event, []) for event in full["run"]["events"]])
    for event_id in sorted(set(long_events)):
        cuts.append(_cut("events", "body of %s over %d bytes shown as head" % (event_id, EVENT_BODY_BYTES),
                         "event_get", {"id": event_id, "body_offset": 0, "body_chars": 8000}))

    # Threads: newest items kept within what the events layer has left.
    threads = full.get("threads") or {}
    if threads:
        room = caps["events"] * r - _size(view.get("events"))
        bounded = {}
        share = max(0, room / max(1, len(threads)))
        for name in sorted(threads):
            value = threads[name]
            items = value.get("items") if isinstance(value, dict) else value
            if not isinstance(items, list):
                bounded[name] = value
                continue
            kept = list(items)  # oldest first; the newest items stay
            while kept and _size(kept) > share:
                kept.pop(0)
            if isinstance(value, dict):
                bounded[name] = dict(value, items=kept, truncated=bool(value.get("truncated")) or len(kept) < len(items))
            else:
                bounded[name] = kept
            if len(kept) < len(items):
                cuts.append(_cut("threads", "thread %s: newest %d of %d items shown" % (name, len(kept), len(items)),
                                 "thread_history", {"thread": name, "limit": 50}))
        view["threads"] = bounded
    return view, cuts


def _cut(field, what, tool, args):
    return {"field": field, "what": what, "continue_with": tool, "args": args}


def _clip(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[:limit] + "…"


def _identity_id(full):
    identity = full.get("identity")
    return identity.get("id") if isinstance(identity, dict) else None


def _self_ids(full):
    """IDs of self-subject memories already listed (ID + gist) inside the rendered `self` file."""
    text = full.get("self")
    if not isinstance(text, str):
        return set()
    import re
    return set(re.findall(r"memory-[0-9a-f]{32}", text))


def _active_newest(store):
    return [m for m in reversed(store._all("memories")) if not m.get("superseded_by")]


def _memory_full(memory):
    return {key: memory.get(key) for key in ("id", "subject", "kind", "predicate", "value", "source", "replaces",
                                             "created_at")}


def _work_row(work, cuts):
    row = dict(work)
    for key, limit in (("description", WORK_DESCRIPTION_CHARS), ("note", WORK_NOTE_CHARS)):
        if isinstance(row.get(key), str) and len(row[key]) > limit:
            row[key] = row[key][:limit] + "…"
            row["text_cut"] = True
    evidence = work.get("evidence")
    if isinstance(evidence, list):
        row["evidence_count"] = len(evidence)
        if len(evidence) > WORK_EVIDENCE_SHOWN:
            row["evidence"] = evidence[-WORK_EVIDENCE_SHOWN:]
            row["evidence_partial"] = True
    if row.get("text_cut") or row.get("evidence_partial"):
        cuts.append(_cut("work", "%s: text or evidence shortened" % work.get("id"), "work_get", {"id": work.get("id")}))
    return row


def _event_head(event, long_events):
    if not isinstance(event, dict) or not isinstance(event.get("body"), str):
        return event
    body = event["body"]
    raw = body.encode("utf-8")
    if len(raw) <= EVENT_BODY_BYTES:
        return event
    head = raw[:EVENT_BODY_BYTES].decode("utf-8", "ignore")
    long_events.append(event.get("id"))
    return dict(event, body=head, body_len=len(body), body_truncated=True,
                body_next={"tool": "event_get", "id": event.get("id"), "body_offset": len(head)})


def relevant_projects(store, full, me):
    """Projects tagged on current events or on open published work, newest activity first, readable only, max 3."""
    from . import board
    readable = set(board.readable_projects(store, me))
    seen = {}
    for event in full.get("events") or []:
        ref = event.get("project_ref") if isinstance(event, dict) else None
        if isinstance(ref, dict) and ref.get("id"):
            seen[ref["id"]] = max(seen.get(ref["id"], ""), str(event.get("created_at", "")))
    for work in full.get("work") or []:
        project = work.get("publish") if isinstance(work, dict) else None
        if isinstance(project, str) and project:
            seen[project] = max(seen.get(project, ""), str(work.get("updated_at", "")))
    for line in full.get("project_bindings") or []:
        project = line.get("project") if isinstance(line, dict) else None
        if isinstance(project, str) and project:
            seen.setdefault(project, "")
    ordered = sorted((p for p in seen if p in readable), key=lambda p: (seen[p], p), reverse=True)
    return ordered[:MAX_PROJECTS]


def _project_digests(store, full, room_bytes):
    from . import board, capture
    cuts = []
    me = capture.home_id(store)
    try:
        names = relevant_projects(store, full, me)
    except Exception:  # noqa: BLE001 - a broken project never blocks a session
        return [], cuts
    if not names:
        return [], cuts
    opener = board._default_opener(store)
    share = room_bytes / len(names)
    out = []
    for name in names:
        try:
            with opener(name) as ps:
                if not ps.may_read(me):
                    continue
                state = ps.state()
        except Exception:  # noqa: BLE001
            continue
        lines = _digest_lines(state)
        kept, used = [], _size({"project": name, "lines": [], "more": 0}) + 40
        for line in lines:
            cost = len(json.dumps(line, ensure_ascii=False).encode("utf-8")) + 6
            if used + cost > share:
                break
            kept.append(line)
            used += cost
        more = len(lines) - len(kept)
        out.append({"project": name, "lines": kept, "more": more})
        if more:
            cuts.append(_cut("project_knowledge", "%s: %d of %d digest lines left out" % (name, more, len(lines)),
                             "project_memory_search", {"project": name, "query": ""}))
    return out, cuts


def _digest_lines(state):
    records = (state or {}).get("records") or {}
    order = (("intent", "current"), ("lesson", "accepted"), ("lesson", "proposed"))
    lines = []
    for kind, status in order:
        chosen = sorted((rec for rec in records.values() if rec.get("kind") == kind and rec.get("status") == status),
                        key=lambda rec: rec.get("seq", 0), reverse=True)
        for rec in chosen:
            title = " ".join(str(rec.get("title") or rec.get("statement") or "").split())
            lines.append("%s %s %s: %s" % (rec.get("id"), kind, status, _clip(title, PROJECT_LINE_CHARS)))
    return lines


# ---------------------------------------------------------------------------------------------------------------
# The engine entry point.

def grouped(cuts):
    """Cuts of one field and tool as one entry: what (first), count, and every args object (IDs, threads)."""
    out, index = [], {}
    for cut in cuts:
        key = (cut["field"], cut["continue_with"])
        if key not in index:
            index[key] = dict(field=cut["field"], what=cut["what"], continue_with=cut["continue_with"], args=[])
            out.append(index[key])
        entry = index[key]
        if cut["args"] not in entry["args"]:
            entry["args"].append(cut["args"])
    for entry in out:
        if len(entry["args"]) > 1:
            entry["what"] = "%d cuts, e.g. %s" % (len(entry["args"]), entry["what"])
    return out


def section(config, accounting, cuts):
    """The `context_budget` snapshot section (enforce only)."""
    return {"mode": config["mode"], "method": accounting["method"], "R": accounting["R"],
            "layers": {name: {k: v for k, v in layer.items() if k != "bytes"}
                       for name, layer in accounting["layers"].items()},
            "total": {k: v for k, v in accounting["total"].items() if k != "bytes"},
            "cuts": grouped(cuts),
            "full_snapshot": {"continue_with": "employee_context", "args": {"section": "<key>"}},
            "problems": list(config["problems"])}


def prepare(store, context, render):
    """Apply the home's mode to a finished session snapshot. ``render(ctx) -> str`` is the executor's own renderer.

    Returns (context_for_model, record) where record is what the run keeps (None when off)."""
    config = load(store.home)
    if config["mode"] == "off":
        return context, None
    full_bytes = len(render(context).encode("utf-8"))
    full_acc = account(context, config, rendered_bytes=full_bytes)
    try:
        view, cuts = layered(store, context, config)
        if config["mode"] == "enforce":
            view["context_budget"] = None  # placeholder so its own size is counted below
            view_bytes = len(render(view).encode("utf-8"))
            view_acc = account(view, config, rendered_bytes=view_bytes)
            view["context_budget"] = section(config, view_acc, cuts)
            view_bytes = len(render(view).encode("utf-8"))
            view_acc = account(view, config, rendered_bytes=view_bytes)
        else:
            view_bytes = len(render(view).encode("utf-8"))
            view_acc = account(view, config, rendered_bytes=view_bytes)
        layered_error = None
    except Exception as exc:  # noqa: BLE001 - enforce falls back to the full snapshot, never blocks a session
        view, cuts, view_acc, layered_error = None, [], None, type(exc).__name__
    record = {"mode": config["mode"], "method": METHOD, "R": config["R"],
              "shown": "layered" if config["mode"] == "enforce" and view is not None else "full",
              "full": full_acc, "layered": view_acc, "cuts": len(cuts), "problems": list(config["problems"])}
    if layered_error:
        record["layered_error"] = layered_error
    if config["mode"] == "enforce" and view is not None:
        return view, record
    return context, record


def status_summary(latest):
    """Shared-status form of Store.context_budget_latest(): numbers and flags only, never text."""
    if not isinstance(latest, dict) or not isinstance(latest.get("record"), dict):
        return None
    record = latest["record"]
    out = {"run": latest.get("run"), "at": latest.get("at"), "mode": record.get("mode"),
           "shown": record.get("shown"), "method": record.get("method"), "R": record.get("R"),
           "problems": len(record.get("problems") or [])}
    for view in ("full", "layered"):
        acc = record.get(view)
        if isinstance(acc, dict) and isinstance(acc.get("total"), dict):
            out[view] = {"est_tokens": acc["total"].get("est_tokens"), "cap": acc["total"].get("cap"),
                         "over": bool(acc["total"].get("over")),
                         "over_layers": sorted(name for name, layer in (acc.get("layers") or {}).items()
                                               if isinstance(layer, dict) and layer.get("over"))}
        else:
            out[view] = None
    if record.get("layered_error"):
        out["layered_error"] = record["layered_error"]
    first = record.get("first_call")
    if isinstance(first, dict):
        out["first_call_tokens"] = sum(v for v in first.values() if isinstance(v, int) and not isinstance(v, bool))
    return out
