"""#164 P1: per-layer context budgets for the normal-session snapshot.

Three modes, set by the operator-only runtime key ``context_budget`` (Codex Q4/Q7):

- ``off``: the snapshot is today's, nothing is measured.
- ``measure``: the snapshot the model sees is today's, byte for byte. The accounting of that snapshot and
  of the layered view it *would* get is recorded on the run record and shown on status surfaces only.
- ``enforce`` (default since 0.2.1, cost defaults C1; an absent or invalid key means enforce): the model gets the layered view: bounded memory layers, capped work/runs/threads/event bodies, and a
  ``context_budget`` section naming every capped field's continuation tool.

Sizes are estimates: ``est_tokens = ceil(utf8 bytes / R)``, one stated R everywhere (default 3.0). Nothing here
counts real tokens; executor telemetry (first-call usage) is recorded beside it for calibration. Nothing here
deletes or changes stored records: the view only shortens what one session is shown, and every cut names the tool
that reads the rest.
"""

import json
import math

MODES = ("off", "measure", "enforce")
DEFAULT_MODE = "enforce"  # 0.2.1 cost defaults C1 (Codex GO q1): explicit measure/off is the operator off-switch
METHOD = "estimate (utf8 bytes / R)"
DEFAULT_R = 3.0
# Starting targets in est. tokens (#164 issue table; Codex Q1 event-f7216409). Tunable, not owner tradeoffs.
DEFAULT_CAPS = {
    "working": 3000, "long_term": 2000, "selection": 1000, "project": 4000, "index": 1000, "memory": 11000,
    "work": 5000, "events": 6000, "runs": 1500, "routines": 4000, "rest": 4000,
}
# #164 follow-up D2 (Codex GO event-62d9a09b): routines_due swings 0 -> ~3.8k by session kind (the dream's guidance and
# layers input) while the other rest fields stay level, so it has its own layer; rest is sized to the measured static
# rest (max ~3.9k over 55 enforce runs, reviews/i164/digest-rest/P0.md M3).
# P2-fix A (Codex event-3d2e9b0d): `selection` is the room of the dream's long_term_selection, apart from the self
# file; it renders inside the long_term layer, so it is a cap but not a layer of its own (accounting reports the
# long_term layer against long_term + selection).
NOT_LAYERS = ("selection",)
COST_LIST_MAX = 10
DEFAULT_TOTAL = 28000  # #164 follow-up Q1 (Codex event-62d9a09b): room for the write-grant digest
EVENT_BODY_BYTES = 8 * 1024  # Codex Q2: per-event body cap; the input is never dropped
# #164 P3-fix D2 (Codex Q1 event-3f50e5fb): when current inputs at 8 KB heads are over caps.events, one common head n
# in [EVENT_HEAD_FLOOR_BYTES, EVENT_BODY_BYTES] is chosen so they fit; at the floor they may still go over (reason).
EVENT_HEAD_FLOOR_BYTES = 1024
WORK_DESCRIPTION_CHARS = 600
WORK_NOTE_CHARS = 1200
WORK_EVIDENCE_SHOWN = 2
RUN_SUMMARY_CHARS = 300
MAX_PROJECTS = 3  # Codex Q6
# #164 total refit (Codex GO event-4b2054cd): the layer caps add up to more than the total, so an enforce view can be
# over the total while every elastic layer is within its own cap. Such a view is rebuilt once with these layers'
# caps lowered, in this order, by the overflow + REFIT_MARGIN, never below REFIT_FLOOR of the cap. Both can be read
# again by search; work, rest, routines and events are what the employee has to act on, so they never yield.
REFIT_ORDER = ("project", "index")
REFIT_FLOOR = 0.5
REFIT_MARGIN = 0.02
REFIT_RESERVE = 100  # est. tokens for what the refit itself adds: the section's refit block and the cut notes
PROJECT_LINE_CHARS = 240
INDEX_PREDICATE_CHARS = 90
TASK_USE_DAYS = 14  # P2 D2 (Codex Q4): task use = distinct non-dream runs whose lookups returned the ID
TASK_USE_MAX_RUNS = 300
RETURNED_IDS_MAX = 50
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
ROUTINE_KEYS = ("routines_due",)


def _size(value):
    # Keep selection and clipping on their original conservative sizing.
    return len(json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))


def estimate(nbytes, r):
    return int(math.ceil(nbytes / float(r)))


# ---------------------------------------------------------------------------------------------------------------
# Configuration: lenient. A bad value never fails a session; it falls back to the default and is reported.

def parse(raw):
    """``raw`` = the runtime key's value (or None). Returns {mode, R, total, caps, problems}."""
    from . import compaction
    config = {"mode": DEFAULT_MODE, "R": DEFAULT_R, "total": DEFAULT_TOTAL, "caps": dict(DEFAULT_CAPS), "problems": [],
              "compaction": dict(compaction.DEFAULTS)}
    if raw is None:
        return config
    problems = config["problems"]
    if not isinstance(raw, dict):
        problems.append("context_budget must be an object; defaults used")
        return config
    for name in sorted(set(raw) - {"mode", "R", "total", "caps", "compaction"}):
        problems.append("context_budget.%s is not a known setting; ignored" % name)
    mode = raw.get("mode", DEFAULT_MODE)
    if mode in MODES:
        config["mode"] = mode
    else:
        problems.append("context_budget.mode must be off, measure or enforce; %s used" % DEFAULT_MODE)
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
    # #164 P3 D7: the overflow compaction thresholds (operator keys, lenient like the caps)
    config["compaction"] = compaction.parse(raw.get("compaction"), problems)
    return config


def _cap_ok(value):
    return (isinstance(value, int) and not isinstance(value, bool) and CAP_BOUNDS[0] <= value <= CAP_BOUNDS[1])


def load(home):
    """The effective context_budget: the running worker's effective runtime settings, else runtime.json as written,
    else defaults. Never raises."""
    return parse(raw_setting(home))


def raw_setting(home):
    """The context_budget value as set (running worker's effective settings, else runtime.json), or None when no
    source sets the key (0.2.1: None means enforce). Never raises."""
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
    return raw


# ---------------------------------------------------------------------------------------------------------------
# Accounting

