"""Cost visibility V1 + S2 (plan r0, Codex GO 12-12 event-94868cf3): why one home's usage grew, and what to change.

`synthetics usage` only. The session snapshot never carries this (Store.context calls Store.usage, not this).
Pure functions over the run records, the home's works and its humans.json, so they can be tested without a worker.

Rulings: r2 cost by work counts only the work that woke the run (attribution "woke", else the waking event's work);
the rest is "not tied to one work", shown as a number. r3 the last 7 UTC days against the 7 before; with under 14
days of runs the comparison is labelled "partial week" and has no % change. r4 repeated wakes are advice that names
the action the user can take. Unknown costs (Codex, or a run with no cost) are counted, never treated as zero.
"""

from datetime import datetime, timedelta, timezone

from . import capture, routines
from .store import _known_cost, _run_tokens_valid, event_level, run_executor_of

WEEK_DAYS = 7
TOP_WORKS = 3
# S2 triggers. A trigger fires only on this week's numbers; each suggestion carries the number that fired it.
IDLE_ROUTINE_RUNS = 24        # one day's worth of hourly reviews in a week
REPEATED_WAKE_RUNS = 20       # wakes from one colleague in a week
OVERSIZED_MIN_RUNS = 10       # enough runs to call a share
OVERSIZED_SHARE = 0.5         # most wakes over the snapshot cap

# What woke a run, in the order a run with several inputs is credited (the first that matches wins).
WAKERS = ("person", "colleague", "job", "routine", "scheduled", "source", "work", "other")
LABELS = {
    "person": "a person (a message from a human, or relayed for one)",
    "colleague": "a colleague (a message from another employee)",
    "job": "a job finishing",
    "routine": "routine",
    "scheduled": "scheduled work coming due",
    "source": "a watched document changing",
    "work": "work (recorded when no message or scheduled event started the run)",
    "other": "something else (no waking message, job or due work)",
}


def _day(value):
    return str(value or "")[:10]


def _event_waker(event, cfg, works):
    """(waker, routine kind or None) for one input event."""
    kind = event.get("kind")
    if kind in ("message", "answer"):
        role = capture.role_of(event, "in", cfg)  # a board post is never human (role_of M27 C2): a colleague
        return ("person" if role in ("human", "secretary") else "colleague"), None
    if kind == "job_exit":
        return "job", None
    if kind in ("work_due", "reminder"):
        work = works.get(event.get("work_id")) or {}
        if routines.is_routine(work):
            return "routine", (work.get("routine") or {}).get("kind") or "?"
        return "scheduled", None
    if kind == "source_update":
        return "source", None
    return "other", None


def _inputs(run):
    """The events the run started with: what inbox_take added later didn't wake it."""
    taken = {t.get("event") for t in run.get("taken") or [] if isinstance(t, dict)}
    return [e for e in run.get("events") or [] if isinstance(e, dict) and (not taken or e.get("id") not in taken)]


def run_waker(run, cfg, works):
    """The one waker a run's cost is credited to, so the shares add up to the whole."""
    found = [_event_waker(e, cfg, works) for e in _inputs(run)
             if event_level(e) != "background" or run.get("woke_by") == "background"]
    if not found:
        return ("work" if run.get("woke_by") == "work" else "other"), None
    return min(found, key=lambda pair: WAKERS.index(pair[0]))


def run_work(run):
    """r2: the work that woke the run, or None ("not tied to one work")."""
    how = (run.get("attribution") or {}).get("how")
    if isinstance(how, dict):
        for work_id in run.get("work_ids") or list(how):
            if "woke" in (how.get(work_id) or ()):
                return work_id
        return None
    for event in _inputs(run):
        if event.get("kind") in ("job_exit", "work_due", "reminder") and event.get("work_id"):
            return event["work_id"]
        ref = event.get("work_ref")
        if isinstance(ref, dict) and ref.get("valid") and ref.get("found") and ref.get("id"):
            return ref["id"]
    return None


def _sender(run):
    for event in _inputs(run):
        # Even when the background deadline started the session, the sender
        # already followed the advice we would give them.
        if event.get("kind") in ("message", "answer") and event_level(event) != "background":
            return event.get("sender")
    return None


def _first_call_tokens(run):
    first = (run.get("context_budget") or {}).get("first_call")
    if not isinstance(first, dict):
        return None
    values = [first.get(k) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
    if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in values):
        return None
    return sum(values)


def _over_cap(run):
    total = (((run.get("context_budget") or {}).get("layered") or {}).get("total") or {})
    over = total.get("over")
    return over if isinstance(over, bool) else None


def _biggest_over_layer(run):
    layers = (((run.get("context_budget") or {}).get("layered") or {}).get("layers") or {})
    best = None
    for name, layer in layers.items() if isinstance(layers, dict) else ():
        if not isinstance(layer, dict):
            continue
        est, cap = layer.get("est_tokens"), layer.get("cap")
        if not (isinstance(est, int) and isinstance(cap, int)) or est <= cap:
            continue
        if best is None or est - cap > best[1] - best[2]:
            best = (name, est, cap)
    return best


