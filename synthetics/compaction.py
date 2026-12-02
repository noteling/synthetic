"""#164 P3: overflow compaction of the working layer, with hysteresis (docs/prompt-context.md).

The working layer (the dream's working_context + every memory written since it) is the only memory layer a mid-day
rewrite can shrink. After each finished session the store measures its demand (uncut est. tokens) against
caps.working and decides here whether a dormant `compact` routine fires. Pure helpers only: no database access.

Rules (Codex P3 P0 GO, event-c40a28fa; operator keys under context_budget.compaction):
- fire when armed, demand >= high x cap, at least cooldown_hours since the last compaction or dream re-arm,
  fewer than max_per_day compactions this UTC day (the dream is not counted), the dream is not due within
  DREAM_GUARD_HOURS, and the home is in enforce mode with a seeded compact routine;
- in measure (or with no compact routine) the same decision is only recorded as would_fire, with its UTC hour;
- firing disarms; a later check at or below low x cap, or a dream re-arm, arms again;
- a compaction that leaves demand above low is ineffective: disarmed until the next dream re-arm, one plain line.
"""
from __future__ import annotations

import math
from datetime import timedelta

DEFAULTS = {"high": 0.90, "low": 0.65, "cooldown_hours": 4, "max_per_day": 2}
BOUNDS = {"high": (0.5, 0.99), "cooldown_hours": (1, 24), "max_per_day": (0, 6)}
DREAM_GUARD_HOURS = 2
STATE_KEY = "compaction_state"
INPUT_BYTES = 2048  # A2: the compact routine's input in routines_due is bounded
PREDICATE_CHARS = 80


def parse(raw, problems):
    """``raw`` = context_budget.compaction (or None). Lenient like the caps: a bad value -> its default + a line."""
    out = dict(DEFAULTS)
    if raw is None:
        return out
    if not isinstance(raw, dict):
        problems.append("context_budget.compaction must be an object; defaults used")
        return out
    for name in sorted(set(raw) - set(DEFAULTS)):
        problems.append("context_budget.compaction.%s is not a known setting; ignored" % name)

    def number(value):
        return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value))

    if "high" in raw:
        low_b, high_b = BOUNDS["high"]
        if number(raw["high"]) and low_b <= raw["high"] <= high_b:
            out["high"] = float(raw["high"])
        else:
            problems.append("context_budget.compaction.high must be a number from %s to %s; %s used"
                            % (low_b, high_b, DEFAULTS["high"]))
    if "low" in raw:
        if number(raw["low"]) and 0.2 <= raw["low"] < out["high"]:
            out["low"] = float(raw["low"])
        else:
            problems.append("context_budget.compaction.low must be a number from 0.2 to below high (%s); %s used"
                            % (out["high"], DEFAULTS["low"]))
    if out["low"] >= out["high"]:
        out["low"] = DEFAULTS["low"] if DEFAULTS["low"] < out["high"] else round(out["high"] - 0.1, 2)
    for name in ("cooldown_hours", "max_per_day"):
        if name in raw:
            value = raw[name]
            low_b, high_b = BOUNDS[name]
            if isinstance(value, int) and not isinstance(value, bool) and low_b <= value <= high_b:
                out[name] = value
            else:
                problems.append("context_budget.compaction.%s must be a whole number from %d to %d; %d used"
                                % (name, low_b, high_b, DEFAULTS[name]))
    return out


def fresh_state():
    return {"armed": True, "last_at": None, "last_run": None, "day": None, "count_today": 0,
            "would_fire_today": 0, "would_fire_hours": {}, "would_last_at": None, "last_check": None, "ineffective": None,
            "pending": None}


def _day(moment):
    return moment.strftime("%Y-%m-%d")


def roll_day(state, moment):
    """A new UTC day resets the day's counters (count and would_fire with their hours)."""
    if state.get("day") != _day(moment):
        state.update(day=_day(moment), count_today=0, would_fire_today=0, would_fire_hours={})
    return state