def account(context, config, rendered_bytes=None):
    """Per-layer bytes and est. tokens of ``context`` as the model would see it (after the lossless reference
    dedupe of promptcontext, so a list shown once is counted once). ``rendered_bytes`` (the whole message) makes
    the envelope/overhead visible: total = rendered, overhead = rendered - sum of fields."""
    from .promptcontext import presentation, snapshot_json
    view, _, _ = presentation(context)
    r = config["R"]
    fields = {key: len(snapshot_json(value).encode("utf-8")) for key, value in view.items()}
    layers = {name: 0 for name in DEFAULT_CAPS}
    for key, nbytes in fields.items():
        layers[_layer_of(key)] += nbytes
    layers["memory"] = sum(layers[name] for name in MEMORY_KEYS)
    field_sum = sum(fields.values())
    total_bytes = rendered_bytes if rendered_bytes is not None else field_sum
    out_layers = {}
    for name, cap in config["caps"].items():
        if name in NOT_LAYERS:
            continue
        if name == "long_term":
            cap = cap + config["caps"].get("selection", 0)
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
    if key in ROUTINE_KEYS:
        return "routines"
    return "rest"


# ---------------------------------------------------------------------------------------------------------------
# The layered view (enforce). Input: the full snapshot from Store.context plus the engine's extras.

def since_anchor(full):
    """#164 P3 A1: where since_dream starts. Normally the active working_context's time (a mid-day compaction moves
    it, Codex Q5). In a dream session (routines_due lists the dream) it is never later than the previous dream's
    re-arm (`since_dream_from`), so a compaction's working_context cannot narrow what the dream reviews."""
    working = full.get("working_context")
    since_at = working.get("created_at") if isinstance(working, dict) else None
    for item in full.get("routines_due") or []:
        if isinstance(item, dict) and item.get("kind") == "dream" and item.get("since_dream_from"):
            if since_at is None or item["since_dream_from"] < since_at:
                since_at = item["since_dream_from"]
    return since_at


