"""#392: the owner fixes a health state from Desk (docs/answer-desk.md, "Fix buttons").

The service decides which fixes a health state gets; Desk only draws them. ``offered`` lists them for a team row.
``contract`` runs in the pinned child process (desk_contract): "prepare" says what a click would do now, "run" does
it. Both look at the home again, so a click on an old light changes nothing.
"""
import json
import math
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import authority, chat_history, install, lookout, service
from .engine import limit_today, read_limit_override, utc_day, write_limit_override

LABELS = {"restart": "Restart", "raise_limit": "Raise today’s limit"}
REASONS = {"restart": "%s isn’t running", "raise_limit": "%s has reached today’s limit"}
START_WAIT = 8.0  # the app gives one request 15 seconds


class Refusal(Exception):
    """Nothing was changed. ``code``: changed (the state is no longer the one shown), busy or failed."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


def _job(home, employee):
    """The installed launch agent that runs this home, or None (a worker started by hand has none)."""
    home = Path(home).resolve()
    published = (lookout._json(home / "runtime.state.json") or {}).get("label")
    for label in (published, install.worker_label({"id": employee})):
        try:
            install._check_prefix(service._label(label), install.WORKER_PREFIX)
            path = service._agents_directory(None) / (label + ".plist")
            argv = service._managed_plist(path)["ProgramArguments"]
            if Path(argv[argv.index("--home") + 1]).resolve() == home:
                return path
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            continue
    return None


def _limits(home):
    """(standing, today's) limit in USD, by the worker's own rule. 0 means none."""
    effective = (lookout._json(Path(home) / "runtime.state.json") or {}).get("effective")
    standing = effective.get("daily_limit") if isinstance(effective, dict) else None
    if type(standing) not in (int, float) or not 0 <= standing < math.inf:
        raise ValueError("no published limit")
    return float(standing), limit_today(home, standing) or 0.0


def offered(home, employee, name, health, status):
    """What Desk may show beside this light, and why. The light itself can be hidden by a question."""
    action = None
    if health == "down" and _job(home, employee):
        action = "restart"
    elif health == "limit":
        pause = status["session"]["paused"]
        # The light can lag a raise or midnight UTC by a moment. Don't offer a second raise meanwhile.
        if pause.get("day") == utc_day() and 0 < _limits(home)[1] <= pause["cost_usd"]:
            action = "raise_limit"
    return [dict(action=action, label=LABELS[action], text=REASONS[action] % name)] if action else []


def _usd(value):
    return "$%d" % value if value == int(value) else "$%.2f" % value


def _health(home, employee):
    from . import desk_feed
    now = datetime.now(timezone.utc)
    return desk_feed._health(home, employee, lookout.liveness(home, lookout.UnknownAgents(), now), now, {})


def _alive(home):
    return lookout.liveness(home, lookout.UnknownAgents())["service"]["worker_alive"]


def _session_alive(store):
    """A session's processes can outlive its worker. Each one names its run on the command line."""
    runs = [r["id"] for r in store.run_list(10) if r.get("status") == "running"]
    if not runs:
        return False
    out = subprocess.run(["/bin/ps", "-axww", "-o", "command="], capture_output=True, text=True,
                         errors="replace", timeout=10, check=True).stdout
    return any(run in out for run in runs)


def _check_restart(store, name):
    home = store.home
    path = _job(home, store.identity()["id"])
    if _health(home, store.identity()["id"]) != "down" or path is None:
        raise Refusal("changed", "%s’s status has changed, so nothing was restarted." % name)
    if store.worker_hold() is not None or _session_alive(store):
        raise Refusal("busy", "%s is still finishing some work, so nothing was restarted. Try again when it’s done."
                      % name)
    return path


def _plan_raise(store, name):
    """(day, limit now, new limit, standing limit, spent). Adds half the usual limit to what is already spent."""
    standing, limit = _limits(store.home)
    day = utc_day()
    spent = store.usage(day=day, days=1)["today"]["cost_usd"]
    if not limit or spent < limit:
        raise Refusal("changed", "%s is no longer at the daily limit, so nothing was changed." % name)
    return day, limit, float(math.ceil(spent + (standing or limit) / 2)), standing, spent


def _click(store, nonce):
    """What the log has about this click, newest last. A repeat of a click that acted must not say nothing happened."""
    return [json.loads(r["data"]) for r in store.db.execute(
        "SELECT data FROM audit WHERE action='desk.fix' AND record_id=? ORDER BY seq", (nonce,))]


def _seen(day, limit, new):
    return "%s %r %r" % (day, limit, new)


def prepare(store, action):
    name = store.identity()["name"]
    if action == "restart":
        _check_restart(store, name)
        return dict(title="Restart %s?" % name, confirm="Restart", seen="",
                    text="%s isn’t running. This starts %s again, and waiting messages get picked up." % (name, name))
    day, limit, new, standing, spent = _plan_raise(store, name)
    midnight = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
    after = "goes back to %s" % _usd(standing) if standing else "ends"
    return dict(title="Raise %s’s limit for today?" % name, confirm="Raise to %s" % _usd(new),
                seen=_seen(day, limit, new),
                text="Today’s limit is %s, and about $%.2f is used. This raises it to %s for today only. It %s at %s."
                     % (_usd(limit), spent, _usd(new), after, midnight.astimezone().strftime("%I:%M %p").lstrip("0")))


def _raise(store, human, nonce, seen):
    name, home = store.identity()["name"], store.home
    day, limit, new = seen.split(" ")
    limit, new = float(limit), float(new)
    row = dict(action="raise_limit", by=human, day=day, from_usd=limit, to_usd=new)

    def done():  # this same click already went through and only its reply was lost
        last = read_limit_override(home)
        if last.get("desk_request") == nonce and last.get("date") == utc_day() and last["limit_usd"] == new:
            return dict(receipt="done", text="%s’s limit is %s for today." % (name, _usd(new)))
        if any(r["stage"] == "outcome" for r in _click(store, nonce)):
            return dict(receipt="done", text="This raised %s’s limit to %s. The limit has changed again since then."
                                             % (name, _usd(new)))

    stale = Refusal("changed", "%s’s limit has changed since you looked, so nothing was changed." % name)
    if not done():
        try:
            now = _plan_raise(store, name)
            if (day, limit) != now[:2] or new <= now[4]:
                raise stale
            authority.require("limit.raise", target_home=home, what="limit raise %s today %s" % (new, home),
                              extra=dict(usd=new, duration="today", by=human, via="desk"))
            store.audit_note("desk.fix", nonce, dict(row, stage="requested"))
            with store._tx():  # one click at a time
                if not done():
                    if limit_today(home, _limits(home)[0]) != limit:
                        raise stale
                    store._audit("desk.fix", nonce, dict(row, stage="outcome", outcome="confirmed"))
                    write_limit_override(home, date=day, limit_usd=new, set_by=human, desk_request=nonce)
        except Refusal:
            if not done():  # the first try can finish while this one looks
                raise
    return done()


def _restart(store, human, nonce):
    name, home = store.identity()["name"], store.home
    if _alive(home):  # it came back by itself, or this is the same click again
        return dict(receipt="done", text="%s is running." % name)
    path = refusal = error = None
    try:
        path = _check_restart(store, name)
    except Refusal as exc:
        refusal = exc
    # Read after the check: a worker this click started has no clear status until it is up.
    before = _click(store, nonce)
    if before:
        error = before[-1].get("outcome") == "failed"
    elif refusal:
        raise refusal
    else:
        row = dict(action="restart", by=human, label=path.stem)
        authority.require("worker.manage", target_home=home, what="worker restart %s" % home,
                          extra=dict(op="restart", by=human, via="desk"))
        store.audit_note("desk.fix", nonce, dict(row, stage="requested"))
        try:
            # Never `kickstart -k`: if the worker came back a moment ago, this leaves it and its session alone.
            install.start_if_needed(path)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            error = type(exc).__name__
    deadline = time.monotonic() + (0 if error else START_WAIT)
    while not (alive := _alive(home)) and time.monotonic() < deadline:
        time.sleep(0.25)
    outcome = "confirmed" if alive else "failed" if error else "uncertain"
    if not before:
        store.audit_note("desk.fix", nonce, dict(row, stage="outcome", outcome=outcome, error=error))
    if outcome == "failed":
        raise Refusal("failed", "This Mac couldn’t start %s." % name)
    if outcome == "uncertain":
        return dict(receipt="unconfirmed", text="%s was told to start but isn’t running yet. Check the status in a "
                                                "minute." % name)
    return dict(receipt="done", text="%s is running again." % name)


def contract(store, key, human, request, *, binding):
    """One step for the paired owner. The caller has checked the pin, the employee and the slot key."""
    chat_history._grant(store, key, human, store.identity()["id"], binding)
    action, step = request["action"], request["step"]
    if action not in LABELS:
        raise ValueError("Unknown fix.")
    try:
        if step == "prepare":
            return prepare(store, action)
        if step != "run":
            raise ValueError("Unknown step.")
        if action == "restart":
            return _restart(store, human, request["nonce"])
        return _raise(store, human, request["nonce"], request["seen"])
    except Refusal as exc:
        return dict(error=dict(code=exc.code, text=str(exc)))