def decide(state, *, now, demand, cap, settings, enforce, routine_ready, routine_open, dream_rearmed_at,
           dream_wake_at, parse_time):
    """One check after a finished, non-compaction, non-dream session. Mutates and returns ``state`` and the action:
    "fire", "would_fire" or None. ``routine_ready``: the compact routine is already fired or quarantined (never
    stacked); ``routine_open``: a seeded compact routine exists."""
    roll_day(state, now)
    ratio = (demand / float(cap)) if cap else 0.0
    state["last_check"] = {"at": _iso(now), "demand": demand, "cap": cap, "ratio": round(ratio, 3)}
    if state.get("ineffective") and dream_rearmed_at and state["ineffective"].get("at", "") < dream_rearmed_at:
        state["ineffective"] = None  # the nightly dream re-armed since; the trigger may work again
        state["armed"] = True
    if not state.get("ineffective") and ratio <= settings["low"]:
        state["armed"] = True
    if not state.get("armed") or state.get("ineffective") or ratio < settings["high"]:
        return state, None
    since = [t for t in (state.get("last_at"), state.get("would_last_at"), dream_rearmed_at) if t]
    if since and now - parse_time(max(since)) < timedelta(hours=settings["cooldown_hours"]):
        return state, None
    if dream_wake_at and parse_time(dream_wake_at) - now <= timedelta(hours=DREAM_GUARD_HOURS):
        return state, None
    if routine_ready:
        return state, None
    if not enforce or not routine_open or state["count_today"] >= settings["max_per_day"]:
        state["would_fire_today"] = state.get("would_fire_today", 0) + 1
        hours = state.setdefault("would_fire_hours", {})
        hour = now.strftime("%H")
        hours[hour] = hours.get(hour, 0) + 1
        # A measure home never compacts, so demand stays high: the cooldown (not disarming) spaces the records,
        # which then count how often an enforce home would have fired (and past max_per_day, how often it couldn't).
        state["would_last_at"] = _iso(now)
        return state, "would_fire"
    state.update(armed=False, last_at=_iso(now), count_today=state["count_today"] + 1)
    return state, "fire"


def after_compaction(state, *, now, demand, cap, settings):
    """The check right after a compaction run: demand_after; above low -> ineffective until the next dream."""
    ratio = (demand / float(cap)) if cap else 0.0
    state["last_check"] = {"at": _iso(now), "demand": demand, "cap": cap, "ratio": round(ratio, 3)}
    if ratio > settings["low"]:
        state["ineffective"] = {"at": _iso(now), "before": (state.get("pending") or {}).get("ratio"),
                                "after": round(ratio, 3)}
        state["armed"] = False
    else:
        state["ineffective"] = None
        state["armed"] = True
    return state


def ineffective_line(state):
    """A3: plain words, no IDs: demand after the compaction against its cap, and until when it is off."""
    bad = state.get("ineffective") if isinstance(state, dict) else None
    if not bad:
        return None
    before = bad.get("before")
    if isinstance(before, (int, float)):
        return ("compaction left working at %.2f of cap (was %.2f); off until tonight's dream"
                % (bad.get("after") or 0.0, before))
    return "compaction left working at %.2f of cap; off until tonight's dream" % (bad.get("after") or 0.0)


def status(state):
    """status.json context_budget.compaction: numbers and flags only."""
    if not isinstance(state, dict):
        return None
    return {"armed": bool(state.get("armed")), "count_today": state.get("count_today", 0),
            "would_fire_today": state.get("would_fire_today", 0),
            "would_fire_hours": dict(state.get("would_fire_hours") or {}), "day": state.get("day"),
            "last_at": state.get("last_at"), "last_ratio": (state.get("last_check") or {}).get("ratio"),
            "ineffective": bool(state.get("ineffective")), "ineffective_line": ineffective_line(state)}


def _iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