def layered(store, full, config, demand=None, fit=None):
    """A new dict; ``full`` is not modified. Returns (view, cuts) where cuts lists every capped field with its
    continuation. ``demand`` (a dict, when given) receives the uncut est. tokens of the working, long_term and
    project layers as [est, cap] (#164 P3 D1)."""
    r, caps = config["R"], config["caps"]
    view = dict(full)
    cuts = []
    view.pop("memories", None)
    need = {"working": 0, "long_term": 0, "project": 0}

    # Working: the dream's working_context + every memory written since it (newest first), so answers and
    # corrections that arrived after the dream are visible at once.
    working = full.get("working_context")
    since_at = since_anchor(full)
    shown_ids = set()
    if isinstance(working, dict):
        shown_ids.add(working.get("id"))
    room = caps["working"] * r - _size(working)
    since, since_more = [], 0
    # P2 D1: the dream's selection renders in long_term with its flags, so since_dream leaves those IDs to it.
    selected, views_state = _selected_memories(store, full)
    selected_ids = {item["id"] for item in selected}
    for memory in _active_newest(store):
        if since_at is not None and str(memory.get("created_at", "")) <= since_at:
            break
        if memory["id"] in shown_ids or _is_view(memory) or memory["id"] in selected_ids:
            continue
        item = _memory_full(memory)
        cost = _size(item) + 4
        need["working"] += cost
        if room - cost < 0:
            since_more += 1
            continue
        since.append(item)
        shown_ids.add(memory["id"])
        room -= cost
    need["working"] += _size(working) + _size({"since": since_at, "memories": [], "more": 0})
    view["since_dream"] = {"since": since_at, "memories": since, "more": since_more}
    while since and _size(working) + _size(view["since_dream"]) > caps["working"] * r:
        shown_ids.discard(since.pop()["id"])
        view["since_dream"]["more"] = since_more = since_more + 1
    if since_more:
        cuts.append(_cut("since_dream", "%d newer memories left out" % since_more,
                         "memory_search", {"since": since_at or "", "limit": 50}))

    # Long-term: self/people/views as rendered today, then the dream's long_term_selection in its order (P2 D1),
    # then procedures and preferences newest first in any room left.
    # P2-fix A: the selection has its own room (caps.selection), independent of the self file; the fill keeps
    # long_term minus self/people/views.
    fixed = sum(_size(full.get(key)) for key in MEMORY_KEYS["long_term"] if key in full and key != "long_term")
    long_term, lt_more = [], 0
    in_self = _self_ids(full)
    room = caps["selection"] * r
    need["long_term"] += fixed
    for item in selected:
        if item["id"] in shown_ids or item["id"] in in_self:
            continue
        cost = _size(item) + 4
        need["long_term"] += cost
        if room - cost < 0:
            lt_more += 1
            continue
        long_term.append(item)
        shown_ids.add(item["id"])
        room -= cost
    room = caps["long_term"] * r - fixed
    for memory in _active_newest(store):
        if memory.get("kind") not in ("procedure", "preference") or memory["id"] in shown_ids:
            continue
        if memory["id"] in in_self or _is_view(memory):
            continue
        item = _memory_full(memory)
        cost = _size(item) + 4
        need["long_term"] += cost
        if room - cost < 0:
            lt_more += 1
            continue
        long_term.append(item)
        shown_ids.add(memory["id"])
        room -= cost
    view["long_term"] = long_term
    while long_term and fixed + _size(long_term) > (caps["long_term"] + caps["selection"]) * r:
        shown_ids.discard(long_term.pop()["id"])
        lt_more += 1
    if lt_more:
        cuts.append(_cut("long_term", "%d procedures/preferences left out" % lt_more,
                         "memory_search", {"query": "procedure"}))

    # Project knowledge: per relevant readable project (max 3), the dream's project_digest IDs looked up in the
    # current fold (P2 D1), then the deterministic digest in any room left.
    refit = config.get("refit") or {}
    from . import capture
    with capture.snapshot_reads(store) as reads:  # storage P4a: the mirror when the server is down
        view["project_knowledge"], project_cuts = _project_digests(store, full, caps["project"] * r, views_state,
                                                                   need, note=_refit_note(refit, "project"))
    if reads["down"] and "projects_stale_since" not in view:
        view["projects_stale_since"] = reads["stale_since"]
    cuts.extend(project_cuts)

    # Retrieval index: compact one-line pointers to active memories not shown, ranked by task use (P2 D2: distinct
    # non-dream runs whose lookups returned the ID; display never counts), then newest first.
    index, index_more = [], 0
    room = caps["index"] * r
    hidden = 0
    try:
        use = task_use(store)
    except Exception:  # noqa: BLE001 - a broken receipt file never blocks a session
        use = {}
    newest = _active_newest(store)
    order = {memory["id"]: n for n, memory in enumerate(newest)}
    for memory in sorted(newest, key=lambda m: (-use.get(m["id"], 0), order[m["id"]])):
        if memory["id"] in shown_ids or memory["id"] in in_self or _is_view(memory):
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
        cuts.append(_cut("memory_index", "%d of %d hidden memories not listed%s" % (index_more, hidden,
                                                                                  _refit_note(refit, "index")),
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

    # Current events: never dropped; a long body is a head + body_len + event_get pointer. P3-fix D1: one common head
    # size, scaled down from 8 KB to the floor so the events layer (as accounted, after the dedupe) fits its cap.
    reserve = _size(full["threads"]) if "threads" in full and not full["threads"] else 0  # an empty threads key
    head_bytes, events_fit = _fit_heads(full, caps["events"] * r - reserve)
    long_events = []
    for key in ("events", "pending_events"):
        if isinstance(full.get(key), list):
            view[key] = [_event_head(event, long_events, head_bytes) for event in full[key]]
    if isinstance(full.get("run"), dict) and isinstance(full["run"].get("events"), list):
        view["run"] = dict(full["run"], events=[_event_head(event, [], head_bytes) for event in full["run"]["events"]])
    heads_by_id = {e.get("id"): _head_limit(head_bytes, e) for key in ("events", "pending_events")
                   for e in (full.get(key) or []) if isinstance(e, dict)}
    lengths = {e.get("id"): len(e["body"].encode("utf-8")) for key in ("events", "pending_events")
               for e in (full.get(key) or []) if isinstance(e, dict) and isinstance(e.get("body"), str)}
    for event_id in sorted(set(long_events)):
        cuts.append(_cut("events", "body of %s (%s bytes) shown as a %d-byte head" % (event_id, lengths.get(event_id),
                                                                                     heads_by_id.get(event_id, head_bytes)),
                         "event_get", {"id": event_id, "body_offset": 0, "body_chars": 8000}))
    if fit is not None:
        fit.update(events_fit, cut=len(set(long_events)))

    # Threads: newest items kept within what the events layer has left.
    threads = full.get("threads") or {}
    if threads:
        room = caps["events"] * r - _events_layer_bytes(full, head_bytes)  # P3-fix: the leftover after all inputs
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
    if views_state["stale"] or views_state["errors"] or views_state["replaced"]:
        view["dream_views"] = {key: views_state[key] for key in ("stale", "replaced", "errors") if views_state[key]}
    if demand is not None:
        demand.update({"working": [estimate(need["working"], r), caps["working"]],
                       "long_term": [estimate(need["long_term"], r), caps["long_term"] + caps["selection"]],
                       "project": [estimate(need["project"], r), caps["project"]]})
    return view, cuts


def _refit_note(refit, layer):
    """The words a second-pass cut carries: which layer gave way and to what cap (empty on a first pass)."""
    if layer not in refit:
        return ""
    return " (refit to fit the total: %s cap %d)" % (layer, refit[layer])


def refit_caps(caps, accounting):
    """The lowered caps for one rebuild of an over-total view, or None when the total is not over. Each layer in
    REFIT_ORDER gives up to (what it uses, at most its cap) - (its floor); the need is the overflow + REFIT_MARGIN
    + REFIT_RESERVE.
    A layer that gives nothing keeps its cap. Returns {layer: cap} for every layer in REFIT_ORDER."""
    total = (accounting or {}).get("total") or {}
    if not total.get("over"):
        return None
    need = int(math.ceil((total["est_tokens"] - total["cap"]) * (1 + REFIT_MARGIN))) + REFIT_RESERVE
    out = {}
    for name in REFIT_ORDER:
        cap = caps[name]
        used = min(cap, ((accounting.get("layers") or {}).get(name) or {}).get("est_tokens", cap))
        give = min(need, max(0, used - int(cap * REFIT_FLOOR)))
        out[name] = used - give if give > 0 else cap
        need -= give
    return out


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
    from . import roster
    return roster.self_index_ids(full.get("self"))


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


def _level(event):
    """#170: an input's message level (urgent | normal | background); absent means normal."""
    level = event.get("level") if isinstance(event, dict) else None
    return level if level in ("urgent", "background") else "normal"


def _head_limit(limit, event):
    """#170 Q3: ``limit`` is one common head (int) or a head per level ({"urgent": u, "normal": n, "background": b})."""
    return limit.get(_level(event), EVENT_BODY_BYTES) if isinstance(limit, dict) else limit


def _event_head(event, long_events, limit=EVENT_BODY_BYTES):
    if not isinstance(event, dict) or not isinstance(event.get("body"), str):
        return event
    limit = _head_limit(limit, event)
    body = event["body"]
    raw = body.encode("utf-8")
    if len(raw) <= limit:
        return event
    head = raw[:limit].decode("utf-8", "ignore")
    long_events.append(event.get("id"))
    return dict(event, body=head, body_len=len(body), body_truncated=True,
                body_next={"tool": "event_get", "id": event.get("id"), "body_offset": len(head)})


def _events_layer_bytes(full, limit):
    """Bytes the events layer's input part (events, pending_events, run) would count with heads at ``limit``,
    using selection sizing after candidate reference deduplication."""
    from .promptcontext import project_context
    part = {}
    for key in ("events", "pending_events"):
        if isinstance(full.get(key), list):
            part[key] = [_event_head(event, [], limit) for event in full[key]]
    if isinstance(full.get("run"), dict) and isinstance(full["run"].get("events"), list):
        part["run"] = dict(full["run"], events=[_event_head(event, [], limit) for event in full["run"]["events"]])
    projected, _refs = project_context(part)
    return sum(_size(value) for value in projected.values())


def _fit_heads(full, room):
    """P3-fix D1/D2: the largest common head n in [floor, 8 KB] whose events part fits ``room`` bytes (binary search
    on the serialized size, not raw body bytes: escaping and cut fields count). Returns (n, events_fit).

    #170 Q3 (Codex event-23178683): when inputs carry levels, background bodies go to the floor first, then the
    common head applies to normal bodies, and urgent bodies are headed last. The head is then a per-level dict
    and events_fit gains ``heads``; with only normal inputs the result is the P3-fix common head, unchanged."""
    inputs = full.get("events") if isinstance(full.get("events"), list) else full.get("pending_events")
    count = len(inputs) if isinstance(inputs, list) else 0
    fit = {"inputs": count, "head_bytes": EVENT_BODY_BYTES, "at_floor": False}
    if not count or _events_layer_bytes(full, EVENT_BODY_BYTES) <= room:
        return EVENT_BODY_BYTES, fit
    levels = {_level(event) for event in inputs}
    if levels == {"normal"}:
        if _events_layer_bytes(full, EVENT_HEAD_FLOOR_BYTES) > room:
            fit.update(head_bytes=EVENT_HEAD_FLOOR_BYTES, at_floor=True)
            return EVENT_HEAD_FLOOR_BYTES, fit
        fit["head_bytes"] = _search_head(full, room, lambda n: n)
        return fit["head_bytes"], fit
    floor, top = EVENT_HEAD_FLOOR_BYTES, EVENT_BODY_BYTES
    stages = (lambda n: {"background": floor, "normal": top, "urgent": top} if n == top else None,
              lambda n: {"background": floor, "normal": n, "urgent": top},
              lambda n: {"background": floor, "normal": floor, "urgent": n})
    heads = None
    for stage in stages:
        if stage(top) is None:
            continue
        if _events_layer_bytes(full, stage(top)) <= room:
            heads = stage(top)
            break
        if stage(floor) is not None and _events_layer_bytes(full, stage(floor)) <= room:
            heads = stage(_search_head(full, room, stage))
            break
    at_floor = heads is None
    if at_floor:
        heads = {"background": floor, "normal": floor, "urgent": floor}
    fit.update(head_bytes=heads["normal"], at_floor=at_floor, heads=dict(heads))
    return heads, fit


def _search_head(full, room, shape):
    """The largest n in [floor, 8 KB] for which the head shape(n) fits ``room``; the floor when none does."""
    low, high = EVENT_HEAD_FLOOR_BYTES, EVENT_BODY_BYTES
    if _events_layer_bytes(full, shape(low)) > room:
        return low
    while low < high:  # invariant: low fits
        mid = (low + high + 1) // 2
        if _events_layer_bytes(full, shape(mid)) <= room:
            low = mid
        else:
            high = mid - 1
    return low


def overflow_reason(accounting, fit):
    """P3-fix D3 + A1 (Codex event-3f50e5fb): a plain-words cause when the layered view is over its total; None
    otherwise. At the floor: "N large inputs; heads at floor"; any other layer over its own cap is named too."""
    if not isinstance(accounting, dict) or not (accounting.get("total") or {}).get("over"):
        return None
    layers = accounting.get("layers") or {}
    over = [name for name in DEFAULT_CAPS if isinstance(layers.get(name), dict) and layers[name].get("over")
            and name != "memory"]
    parts = []
    if isinstance(fit, dict) and fit.get("at_floor") and "events" in over:
        parts.append("%d large input%s; heads at floor" % (fit.get("cut") or 0, "" if fit.get("cut") == 1 else "s"))
        over.remove("events")
    if over:
        parts.append("%s over %s share" % (", ".join(over), "its" if len(over) == 1 else "their"))
    return "; ".join(parts) or "no single layer over its share"


def relevant_projects(store, full, me):
    """The projects whose digest this session gets, max MAX_PROJECTS (see _relevant)."""
    return _relevant(store, full, me)[0]


def _relevant(store, full, me):
    """(names, left_out). #164 follow-up D1 (Codex event-62d9a09b): first every project whose grants are enforced and
    where ``me`` holds an explicit write row, then projects tagged on current events, on open published work or in
    project_bindings (readable only); each group newest activity first, ties by name. A write project's activity is
    its newest entry or its newest tag, whichever is later. Q2: with more than MAX_PROJECTS write projects, the newest
    win and ``left_out`` names the rest (one cuts entry)."""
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
    writes = board.write_projects(store, me)
    for name, at in writes.items():
        writes[name] = max(at, seen.get(name, ""))
    first = sorted(writes, key=lambda p: (writes[p], p), reverse=True)
    rest = sorted((p for p in seen if p in readable and p not in writes), key=lambda p: (seen[p], p), reverse=True)
    ordered = first + rest
    return ordered[:MAX_PROJECTS], first[MAX_PROJECTS:]


def _project_digests(store, full, room_bytes, views_state=None, need=None, note=""):
    from . import board, capture
    views_state = views_state if views_state is not None else _views_state()
    cuts = []
    me = capture.home_id(store)
    try:
        names, left_out = _relevant(store, full, me)
    except Exception:  # noqa: BLE001 - a broken project never blocks a session
        return [], cuts
    what = "write-grant projects not shown (only the newest %d are): %s" % (MAX_PROJECTS, ", ".join(left_out))
    for name in left_out:  # grouped() makes these one entry: this what first, one args object per project
        cuts.append(_cut("project_knowledge", what, "project_memory_search", {"project": name, "query": ""}))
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
        picked = _digest_selected(store, name, state, views_state)
        picked_ids = {line.split(" ", 1)[0] for line in picked}
        lines = picked + [line for line in _digest_lines(state) if line.split(" ", 1)[0] not in picked_ids]
        kept, used = [], _size({"project": name, "lines": [], "more": 0}) + 40
        if need is not None:  # #164 P3 D1: every digest line, uncut
            need["project"] += used + sum(len(json.dumps(line, ensure_ascii=False).encode("utf-8")) + 6
                                          for line in lines)
        for line in lines:
            cost = len(json.dumps(line, ensure_ascii=False).encode("utf-8")) + 6
            if used + cost > share:
                break
            kept.append(line)
            used += cost
        more = len(lines) - len(kept)
        out.append({"project": name, "lines": kept, "more": more})
        if more:
            cuts.append(_cut("project_knowledge", "%s: %d of %d digest lines left out%s" % (name, more, len(lines), note),
                             "project_memory_search", {"project": name, "query": ""}))
    return out, cuts


DIGEST_ORDER = (("intent", "current"), ("lesson", "accepted"), ("lesson", "proposed"))


def digest_ok(record):
    """A project record a digest may show: a current intent, an accepted or proposed lesson."""
    return isinstance(record, dict) and (record.get("kind"), record.get("status")) in DIGEST_ORDER


def _digest_line(rec):
    title = " ".join(str(rec.get("title") or rec.get("statement") or "").split())
    vouched = [f for f in rec.get("flags") or () if f.startswith("vouched by owner grant ")]  # P4c
    return "%s %s %s: %s%s" % (rec.get("id"), rec.get("kind"), rec.get("status"), _clip(title, PROJECT_LINE_CHARS),
                               " (%s)" % "; ".join(vouched) if vouched else "")


def _digest_lines(state):
    records = (state or {}).get("records") or {}
    lines = []
    for kind, status in DIGEST_ORDER:
        chosen = sorted((rec for rec in records.values() if rec.get("kind") == kind and rec.get("status") == status),
                        key=lambda rec: rec.get("seq", 0), reverse=True)
        for rec in chosen:
            lines.append(_digest_line(rec))
    return lines


# ---------------------------------------------------------------------------------------------------------------
# #164 P2: the dream's selection views, rendered verbatim (D1); task use (D2).

def _views_state():
    return {"stale": [], "replaced": [], "errors": []}


def _is_view(memory):
    from . import routines
    return memory.get("predicate") in routines.DREAM_VIEWS


def _view_ids(memory, views_state):
    """The ID list of a stored selection view, or [] with the view flagged view_error when malformed (D6)."""
    if memory is None:
        return []
    try:
        parsed = json.loads(memory.get("value"))
        ids = parsed.get("ids") if isinstance(parsed, dict) else None
        if isinstance(ids, list) and all(isinstance(i, str) for i in ids):
            return ids
    except (TypeError, ValueError):
        pass
    views_state["errors"].append({"view": memory.get("id"), "error": "view_error"})
    return []


def _selected_memories(store, full):
    """The long_term_selection's memories in order. A selected memory superseded since the dream shows as its
    active replacement (followed to the end), flagged replaced_since_selection; a gone ID is skipped as stale."""
    from . import routines
    views_state = _views_state()
    me = _identity_id(full)
    view = store.dream_view(routines.LONG_TERM_SELECTION, me) if me else None
    out, seen = [], set()
    for memory_id in _view_ids(view, views_state):
        memory = store._find("memories", memory_id)
        hops = 0
        while memory is not None and memory.get("superseded_by") and hops < 50:
            memory = store._find("memories", memory["superseded_by"])
            hops += 1
        if memory is None or memory.get("superseded_by") or _is_view(memory):
            views_state["stale"].append(memory_id)
            continue
        if memory["id"] in seen:
            continue
        seen.add(memory["id"])
        item = _memory_full(memory)
        item["selected"] = True
        if memory["id"] != memory_id:
            item["replaced_since_selection"] = memory_id
            views_state["replaced"].append(memory_id)
        out.append(item)
    return out, views_state


def _digest_selected(store, project, state, views_state):
    """The project_digest's records, looked up in the current fold now (the caller already checked may_read now);
    withdrawn/superseded or unknown IDs are skipped and counted as stale."""
    from . import routines
    view = store.dream_view(routines.PROJECT_DIGEST, project)
    records = (state or {}).get("records") or {}
    lines = []
    for record_id in _view_ids(view, views_state):
        rec = records.get(record_id)
        if not digest_ok(rec):
            views_state["stale"].append(record_id)
            continue
        lines.append(_digest_line(rec))
    return lines


def selection_room(store, predicate, subject, ids):
    """(needed, room) in est. tokens for a selection about to be written, under the home's caps now."""
    fit = selection_fit(store, predicate, subject, ids)
    return fit["needed"], fit["room"]


def selection_rooms(config):
    """P2-fix D: the room of each selection view in est. tokens and the cap key that sets it."""
    caps = config["caps"]
    return {"long_term_selection": [int(caps["selection"]), "context_budget.caps.selection"],
            "project_digest": [int(caps["project"] / MAX_PROJECTS), "context_budget.caps.project / %d" % MAX_PROJECTS]}


def selection_fit(store, predicate, subject, ids):
    """P2-fix A+D: {needed, room, cap_key, costs [[id, est]], fit, fit_tokens} for a selection about to be written,
    under the home's caps now. long_term_selection's room is caps.selection, apart from the self file (A); a
    project_digest's is caps.project / 3. fit = how many IDs fit in the given order (the longest fitting prefix)."""
    from . import routines
    config = load(store.home)
    r = config["R"]
    room, cap_key = selection_rooms(config)[
        "long_term_selection" if predicate == routines.LONG_TERM_SELECTION else "project_digest"]
    costs, fit, fit_bytes = [], 0, 0
    if predicate == routines.LONG_TERM_SELECTION:
        items = []
        for memory_id in ids:
            memory = store._find("memories", memory_id)
            if memory is not None:
                item = dict(_memory_full(memory), selected=True)
                items.append(item)
                costs.append([memory_id, estimate(_size(item) + 4, r)])
        needed = _size(items) + 4 * len(items)
        for k in range(1, len(items) + 1):
            prefix = _size(items[:k]) + 4 * k
            if estimate(prefix, r) > room:
                break
            fit, fit_bytes = k, prefix
    else:
        from . import board
        with board._default_opener(store)(subject) as ps:
            records = (ps.state() or {}).get("records") or {}
        line_bytes = []
        for record_id in ids:
            if record_id in records:
                nbytes = len(json.dumps(_digest_line(records[record_id]), ensure_ascii=False).encode("utf-8")) + 6
                line_bytes.append(nbytes)
                costs.append([record_id, estimate(nbytes, r)])
        needed = sum(line_bytes) + 80
        total = 80
        for k, nbytes in enumerate(line_bytes, 1):
            total += nbytes
            if estimate(total, r) > room:
                break
            fit, fit_bytes = k, total
    return {"needed": estimate(needed, r), "room": room, "cap_key": cap_key, "costs": costs, "fit": fit,
            "fit_tokens": estimate(fit_bytes, r)}


def over_room_text(predicate, fit):
    """P2-fix D (Codex event-3d2e9b0d, addition 1): the over-room refusal names the room and its cap key, the
    fitting prefix, per-ID costs (at most COST_LIST_MAX) and that the rewrite must come before routine_rearm."""
    shown = ", ".join("%s %d" % (ident, cost) for ident, cost in fit["costs"][:COST_LIST_MAX])
    more = len(fit["costs"]) - COST_LIST_MAX
    if more > 0:
        shown += ", +%d more" % more
    return ("%s is over its room: about %d est. tokens rendered, %d left (%s). In your order the first %d IDs fit "
            "(about %d); costs: %s. The old view stays active and nothing was saved. Write it again BEFORE "
            "routine_rearm: routine_rearm closes the dream window."
            % (predicate, fit["needed"], fit["room"], fit["cap_key"], fit["fit"], fit["fit_tokens"], shown))


def returned_ids(name, value):
    """P2 D2 (Codex Q4/Q9): the IDs a lookup returned, in result order, capped. memory_search → memory IDs (a query
    that is a full memory ID counts like any hit); project_memory_search/get → pm- record IDs. Never values."""
    if name == "memory_search":
        prefix, key = "memory-", "memory_ids"
    elif name in ("project_memory_search", "project_memory_get"):
        prefix, key = "pm-", "record_ids"
    else:
        return None
    found = []

    def walk(node, depth):
        if len(found) >= RETURNED_IDS_MAX or depth > 6:
            return
        if isinstance(node, dict):
            ident = node.get("id")
            if isinstance(ident, str) and ident.startswith(prefix) and ident not in found:
                found.append(ident)
            for child in node.values():
                if isinstance(child, (dict, list)):
                    walk(child, depth + 1)
        elif isinstance(node, list):
            for child in node:
                walk(child, depth + 1)

    walk(value, 0)
    return {key: found[:RETURNED_IDS_MAX]}


def task_use(store, days=TASK_USE_DAYS, max_runs=TASK_USE_MAX_RUNS, now=None):
    """Per ID, the number of distinct non-dream runs whose receipts returned it, over the newest ``max_runs``
    receipt files of the last ``days`` days. A dream run (it re-armed the dream routine or wrote a dream view) is
    left out, and so is anything only displayed in a snapshot. Belief, untested: a hit is not proof of help."""
    import os
    import time
    from . import routines
    folder = store.home / "runs"
    if not folder.is_dir():
        return {}
    cutoff = (now if now is not None else time.time()) - days * 86400
    files = []
    for entry in os.scandir(str(folder)):
        if entry.name.endswith(".mcp.jsonl"):
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime >= cutoff:
                files.append((mtime, entry.path))
    files.sort(reverse=True)
    dream_ids = {w["id"] for w in store._routines() if w["routine"]["kind"] == "dream"}
    counts = {}
    for _mtime, path in files[:max_runs]:
        ids, dream = set(), False
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    args = rec.get("arguments") if isinstance(rec.get("arguments"), dict) else {}
                    if rec.get("tool") == "routine_rearm" and args.get("id") in dream_ids:
                        dream = True
                    if rec.get("tool") == "memory_put" and args.get("predicate") in routines.DREAM_VIEWS:
                        dream = True
                    got = rec.get("returned_ids")
                    if rec.get("success") and isinstance(got, dict):
                        for key in ("memory_ids", "record_ids"):
                            if isinstance(got.get(key), list):
                                ids.update(i for i in got[key] if isinstance(i, str))
        except OSError:
            continue
        if dream:
            continue
        for ident in ids:
            counts[ident] = counts.get(ident, 0) + 1
    return counts


PROJECT_DIGESTS_LISTED = 5  # #164 P3 D5: status lists the newest 5 digests + project_digests_total


def view_rows(db):
    """#164 P3 D5 (P2 flag i): only the active dream-view rows, by a SQL filter, oldest first (no full scan and no
    per-row parse of every memory)."""
    from . import routines
    marks = ",".join("?" for _ in routines.DREAM_VIEWS)
    rows = db.execute("SELECT data FROM memories WHERE json_extract(data,'$.predicate') IN (%s) AND "
                      "json_extract(data,'$.superseded_by') IS NULL ORDER BY rowid" % marks,
                      tuple(routines.DREAM_VIEWS)).fetchall()
    return [json.loads(row[0]) for row in rows]


def memory_lookup(db):
    """A by-ID memory reader for views_from (primary key, at most SELECTION_MAX_IDS calls)."""
    def find(memory_id):
        row = db.execute("SELECT data FROM memories WHERE id=?", (memory_id,)).fetchone()
        return json.loads(row[0]) if row else None
    return find


def views_status(store):
    """P2 D5: the dream views for status.json, IDs and counts only. P3 D5: view rows by SQL filter, selected IDs
    by primary key."""
    return views_from(view_rows(store.db), memory_lookup(store.db))


def views_from(memories, find=None):
    """P2 D5 over memory records (doctor reads the database directly): the active dream views with their time, ID
    count, stale (gone) and replaced (superseded since the selection) counts. ``find`` (P3 D5) looks a selected ID
    up by primary key; without it, ``memories`` must hold every memory. The digest list is the newest
    PROJECT_DIGESTS_LISTED, with project_digests_total."""
    from . import routines
    if find is None:
        by_id = {m.get("id"): m for m in memories}
        find = by_id.get
    out = {"working_context": None, "long_term_selection": None, "project_digests": []}
    for memory in memories:
        predicate = memory.get("predicate")
        if predicate not in routines.DREAM_VIEWS or memory.get("superseded_by"):
            continue
        if predicate == routines.WORKING_CONTEXT:
            out["working_context"] = {"id": memory["id"], "at": memory.get("created_at")}
            continue
        state = _views_state()
        ids = _view_ids(memory, state)
        row = {"id": memory["id"], "at": memory.get("created_at"), "n": len(ids), "error": bool(state["errors"])}
        if predicate == routines.LONG_TERM_SELECTION:
            stale = replaced = 0
            for memory_id in ids:
                found = find(memory_id)
                if found is None:
                    stale += 1
                elif found.get("superseded_by"):
                    replaced += 1
            row["stale"], row["replaced"] = stale, replaced
            out["long_term_selection"] = row
        else:
            row["project"] = memory.get("subject")
            out["project_digests"].append(row)
    out["project_digests_total"] = len(out["project_digests"])
    out["project_digests"] = out["project_digests"][-PROJECT_DIGESTS_LISTED:][::-1]  # newest first
    return out


CONSOLIDATION_STALE_HOURS = 48  # Codex flag c: doctor warns when an armed dream has not consolidated for 48 h


def consolidation_from(works):
    """P2 D5: the newest consolidation = the dream routine's last re-arm, which every dream makes, a no-change one
    included (so a quiet home never warns). Returns {armed, run, at, current, covered_through, omissions} or None
    when the home has no dream routine."""
    for work in works:
        routine = work.get("routine")
        if not isinstance(routine, dict) or routine.get("kind") != "dream":
            continue
        current = routine.get("current") if isinstance(routine.get("current"), dict) else None
        coverage = routine.get("coverage") if isinstance(routine.get("coverage"), dict) else {}
        return {"armed": work.get("status") not in ("done", "cancelled"),
                "run": routine.get("rearmed_by_run"), "at": routine.get("last_rearmed_at"),
                "current": ({"from": current.get("from"), "through": current.get("through"),
                             "omissions": len(current.get("omissions") or [])} if current else None),
                "covered_through": routine.get("covered_through"),
                "omissions": len(coverage.get("omissions") or []),
                # P2-fix d3: what the last dream run actually saved (store fact next to its review text).
                "views_written": (routine.get("last_review") or {}).get("views")}
    return None


def views_problems(views, consolidation, now):
    """P2 D5 doctor rule, exactly: only while a dream routine is armed, warn when (1) its last consolidation (the
    dream's re-arm) is older than CONSOLIDATION_STALE_HOURS or missing, or (2) a selection view names a gone ID
    (stale) or is malformed (error). A replaced ID is not a problem: it renders as its replacement."""
    from datetime import datetime, timezone
    problems = []
    if not consolidation or not consolidation.get("armed"):
        return problems
    at = consolidation.get("at")
    if not at:
        problems.append("the dream has not consolidated yet")
    else:
        try:
            moment = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
            hours = (now - moment).total_seconds() / 3600.0
        except ValueError:
            hours = None
        if hours is None or hours > CONSOLIDATION_STALE_HOURS:
            problems.append("the last consolidation (dream re-arm) was %s, over %d h ago"
                            % (at, CONSOLIDATION_STALE_HOURS))
    rows = ([views.get("long_term_selection")] if views.get("long_term_selection") else []) + \
        list(views.get("project_digests") or [])
    for row in rows:
        if row.get("error"):
            problems.append("view %s is malformed; the layer shows the default fill" % row["id"])
        elif row.get("stale"):
            problems.append("view %s names %d memories that no longer exist" % (row["id"], row["stale"]))
    return problems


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


def section(config, accounting, cuts, refit=None):
    """The `context_budget` snapshot section (enforce only). ``refit`` (a second pass happened): {from_est, caps}."""
    out = {"mode": config["mode"], "method": accounting["method"], "R": accounting["R"],
           "layers": {name: {k: v for k, v in layer.items() if k != "bytes"}
                      for name, layer in accounting["layers"].items()},
           "total": {k: v for k, v in accounting["total"].items() if k != "bytes"}}
    if refit:
        out["refit"] = {"from_est": refit["from_est"], "caps": dict(refit["caps"])}
    out.update({"cuts": grouped(cuts),
                "full_snapshot": {"continue_with": "employee_context", "args": {"section": "<key>"}},
                "problems": list(config["problems"])})
    return out


def _enforced(view, config, cuts, render, refit=None):
    """Add the context_budget section to an enforce view and account it as rendered (the section counts itself)."""
    view["context_budget"] = None  # placeholder so its own size is counted below
    view_bytes = len(render(view).encode("utf-8"))
    view_acc = account(view, config, rendered_bytes=view_bytes)
    view["context_budget"] = section(config, view_acc, cuts, refit)
    view_bytes = len(render(view).encode("utf-8"))
    return view, account(view, config, rendered_bytes=view_bytes)


def prepare(store, context, render):
    """Apply the home's mode to a finished session snapshot. ``render(ctx) -> str`` is the executor's own renderer.

    Returns (context_for_model, record) where record is what the run keeps (None when off)."""
    config = load(store.home)
    if config["mode"] == "off":
        return context, None
    full_bytes = len(render(context).encode("utf-8"))
    full_acc = account(context, config, rendered_bytes=full_bytes)
    demand, fit, refit = {}, {}, None
    try:
        view, cuts = layered(store, context, config, demand, fit)
        if config["mode"] == "enforce":
            view, view_acc = _enforced(view, config, cuts, render)
            lowered = refit_caps(config["caps"], view_acc)
            if lowered is not None:  # #164 total refit: one rebuild, then the result stands (over or not)
                refit = {"from_est": view_acc["total"]["est_tokens"], "caps": lowered}
                second = dict(config, caps=dict(config["caps"], **lowered), refit=lowered)
                view, cuts = layered(store, context, second, {}, {})
                view, view_acc = _enforced(view, config, cuts, render, refit)
        else:
            view_bytes = len(render(view).encode("utf-8"))
            view_acc = account(view, config, rendered_bytes=view_bytes)
        layered_error = None
    except Exception as exc:  # noqa: BLE001 - enforce falls back to the full snapshot, never blocks a session
        view, cuts, view_acc, layered_error = None, [], None, type(exc).__name__
    record = {"mode": config["mode"], "method": METHOD, "R": config["R"],
              "shown": "layered" if config["mode"] == "enforce" and view is not None else "full",
              "full": full_acc, "layered": view_acc, "cuts": len(cuts), "problems": list(config["problems"])}
    if refit and view is not None:  # countable over runs.context_budget: how often the second pass fires
        record.update(refit=True, refit_from=refit["from_est"], refit_caps=refit["caps"])
    if demand:
        record["demand"] = demand  # #164 P3 D1: uncut need per memory layer, [est, cap], numbers only
    if fit:
        record["events_fit"] = fit  # #164 P3-fix D3: {inputs, cut, head_bytes, at_floor}
    reason = overflow_reason(view_acc, fit)
    if reason:
        record["overflow_reason"] = reason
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
    if isinstance(record.get("events_fit"), dict):
        out["events_fit"] = {key: record["events_fit"].get(key) for key in ("inputs", "cut", "head_bytes", "at_floor")}
        if isinstance(record["events_fit"].get("heads"), dict):
            out["events_fit"]["heads"] = dict(record["events_fit"]["heads"])  # #170 Q3
    if isinstance(record.get("overflow_reason"), str):
        out["overflow_reason"] = record["overflow_reason"][:200]  # #164 P3-fix D3: plain words, no IDs
    demand = record.get("demand") if isinstance(record.get("demand"), dict) else {}
    working = demand.get("working")
    if isinstance(working, list) and len(working) == 2 and working[1]:
        out["working_demand_ratio"] = round(working[0] / float(working[1]), 3)  # #164 P3 D1
    first = record.get("first_call")
    if isinstance(first, dict):
        out["first_call_tokens"] = sum(v for v in first.values() if isinstance(v, int) and not isinstance(v, bool))
    return out


LAYERS_INPUT_BYTES = 2048  # Codex flag b: the dream's `layers` input is bounded; it is part of routines_due (routines)


def dream_layers(store):
    """P2 D4: what the dream needs to refresh the layers, at most LAYERS_INPUT_BYTES serialized: the newest
    accounting per memory layer, the current views (IDs and counts), the most used IDs (D2) and how many memories
    were written since the working context."""
    out = {}
    latest = store.context_budget_latest()
    record = latest.get("record") if isinstance(latest, dict) else None
    acc = (record or {}).get("layered") if isinstance(record, dict) else None
    if isinstance(acc, dict) and isinstance(acc.get("layers"), dict):
        out["accounting"] = {"run": latest.get("run"), "mode": record.get("mode"),
                             "layers": {name: [layer.get("est_tokens"), layer.get("cap")]
                                        for name, layer in acc["layers"].items()
                                        if name in MEMORY_KEYS or name == "memory"}}
    else:
        out["accounting"] = None
    out["views"] = views_status(store)
    # P2-fix D: the room each selection view has, so the dream sizes its pick before writing.
    out["selection_room"] = {name: value[0] for name, value in selection_rooms(load(store.home)).items()}
    working = store._working_context()
    since = working.get("created_at") if working else None
    dream_from = store.since_dream_from()  # #164 P3 A1: never later than the previous dream's re-arm
    if dream_from and (since is None or dream_from < since):
        since = dream_from
    out["since_dream"] = sum(1 for m in store._all("memories") if not m.get("superseded_by") and not _is_view(m)
                             and (since is None or str(m.get("created_at", "")) > since))
    use = task_use(store)
    top = sorted(use.items(), key=lambda kv: (-kv[1], kv[0]))[:30]
    out["task_use"] = [[ident, count] for ident, count in top]
    out["note"] = "task_use = distinct non-dream runs whose lookups returned the ID (14 d); a hit is not proof of help"
    while _size(out) > LAYERS_INPUT_BYTES and out["task_use"]:
        out["task_use"].pop()
        out["task_use_cut"] = True
    if _size(out) > LAYERS_INPUT_BYTES:
        out["views"]["project_digests"] = out["views"]["project_digests"][:3]
    return out


# ---------------------------------------------------------------------------------------------------------------
# #164 P3: the working layer's demand after a session (from the fresh store) and the compact routine's input.

def since_items(store, since_at):
    """Active, non-view memories written after ``since_at`` (all when None), newest first, minus the dream's
    current long_term_selection (those render in long_term, as in layered)."""
    from . import routines
    me = store.identity()["id"]
    selected = set()
    view = store.dream_view(routines.LONG_TERM_SELECTION, me)
    if view is not None:
        selected = set(_view_ids(view, _views_state()))
    out = []
    for memory in _active_newest(store):
        if since_at is not None and str(memory.get("created_at", "")) <= since_at:
            break
        if _is_view(memory) or memory["id"] in selected:
            continue
        out.append(memory)
    return out


def working_demand(store, config):
    """[est, cap] of the working layer, uncut: the working_context + every since-dream memory, sized as layered
    renders them. Returns (est, cap, since_items)."""
    working = store._working_context()
    since_at = working.get("created_at") if working else None
    items = since_items(store, since_at)
    nbytes = _size(working) + _size({"since": since_at, "memories": [], "more": 0})
    nbytes += sum(_size(_memory_full(m)) + 4 for m in items)
    return estimate(nbytes, config["R"]), config["caps"]["working"], items


def compact_input(store, config):
    """A2: the compact routine's bounded input (<= compaction.INPUT_BYTES): demand against cap, the since-dream
    count, and every since-dream ID with a short predicate that fits, newest first, plus how many more."""
    from . import compaction
    est, cap, items = working_demand(store, config)
    working = store._working_context()
    out = {"demand": est, "cap": cap, "ratio": round(est / float(cap), 3) if cap else None,
           "working_context": working["id"] if working else None,
           "since": working.get("created_at") if working else None, "since_count": len(items),
           "ids": [], "more": 0,
           "read_with": {"tool": "memory_search", "args": {"since": (working or {}).get("created_at")
                                                          or "1970-01-01T00:00:00Z", "limit": 50}}}
    for n, memory in enumerate(items):
        line = [memory["id"], _clip(" ".join(str(memory.get("predicate", "")).split()), compaction.PREDICATE_CHARS)]
        out["ids"].append(line)
        if _size(out) > compaction.INPUT_BYTES:
            out["ids"].pop()
            out["more"] = len(items) - n
            break
    return out
