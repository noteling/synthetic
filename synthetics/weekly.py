"""Owner's local weekly estimate. Opt-in warnings, never admission control."""
import fcntl
import hashlib
import uuid
import json
import os
import re
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import capture
from .store import RUN_TOKEN_NAMES, _run_tokens_valid

UTC = timezone.utc
WEEK = timedelta(days=7)
DAYS = "mon tue wed thu fri sat sun".split()
EXECUTORS = ("claude", "codex", "configured:claude-cli", "configured:codex-cli")
KEYS = set("version scope executor window unit allowance warn_pct trim_pct action notify".split())


def now():
    return datetime.now(UTC)


def local_zone():
    if os.environ.get("TZ"):
        return zone(os.environ["TZ"])
    with open("/etc/localtime", "rb") as f:
        return ZoneInfo.from_file(f)


def zone(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_+./-]{1,100}", name):
        raise ValueError("Expected an IANA time zone")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, OSError, ValueError):
        raise ValueError("Unavailable time zone") from None


def require(condition, message):
    if not condition:
        raise ValueError(message)


def validate(p):
    require(isinstance(p, dict), "Expected a weekly policy object")
    tokens = p.get("unit") == "tokens"
    require(set(p) == (KEYS | {"token_fields"} if tokens else KEYS), "Unexpected or missing weekly setting")
    require(type(p["version"]) is int and p["version"] == 1 and p["scope"] == "home", "Expected version 1, home scope")
    executor = p["executor"]
    require(executor in EXECUTORS or (not tokens and executor == "all"), "Choose a supported executor")
    require(p["action"] in ("notify", "trim_optional"), "Unknown action")
    require(isinstance(p["notify"], str) and p["notify"].strip(), "Expected an owner address")
    require(p["unit"] in ("tokens", "sessions", "usd_equivalent"), "Unknown unit")
    if tokens:
        fields = p["token_fields"]
        require(isinstance(fields, list) and fields and all(k in RUN_TOKEN_NAMES for k in fields)
                and len(fields) == len(set(fields)), "Expected distinct token fields")
        if "codex" in executor:
            require("cache_write" not in fields and not {"input", "cached_input"} <= set(fields)
                    and not {"output", "reasoning_output"} <= set(fields), "Unsupported or overlapping Codex fields")
        else:
            require("reasoning_output" not in fields, "Unsupported Claude field")
    for k in ("allowance", "warn_pct", "trim_pct"):
        v = p[k]
        require(type(v) in (int, float, Decimal) and Decimal(str(v)).is_finite() and v > 0, "Expected positive numbers")
        number = Decimal(str(v))
        require(abs(number.adjusted()) <= 308 and len(number.as_tuple().digits) <= 100, "Number out of range")
    require(p["unit"] == "usd_equivalent" or type(p["allowance"]) is int, "Expected an integer allowance")
    require(p["warn_pct"] < p["trim_pct"] < 100, "Expected increasing percentages below 100")
    w = p["window"]
    if w != {"kind": "rolling7d"}:
        require(isinstance(w, dict) and set(w) == {"kind", "weekday", "time", "zone"} and w["kind"] == "fixed"
                and w["weekday"] in DAYS and isinstance(w["time"], str)
                and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", w["time"]), "Invalid fixed week")
        zone(w["zone"])


def boundary(day, clock, tz):
    # First occurrence on overlap; walk forward over a gap (including a skipped date).
    h, m = map(int, clock.split(":"))
    wall = datetime(day.year, day.month, day.day, h, m)
    while True:
        instant = wall.replace(tzinfo=tz, fold=0).astimezone(UTC)
        if instant.astimezone(tz).replace(tzinfo=None) == wall:
            return instant
        wall += timedelta(minutes=1)


def window(at, w):
    if w and w["kind"] == "rolling7d":
        return at - WEEK, None, UTC
    tz = zone(w["zone"]) if w else local_zone()
    weekday, clock = (DAYS.index(w["weekday"]), w["time"]) if w else (0, "00:00")
    day = at.astimezone(tz).date()
    day -= timedelta(days=(day.weekday() - weekday) % 7)
    if boundary(day, clock, tz) > at:
        day -= WEEK
    return boundary(day, clock, tz), boundary(day + WEEK, clock, tz), tz


def identity(row):
    name = row.get("executor")
    if name == "configured":
        config = row.get("executor_config")
        name = "configured:" + str(config.get("adapter")) if isinstance(config, dict) else None
    return name if name in EXECUTORS else None


def reading(row, unit, fields):
    if unit == "sessions":
        return 1
    if row.get("status") == "running":
        return None
    if unit == "usd_equivalent":
        value = row.get("cost")
        if type(value) in (int, float):
            cost = Decimal(str(value))
            if cost.is_finite() and cost >= 0:
                return cost
    else:
        counts = row.get("tokens")
        if _run_tokens_valid(counts) and all(k in counts for k in fields):
            return sum(counts[k] for k in fields)
    return None


def measure(rows, unit, fields=()):
    known = [reading(row, unit, fields) for row in rows]
    missing = known.count(None)
    value = sum(x for x in known if x is not None) if missing < len(rows) or not rows else None
    return dict(value=value, unknown=missing if unit == "sessions" else
                missing - sum(r.get("status") == "running" for r in rows))


def level(value, policy):
    if value is not None:
        for name, pct in (("limit", 100), ("trim", policy["trim_pct"]), ("warn", policy["warn_pct"])):
            if value * 100 >= Decimal(str(policy["allowance"])) * Decimal(str(pct)):
                return name
    return None


def compute(runs, at, policy=None):
    at = at.astimezone(UTC)
    start, end, tz = window(at, policy and policy["window"])
    executor = policy["executor"] if policy else "all"
    report = dict(start=start, next=end, at=at, tz=tz, earliest=None, invalid_time=0, estimated=0,
                  unclassified=0, excluded=0)
    seen, rows = set(), []
    for row in runs:
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        raw = row.get("started_at") or row.get("created_at")
        try:
            stamp = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
            if stamp.tzinfo is not None and stamp > at:
                report["future"] = min(report.get("future", stamp), stamp)
            if stamp.tzinfo is None or stamp > at:
                raise ValueError
            stamp = stamp.astimezone(UTC)
        except (ValueError, TypeError, AttributeError, OverflowError):
            report["invalid_time"] += 1
            continue
        report["earliest"] = min(report["earliest"] or stamp, stamp)
        if stamp < start or (end is None and stamp == start):
            continue
        if not row.get("started_at"):
            report["estimated"] += 1
        name = identity(row)
        if name is None:
            report["unclassified"] += 1
        if executor != "all" and name != executor:
            if name is not None:
                report["excluded"] += 1
            continue
        rows.append(row)
        if end is None:
            report["next"] = min(report["next"] or stamp + WEEK, stamp + WEEK)
    report.update(sessions=len(rows), running=sum(r.get("status") == "running" for r in rows))
    with localcontext() as ctx:
        ctx.prec = 800  # span of finite binary64 costs, including subnormals
        report["usd"] = measure(rows, "usd_equivalent")
        report["tokens"] = {k: measure(rows, "tokens", [k]) for k in RUN_TOKEN_NAMES}
        if policy:
            report.update(measure(rows, policy["unit"], policy.get("token_fields")))
            report["level"] = level(report["value"], policy)
    return report


def total(metric, pending):
    value, unknown = metric["value"], metric["unknown"]
    if value is None:
        return "unknown (%d unmeasured)" % unknown if unknown else "pending"
    if pending and not unknown:
        return "at least %s" % value
    if unknown:
        return "at least %s + %d unmeasured" % (value, unknown)
    return str(value)


_LEVEL_TEXT = ("", "Usage is getting high", "Usage is high", "Weekly allowance reached")


def remaining(r, p):
    if r["value"] is None or r["estimated"]:
        return None
    with localcontext() as ctx:
        ctx.prec = 800
        cap = p["allowance"]
        if isinstance(cap, float):
            cap = Decimal(str(cap))
        return cap - r["value"]


def partial(r, p):
    return bool(incomplete(r, p) or not r["earliest"] or r["earliest"] > r["start"])


def difference(r, p):
    amount = remaining(r, p)
    if amount is None:
        return "Remaining unknown."
    unit = "USD equivalent" if p["unit"] == "usd_equivalent" else p["unit"]
    magnitude = amount.copy_abs() if isinstance(amount, Decimal) else abs(amount)
    if magnitude == 1 and unit.endswith("s"):
        unit = unit[:-1]
    if amount < 0:
        return "Over by %s%s %s." % ("at least " if partial(r, p) else "", magnitude, unit)
    return "%s%s %s remaining." % ("At most " if partial(r, p) else "", magnitude, unit)


def render(name, r, policy):
    def date(t):
        return t.astimezone(r["tz"]).isoformat(sep=" ") if t else "none"

    rolling = policy and policy["window"]["kind"] == "rolling7d"
    lines = ["%s — local estimate for this employee, not the provider's balance." % name,
             "%s %s through %s" % ("After" if rolling else "From", date(r["start"]), date(r["at"])),
             "%s: %s" % ("Next session expires" if rolling else "Week resets", date(r["next"])),
             "%d sessions (%d still running); USD equivalent: %s" %
             (r["sessions"], r["running"], total(r["usd"], r["running"]))]
    for key, metric in r["tokens"].items():
        if metric["value"] is not None and r["sessions"]:
            lines.append("%s tokens: %s" % (key.replace("_", " ").capitalize(), total(metric, r["running"])))
    lines.append("First retained session: %s. Estimated starts: %d. Invalid or future times omitted: %d." %
                 (date(r["earliest"]), r["estimated"], r["invalid_time"]))
    lines.append("Other executors excluded: %d. Unknown executor: %d." % (r["excluded"], r["unclassified"]))
    if r["invalid_time"] or r["estimated"] or not r["earliest"] or r["earliest"] > r["start"]:
        lines.append("History may be incomplete for this week.")
    if policy:
        unit = policy["unit"].replace("_", " ")
        if unit == "tokens":
            unit += " (" + " + ".join(k.replace("_", " ") for k in policy["token_fields"]) + ")"
        executor = policy["executor"].replace("configured:", "configured ").replace("-cli", "")
        lines.append("%s — %s: %s; allowance %s." %
                     (executor, unit, total(r, r["running"] if unit != "sessions" else 0), policy["allowance"]))
        lines.append(difference(r, policy))
        if r["value"] is None or r["unknown"] or (r["unclassified"] and policy["executor"] != "all"):
            lines.append("Coverage incomplete. Thresholds use measured sessions only.")
        names = {"warn": _LEVEL_TEXT[1], "trim": _LEVEL_TEXT[2], "limit": _LEVEL_TEXT[3]}
        if r["level"]:
            lines.append("%s." % names[r["level"]])
        lines.append("Warning at %s%%; upper threshold at %s%%." %
                     (policy["warn_pct"], policy["trim_pct"]))
    return "\n".join(lines)


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("Duplicate weekly setting")
    return dict(pairs)


def load(store, path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise
    except OSError:
        raise ValueError("Cannot open weekly policy") from None
    with os.fdopen(fd, "rb") as f:
        require(stat.S_ISREG(os.fstat(fd).st_mode), "Expected regular weekly policy file")
        raw = f.read(16385)
    require(len(raw) <= 16384, "Weekly policy too large")
    try:
        p = json.loads(raw.decode("utf8"), object_pairs_hook=unique, parse_float=Decimal)
    except (RecursionError, ArithmeticError, ValueError):
        raise ValueError("Invalid weekly policy JSON") from None
    validate(p)
    require(capture.default_human(store) == p["notify"] and store.routed_by(p["notify"]),
            "Expected a routed default human")
    return p, raw


def _state(store):
    if not store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='weekly_state'").fetchone():
        return {}
    return store._find("weekly_state", "local") or {}


def _save_state(store, state):
    store.db.execute("CREATE TABLE IF NOT EXISTS weekly_state (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
    store.db.execute("INSERT OR REPLACE INTO weekly_state VALUES ('local', ?)", (json.dumps(state),))


def change(store, source, enable=False, pace=False):
    path = store.home / "weekly.json"
    if source is not None:
        policy, raw = load(store, source)
    if pace:
        require(source and enable and policy["action"] == "trim_optional",
                "Pacing requires trim_optional and --enable-notices")
    # Serialize installers across the two commits. A crash at any point
    # after disarming and before the audit commits must leave notices off.
    with open(store.home / ".weekly.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with store._tx():
            state = _state(store)
            previous = state.pop("enabled", None)
            state.pop("pace", None)
            state.pop("trigger", None)
            if previous:
                if previous in state.get("history", {}):
                    state["history"][previous]["seen"] = now().timestamp()
                _save_state(store, state)
                store._audit("weekly.disable", "weekly", {})
        if source is None:
            path.unlink(missing_ok=True)
            store.audit_note("weekly.clear", "weekly", {})
            return "Weekly policy cleared."
        with tempfile.NamedTemporaryFile(dir=store.home, delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                tmp.write(raw)
                tmp.flush()
                os.fsync(tmp.fileno())
                temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)
        digest = hashlib.sha256(raw).hexdigest()
        with store._tx():
            store._audit("weekly.install", "weekly", {"sha256": digest})
            if enable:
                state["enabled"] = digest
                if pace:
                    state["pace"] = digest
                    store._audit("weekly.pacing", "weekly", {"sha256": digest})
                _save_state(store, state)
                store._audit("weekly.enable", "weekly", {"sha256": digest})
                return "Weekly estimate installed. Owner warnings on; work keeps going." + (
                    " Optional pacing armed for the next confirmed high warning." if pace else "")
    return "Weekly estimate installed. No notices or work changes."


def notice_status(store, digest, policy, data):
    state = _state(store)
    line = "Owner warnings: %s." % ("on" if state.get("enabled") == digest else "off")
    if state.get("pace") == digest == state.get("enabled"):
        reason = _pacing_blocker(store, state, policy, data["at"], lambda: data)
        status = "inactive: " + reason if reason else "eligible now"
        line += " Optional pacing armed, %s (reinstall without --enable-pacing to disable)." % status
    last = state.get("history", {}).get(digest, {}).get("last")
    if last:
        row = store._find("messages", last)
        status = store.delivery_summary(row) if row else "unknown"
        line += " Last warning: %s." % {"pending": "queued", "delivered": "delivery confirmed"}.get(status, status)
    return line


def report(store, preview=None, explicit=False):
    policy, diagnostic = None, ""
    if preview is not None:
        policy, _ = load(store, preview)
    else:
        try:
            policy, raw = load(store, store.home / "weekly.json")
        except FileNotFoundError:
            if not explicit:
                return None
        except (ValueError, OSError, ArithmeticError, RecursionError):
            diagnostic = "Weekly policy invalid or unavailable; showing the local week instead.\n"
    data = compute(store._all("runs"), now(), policy)
    text = diagnostic + render(store.identity()["name"], data, policy)
    if preview is not None:
        return text + "\nPreview only: no notices or work changes."
    if policy:
        text += "\n" + notice_status(store, hashlib.sha256(raw).hexdigest(), policy, data)
    return text


def incomplete(r, p):
    return (r["unknown"] or r["invalid_time"] or r["estimated"]
            or (p["executor"] != "all" and r["unclassified"])
            or (p["unit"] != "sessions" and r["running"]))


def compact(number):
    return str(number) if len(str(number)) <= 12 else format(Decimal(number), ".4g")


def notice(name, r, p, rank, pace=False):
    rolling = p["window"]["kind"] == "rolling7d"
    when = r["next"].astimezone(r["tz"]).strftime("%b %d %Y %H:%M %Z")
    advice = ("work keeps going. After delivery while reliably high, batch optional FYIs "
              "and defer discretionary research. Already skippable unchanged checks may "
              "run a full review every 8 ticks; mandatory reviews stay unchanged." if pace else
              "warning only; work keeps going.\n"
              "Try fewer unchanged idle checks, batch FYIs and defer optional background research.")
    return ("%s: about %s of %s %s %s. %s%s.\n%s %s; %s" %
            (" ".join(name.split())[:60], compact(r["value"]), compact(p["allowance"]),
             "USD equivalent" if p["unit"] == "usd_equivalent" else p["unit"],
             "in the last 168 hours" if rolling else "this week", _LEVEL_TEXT[rank],
             "; estimate may be low" if incomplete(r, p) or r["earliest"] > r["start"] else "",
             "Next session expires" if rolling else "Resets", when, advice))


def crossing(record, r, p):
    rank = (None, "warn", "trim", "limit").index(r["level"])
    if p["window"]["kind"] == "fixed":
        start = r["start"].isoformat()
        if start < record.get("week", ""):
            return 0  # clock moved back into a retired week
        if start != record.get("week"):
            record.update(week=start, high=0)
    elif r["value"] is not None and not incomplete(r, p):
        with localcontext() as ctx:
            ctx.prec = 800
            floor = max(0, Decimal(str(p["warn_pct"])) - 5)
            if r["value"] * 100 <= Decimal(str(p["allowance"])) * floor and record.get("high"):
                record.update(high=0, episode=record.get("episode", 0) + 1)
    if rank <= record.get("high", 0):
        return 0
    record["high"] = rank
    return rank


def _route(store, target):
    routes = store.routed_by(target)
    if not routes or len(routes) != 1:
        return None
    channel = store._find("channels", routes[0])
    return [routes[0], channel["registered_at"]]


def pacing_active(store, at=None, runs=None):
    """A fresh decision, never a persisted permission to skip a check."""
    try:
        state = _state(store)
        trigger = state.get("trigger")
        digest = state.get("enabled")
        if not trigger or not digest or state.get("pace") != digest:
            return False
        p, raw = load(store, store.home / "weekly.json")
        if hashlib.sha256(raw).hexdigest() != digest or p["action"] != "trim_optional":
            return False
        at = at or now()
        return _pacing_blocker(store, state, p, at, lambda: compute(
            projection(store) if runs is None else runs, at, p)) is None
    except Exception:  # Missing or unreadable evidence must never prevent work.
        return False


def _pacing_blocker(store, state, p, at, reading):
    """After consent, return the first unmet requirement. Keep the worker scan lazy."""
    try:
        trigger = state.get("trigger")
        if not trigger:
            return "needs a new high or allowance warning"
        record = state["history"][state["enabled"]]
        route = _route(store, p["notify"])
        if not route or trigger["route"] != route:
            return "warning route changed or unavailable"
        if record["last"] != trigger["id"] or record["measured"] > at.timestamp():
            return "warning not current"
        row = store._find("messages", trigger["id"])
        states = row.get("channel_states", {})
        if (row["to"] != p["notify"] or row.get("cancelled") or set(states) != {route[0]}
                or states[route[0]]["state"] != "delivered" or not states[route[0]].get("receipt")):
            return "delivery not confirmed for pacing"
        r = reading()
        if p["window"]["kind"] == "fixed" and record["week"] != r["start"].isoformat():
            return "needs a warning this week"
        if incomplete(r, p) or not r["earliest"] or r["earliest"] > r["start"]:
            return "incomplete usage history"
        if r["level"] not in ("trim", "limit"):
            return "usage below the high threshold"
        return None
    except Exception:
        return "cannot verify pacing requirements"


def evaluate(store, at, runs):
    digest = _state(store).get("enabled")
    if not digest:
        return None
    path = store.home / "weekly.json"
    policy, raw = load(store, path)
    if hashlib.sha256(raw).hexdigest() != digest:
        return None
    r = compute(runs, at, policy)
    with store._tx():
        state = _state(store)
        if state.get("enabled") != digest or load(store, path)[1] != raw:
            return None
        history = state.setdefault("history", {})
        for key, old in list(history.items()):
            if key != digest and old["seen"] < (at - timedelta(days=15)).timestamp():
                del history[key]
        record = history.setdefault(digest, {})
        record["seen"] = at.timestamp()
        record["measured"] = max(record.get("measured", at.timestamp()), at.timestamp())
        rank = crossing(record, r, policy)
        if rank or not record.get("high"):
            state.pop("trigger", None)
        if rank:
            pace = rank >= 2 and state.get("pace") == digest
            body = notice(store.identity()["name"], r, policy, rank, pace)
            message = store._send(policy["notify"], body, None, "weekly:" + uuid.uuid4().hex, False,
                                  project="", level="normal" if rank == 3 else "background", in_tx=True)
            record["last"] = message["id"]
            if pace:
                state["trigger"] = dict(id=message["id"], route=_route(store, policy["notify"]))
        _save_state(store, state)
    return min((t for t in (r["next"], r.get("future")) if t), default=None)


def projection(store):
    # Multi-path extraction preserves JSON booleans and nested token maps.
    keys = ("started_at", "created_at", "status", "executor", "executor_config", "tokens", "cost")
    paths = ", ".join("'$.%s'" % k for k in keys)
    for key, data in store.db.execute("SELECT id, json_extract(data, %s) FROM runs" % paths):
        yield dict(zip(keys, json.loads(data)), id=key)


class Warnings:
    """Per worker. Only this worker can start/finish sessions in this home."""

    revision = checked = due = retry = None

    def invalidate(self):
        self.revision = None

    def poll(self, store, update):
        try:
            at = now()
            if self.retry and self.checked <= at < self.retry:
                return
            self.retry = None
            try:
                info = (store.home / "weekly.json").lstat()
            except FileNotFoundError:
                self.invalidate()
                return
            rev = (info.st_ino, info.st_ctime_ns, info.st_mtime_ns, _state(store).get("enabled"))
            if rev == self.revision and self.checked <= at and (not self.due or at < self.due):
                self.checked = at
                return
            self.checked = at
            self.due = evaluate(store, at, projection(store)) if rev[-1] else None
            self.revision = rev
        except Exception as error:  # diagnostic only; never gate work
            self.invalidate()
            try:
                self.checked = now()
                self.retry = self.checked + timedelta(minutes=1)
                update({"type": "weekly_failed", "error": type(error).__name__})
            except Exception:
                pass