class _Sum:
    def __init__(self):
        self.runs = 0
        self.cost = 0.0
        self.unknown = 0

    def add(self, run):
        self.runs += 1
        cost = _known_cost(run.get("cost"))
        if cost is None:
            self.unknown += 1
        else:
            self.cost += cost

    def view(self, total=None):
        out = {"runs": self.runs, "cost_usd": round(self.cost, 6), "unknown_cost_runs": self.unknown}
        if total is not None:
            out["share"] = round(self.cost / total, 3) if total > 0 else None
        return out


def _pct(now, before):
    if before <= 0:
        return None
    return round(100.0 * (now - before) / before, 1)


def why(runs, works, cfg, *, home, today=None):
    """V1 why block + S2 suggestions for one home. runs: run records; works: {id: work view}; cfg: parsed humans."""
    if today is None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    anchor = datetime.strptime(today, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    week_start = (anchor - timedelta(days=WEEK_DAYS - 1)).strftime("%Y-%m-%d")
    last_start = (anchor - timedelta(days=2 * WEEK_DAYS - 1)).strftime("%Y-%m-%d")
    this, last = [], []
    first_day = None
    for run in runs:
        day = _day(run.get("started_at") or run.get("created_at"))
        if not day:
            continue
        first_day = day if first_day is None or day < first_day else first_day
        if run.get("status") == "running" or day > today:
            continue
        if day >= week_start:
            this.append(run)
        elif day >= last_start:
            last.append(run)
    partial = first_day is None or first_day > last_start

    total_now, total_before = _Sum(), _Sum()
    tokens, previous = {}, {}
    measured, prior_measured = {}, {}
    for records, total, counts, coverage in ((this, total_now, tokens, measured),
                                             (last, total_before, previous, prior_measured)):
        for run in records:
            total.add(run)
            if _run_tokens_valid(run.get("tokens")):
                for name, count in run["tokens"].items():
                    counts[name] = counts.get(name, 0) + count
                    coverage[name] = coverage.get(name, 0) + 1
    known = total_now.cost

    by_waker, by_work, untied, by_sender = {}, {}, _Sum(), {}
    load = {"load_tokens": 0, "total_tokens": 0, "runs_measured": 0, "runs_unknown": 0}
    over_runs = over_known = 0
    biggest = None
    for run in sorted(this, key=lambda r: str(r.get("started_at") or "")):
        waker, kind = run_waker(run, cfg, works)
        key = "routine:%s" % kind if waker == "routine" else waker
        by_waker.setdefault(key, _Sum()).add(run)
        if waker == "colleague":
            sender = _sender(run)
            if sender:
                by_sender.setdefault(sender, _Sum()).add(run)
        work_id = run_work(run)
        (by_work.setdefault(work_id, _Sum()) if work_id else untied).add(run)
        first = _first_call_tokens(run)
        run_tokens = run.get("tokens")
        if run_executor_of(run) == "claude" and first is not None and _run_tokens_valid(run_tokens):
            load["runs_measured"] += 1
            load["load_tokens"] += first
            load["total_tokens"] += sum(run_tokens.values())
        else:
            load["runs_unknown"] += 1
        over = _over_cap(run)
        if over is not None:
            over_known += 1
            if over:
                over_runs += 1
                biggest = _biggest_over_layer(run) or biggest
    load["load_share"] = (round(load["load_tokens"] / load["total_tokens"], 3) if load["total_tokens"] else None)

    def waker_order(key):
        return (-by_waker[key].cost, -by_waker[key].runs, key)

    wakers = []
    for key in sorted(by_waker, key=waker_order):
        base, _, kind = key.partition(":")
        label = "routine: %s" % kind if base == "routine" else LABELS[base]
        wakers.append(dict(by_waker[key].view(known), waker=key, label=label))
    ranked = sorted(by_work.items(), key=lambda item: (-item[1].cost, -item[1].runs, item[0]))
    top = [dict(total.view(known), work_id=work_id, title=(works.get(work_id) or {}).get("title"))
           for work_id, total in ranked[:TOP_WORKS]]
    rest = _Sum()
    for _, total in ranked[TOP_WORKS:]:
        rest.runs += total.runs
        rest.cost += total.cost
        rest.unknown += total.unknown

    week = {"from": week_start, "to": today, "partial_week": partial, **total_now.view(), "tokens": tokens,
            "token_runs": measured,
            "last_week": dict(total_before.view(), tokens=previous, token_runs=prior_measured, **{"from": last_start}),
            "change_pct": None if partial else _pct(total_now.cost, total_before.cost)}
    view = {"week": week, "woke_by": wakers, "top_works": top, "other_works": rest.view(known),
            "not_tied_to_one_work": untied.view(known), "loading": load}
    view["suggestions"] = suggestions(by_waker, by_sender, works, this, over_runs, over_known, biggest, home=home)
    view["text"] = _text(view)
    return view


def suggestions(by_waker, by_sender, works, this, over_runs, over_known, biggest, *, home):
    out = []
    routine_works = [w for w in works.values() if routines.is_routine(w) and w.get("status") in ("ready", "waiting")]
    for kind in routines.IDLE_SKIP_KINDS:
        total = by_waker.get("routine:%s" % kind)
        if total is None or total.runs < IDLE_ROUTINE_RUNS:
            continue
        on = any((w.get("routine") or {}).get("kind") == kind and (w.get("routine") or {}).get("idle_skip") is True
                 for w in routine_works)
        if on:
            continue
        out.append({"id": "idle_routine", "kind": "fix",
                    "evidence": "%d %s runs this week, %s" % (total.runs, kind, _cost(total.view())),
                    "says": "Let the %s skip a due time when nothing changed since its last review." % kind,
                    "command": "synthetics --home %s routine idle-skip %s on" % (home, kind)})
    latest = max(this, key=lambda r: str(r.get("started_at") or ""), default=None)
    mode = ((latest or {}).get("context_budget") or {}).get("mode")
    compact = any((w.get("routine") or {}).get("kind") == "compact" for w in routine_works)
    if latest is not None and (mode != "enforce" or not compact):
        missing = []
        if mode != "enforce":
            missing.append("context budget is %s, not enforce" % (mode or "unset"))
        if not compact:
            missing.append("no compact routine")
        out.append({"id": "cost_defaults", "kind": "fix", "evidence": "; ".join(missing),
                    "says": "Turn on the cost-saving defaults (a dry run lists every change first).",
                    "command": "synthetics --home %s upgrade cost-defaults" % home})
    for sender, total in sorted(by_sender.items(), key=lambda item: (-item[1].runs, item[0])):
        if total.runs < REPEATED_WAKE_RUNS:
            continue
        out.append({"id": "repeated_wakes", "kind": "advice",
                    "evidence": "%d wakes from %s this week, %s" % (total.runs, sender, _cost(total.view())),
                    "says": "Ask %s to send receipts and status notes as background, so they don't start a session."
                            % sender, "command": None})
    if over_known >= OVERSIZED_MIN_RUNS and over_runs / over_known >= OVERSIZED_SHARE:
        layer = ("; the %s layer is the furthest over its cap (%d est. tokens, cap %d)" % biggest) if biggest else ""
        out.append({"id": "oversized_load", "kind": "advice",
                    "evidence": "%d of %d wakes over the snapshot cap%s" % (over_runs, over_known, layer),
                    "says": "Each wake loads more than its budget; trim what that layer carries"
                            + (" (%s)" % biggest[0] if biggest else "") + ".", "command": None})
    return out


def _cost(row):
    missing = row["unknown_cost_runs"]
    if missing and missing == row["runs"]:
        return "cost unknown"
    amount = "$%.2f" % row["cost_usd"]
    if missing:
        return "%s known (%d of %d runs unmeasured)" % (amount, missing, row["runs"])
    return amount


def _text(view):
    week = view["week"]
    previous = week["last_week"]

    def share(item):
        if week["unknown_cost_runs"] or item.get("share") is None:
            return ""
        return " (%d%%)" % round(100 * item["share"])

    head = "Last 7 days (%s to %s): %s over %d runs." % (week["from"], week["to"], _cost(week), week["runs"])
    if week["partial_week"]:
        head += " Partial week: under 14 days of runs, so no comparison."
    elif week["unknown_cost_runs"] or previous["unknown_cost_runs"]:
        head += " The 7 days before: %s. Incomplete cost data, so no comparison." % _cost(previous)
    elif week["change_pct"] is None:
        head += " The 7 days before cost nothing known."
    else:
        head += " The 7 days before: %s (%+.1f%%)." % (_cost(previous), week["change_pct"])
    lines = [head]
    for item in view["woke_by"][:4]:
        lines.append("Woken by %s: %d runs, %s%s." % (item["label"], item["runs"], _cost(item), share(item)))
    for item in view["top_works"]:
        lines.append("Work %s: %d runs, %s." % (item["title"] or item["work_id"], item["runs"],
                                               _cost(item)))
    untied = view["not_tied_to_one_work"]
    if untied["runs"]:
        lines.append("Not tied to one work: %d runs, %s%s." % (untied["runs"], _cost(untied), share(untied)))
    for label, period in (("this week", week), ("previous week", previous)):
        if not period["runs"]:
            continue
        counters = [
            f"{name} {count:,} ({period['token_runs'][name]}/{period['runs']} runs)"
            for name, count in sorted(period["tokens"].items())
        ]
        lines.append("Tokens %s: %s." % (label, ", ".join(counters) or "not measured"))
    load = view["loading"]
    if load["load_share"] is not None:
        lines.append("Loading (each run's first call, which reads the snapshot): %d%% of tokens over %d measured runs." % (
            round(100 * load["load_share"]), load["runs_measured"]))
    for item in view["suggestions"]:
        lines.append("%s: %s %s%s" % ("Suggestion" if item["kind"] == "fix" else "Advice", item["says"],
                                      "(%s)" % item["evidence"],
                                      (" Run: %s" % item["command"]) if item["command"] else ""))
    return lines
