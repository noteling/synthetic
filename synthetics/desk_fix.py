"""#392: the owner fixes a health state from Desk (docs/answer-desk.md, "Fix buttons").

The service decides which fixes a health state gets; Desk only draws them. ``offered`` lists them for a team row.
``contract`` runs in the pinned child process (desk_contract): "prepare" says what a click would do now, "run" does
it. Both look at the home again, so a click on an old light changes nothing.
"""
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import authority, chat_history, install, lookout, postern, service, sharedstatus
from .desk_approve import QUOTES, _plain
from .engine import (FAILURE_SCAN, FAILURE_WINDOW, failure_streak, limit_today, read_limit_override, utc_day,
                     write_limit_override)
from .sqlro import connect_ro

LABELS = {"restart": "Restart", "raise_limit": "Raise today’s limit", "start_adapter": "Start connection",
          "try_again": "Resume"}  # the app has its own "Try again", which repeats a click whose reply was lost
REASONS = {"restart": "%s isn’t running", "raise_limit": "%s has reached today’s limit",
           "start_adapter": "%s’s message connection isn’t running",
           "try_again": "%s is paused after failed sessions"}
START_WAIT = 8.0  # the app gives one request 15 seconds
STEADY = 2.0  # an adapter that crashes at once also has a process for a moment
LOOK_WAIT = 2.0
QUOTE_MAX = 200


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


def _single(argv, option):
    """The value of ``--option VALUE`` given exactly once. argparse also takes ``--option=VALUE`` and shortened
    names, and the last one wins, so any second spelling makes it uncertain: None."""
    flags = [arg.split("=", 1)[0] for arg in argv]
    given = [arg for arg, flag in zip(argv, flags) if len(flag) > 2 and option.startswith(flag)]
    return argv[argv.index(option) + 1] if given == [option] else None


def _only_home(configuration):
    """The one home this installed adapter serves, or None when that isn't certain."""
    argv = configuration["ProgramArguments"]
    if ("postern", "run") in zip(argv, argv[1:]):  # its homes are in its config file, whatever else argv says
        config = _single(argv, "--config")
        if config is None:
            return None
        path = Path(configuration["WorkingDirectory"]) / Path(config).expanduser()
        if not stat.S_ISREG(path.stat().st_mode):
            return None
        homes = postern.load_config(path)["homes"]
        return Path(homes[0]).resolve() if len(homes) == 1 else None
    home = _single(argv, "--home")
    return None if home is None else Path(home).expanduser().resolve()


def _adapters(home):
    """{label: plist} of the com.synthetics.adapter.* launch agents installed for this home alone."""
    home, found = Path(home).resolve(), {}
    try:
        paths = sorted(service._agents_directory(None).glob(install.ADAPTER_PREFIX + "*.plist"))
    except OSError:
        return found
    for path in paths:
        try:
            if _only_home(service._managed_plist(path)) == home:
                found[path.stem] = path
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError):
            continue
    return found


def _adapter_job(label, asked=None):
    """(state, pid) from macOS. "stopped" only when it clearly says not loaded or not running; a job waiting to be
    started again after a crash is "unknown". ``asked`` is shared by one read of the team: after one look that
    hangs, the others don't wait as well."""
    asked = {} if asked is None else asked
    if asked.get("hung"):
        return "unknown", None
    try:
        check = subprocess.run(["/bin/launchctl", "print", "gui/%s/%s" % (os.getuid(), label)],
                               capture_output=True, text=True, errors="replace", timeout=LOOK_WAIT)
    except subprocess.TimeoutExpired:
        asked["hung"] = True
        return "unknown", None
    except (OSError, subprocess.SubprocessError):
        return "unknown", None
    if check.returncode == 113:  # launchd's "could not find service"
        return "stopped", None
    if check.returncode == 0:
        pid = re.search(r"^\s*pid = ([1-9][0-9]*)\s*$", check.stdout, re.M)
        if pid:
            return "running", int(pid.group(1))
        if re.search(r"^\s*state = not running\s*$", check.stdout, re.M):
            return "stopped", None
    return "unknown", None


def _stopped_adapter(home, asked=None):
    return next((label for label in _adapters(home) if _adapter_job(label, asked)[0] == "stopped"), None)


def _stop(home, db):
    """The newest run of the failures that keep this employee stopped, or None. The worker reads the same two things:
    the runs when it starts, and the owner's answer to them at every poll."""
    runs = [json.loads(r[0]) for r in db.execute("SELECT data FROM runs ORDER BY rowid DESC LIMIT ?", (FAILURE_SCAN,))]
    streak = failure_streak(runs)
    if streak is None or read_limit_override(home).get("resume_after_run") == streak:
        return None
    return next(r for r in runs if r["id"] == streak)


def _paused_for(status):
    """The run that a running worker says it is paused for, or None. Only failed sessions, never another pause."""
    pause = status["session"].get("paused") or {}
    return pause.get("run_id") if pause.get("reason") == "recent_failures" else None


def _can_resume(home, status):
    """The worker reads the owner's answer at its next poll, so its own word can be a moment old: look at the runs too."""
    run = _paused_for(status)
    if run is None:
        return False
    try:
        db = connect_ro(Path(home) / "state.sqlite3")
        try:
            return (_stop(home, db) or {}).get("id") == run
        finally:
            db.close()
    except sqlite3.Error:
        return False


def offered(home, employee, name, health, status, asked=None):
    """What Desk may show beside this light, and why. The light itself can be hidden by a question."""
    action = None
    if health == "down" and _job(home, employee):
        action = "restart"
    elif health == "limit":
        pause = status["session"]["paused"]
        # The light can lag a raise or midnight UTC by a moment. Don't offer a second raise meanwhile.
        if pause.get("day") == utc_day() and 0 < _limits(home)[1] <= pause["cost_usd"]:
            action = "raise_limit"
    elif health == "paused" and _can_resume(home, status):
        action = "try_again"
    actions = [action] if action else []
    if health != "retired" and _stopped_adapter(home, asked):
        actions.append("start_adapter")
    return [dict(action=a, label=LABELS[a], text=REASONS[a] % name) for a in actions]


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
    gone = install.gone_python(path)
    if gone:
        raise Refusal("failed", "%s can’t start, because the Python it uses is no longer on this Mac: %s. Install that "
                                "Python again. If %s doesn’t start by itself then, choose Restart again."
                      % (name, gone, name))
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


def _why_stopped(name, run):
    said = QUOTES.sub("'", _plain(str(run.get("error") or "")))
    if len(said) > QUOTE_MAX:
        said = said[:QUOTE_MAX - 1].rstrip() + "…"
    return "%s stopped because the last %d sessions failed or were cut off.%s" % (
        name, FAILURE_WINDOW, " The last one said: “%s”" % said if said else "")


def _check_paused(store, name):
    """The stop a running worker is paused for."""
    home = store.home
    stop = _stop(home, store.db)
    status = sharedstatus.read(home) or {}
    if (stop is None or _health(home, store.identity()["id"]) != "paused"
            or _paused_for(status) != stop["id"]):
        raise Refusal("changed", "%s’s status has changed, so nothing was changed." % name)
    return stop


def prepare(store, action):
    name = store.identity()["name"]
    again = "If sessions keep failing, %s stops again." % name
    if action == "restart":
        _check_restart(store, name)
        stop = _stop(store.home, store.db)
        if stop:
            return dict(title="Restart %s?" % name, confirm="Restart", seen=stop["id"],
                        text="%s\n\nThis starts %s again, and waiting messages get picked up. %s"
                             % (_why_stopped(name, stop), name, again))
        return dict(title="Restart %s?" % name, confirm="Restart", seen="",
                    text="%s isn’t running. This starts %s again, and waiting messages get picked up." % (name, name))
    if action == "try_again":
        stop = _check_paused(store, name)
        return dict(title="Let %s try again?" % name, confirm="Resume", seen=stop["id"],
                    text="%s\n\nWaiting messages then get picked up. %s" % (_why_stopped(name, stop), again))
    if action == "start_adapter":
        label = None
        if _health(store.home, store.identity()["id"]) != "retired":
            label = _stopped_adapter(store.home)
        if label is None:
            raise _adapter_changed(name)
        return dict(title="Start %s’s message connection?" % name, confirm="Start connection", seen=label,
                    text="It isn’t running, so no messages go through it. Someone may have stopped it on purpose. "
                         "Messages still waiting, even old ones, may be sent once it runs. "
                         "Starting it doesn’t touch %s or any work in progress. On this Mac it’s called %s."
                         % (name, label))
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


def _cleared(home, seen):
    return bool(seen) and read_limit_override(home).get("resume_after_run") == seen


def _clear(store, human, nonce, seen, row):
    """Let the employee try again after exactly the failures the owner saw. True if this call did it. Only the field for
    this stop: a sign-in or quota pause, the daily limit and a hold keep their own."""
    with store._tx():  # one click at a time, and no raise of the limit in between
        if any("cleared_run" in r for r in _click(store, nonce)):
            return False
        if (_stop(store.home, store.db) or {}).get("id") != seen:
            raise Refusal("changed", "%s’s status has changed, so nothing was changed." % store.identity()["name"])
        store._audit("desk.fix", nonce, dict(row, cleared_run=seen))
        write_limit_override(store.home, resume_after_run=seen, resumed_by=human)
    return True


def _stopped_again(name):
    return dict(receipt="unconfirmed", text="%s got another try, but sessions failed again. Look at the status in a "
                                            "minute." % name)


def _allow_clear(human, home):
    authority.require("limit.resume", target_home=home, what="limit resume %s" % home, extra=dict(by=human, via="desk"))


def _try_again(store, human, nonce, seen):
    name, home = store.identity()["name"], store.home
    stop = _stop(home, store.db)
    done = dict(receipt="done", text="%s can try again." % name)
    before = _click(store, nonce)
    # The same click again. It can have been cut off between letting the employee try again and the log's own row.
    if any("cleared_run" in r for r in before) or (before and _cleared(home, seen)):
        with store._tx():
            if not any(r["stage"] == "outcome" for r in _click(store, nonce)):
                store._audit("desk.fix", nonce, dict(action="try_again", by=human, stage="outcome",
                                                     outcome="confirmed"))
        return _stopped_again(name) if stop else done
    if _check_paused(store, name)["id"] != seen:
        raise Refusal("changed", "%s’s status has changed, so nothing was changed." % name)
    row = dict(action="try_again", by=human)
    _allow_clear(human, home)
    if not before:
        store.audit_note("desk.fix", nonce, dict(row, stage="requested"))
    _clear(store, human, nonce, seen, dict(row, stage="outcome", outcome="confirmed"))
    return done


def _restart(store, human, nonce, seen):
    name, home = store.identity()["name"], store.home
    stop = (_stop(home, store.db) or {}).get("id")
    back = _alive(home)
    if back and stop is None:  # it came back by itself, or this is the same click again
        return dict(receipt="done", text="%s is running." % name)
    path = refusal = error = None
    if not back:
        try:
            path = _check_restart(store, name)
        except Refusal as exc:
            refusal = exc
    # Read after the check: a worker this click started has no clear status until it is up.
    before = _click(store, nonce)
    acted = any(r["stage"] != "requested" for r in before)
    if back and acted:
        return _stopped_again(name)
    if refusal and not before:
        raise refusal
    if not acted and stop != (seen or None) and not (stop is None and _cleared(home, seen)):
        raise Refusal("changed", "%s’s status has changed, so nothing was restarted." % name)
    # A first try that was cut off is finished by the same click, from where it broke off. Starting twice is harmless.
    finished = any(r["stage"] == "outcome" for r in before)
    act = not before or (not finished and refusal is None and (stop is None or not acted))
    if act:
        row = dict(action="restart", by=human, **({} if back else dict(label=path.stem)))
        if not back:
            authority.require("worker.manage", target_home=home, what="worker restart %s" % home,
                              extra=dict(op="restart", by=human, via="desk"))
        if stop:
            _allow_clear(human, home)
        if not before:
            store.audit_note("desk.fix", nonce, dict(row, stage="requested"))
        if back:  # it came back while the question was open, but it is paused: no start needed
            _clear(store, human, nonce, seen, dict(row, stage="outcome", outcome="confirmed"))
            return dict(receipt="done", text="%s can try again." % name)
        act = not stop or _clear(store, human, nonce, seen, dict(row, stage="cleared"))
    if before and not act:
        error = before[-1].get("outcome") == "failed"
    if act:
        try:
            # Never `kickstart -k`: if the worker came back a moment ago, this leaves it and its session alone.
            install.start_if_needed(path)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            error = type(exc).__name__
    deadline = time.monotonic() + (0 if error else START_WAIT)
    while not (alive := _alive(home)) and time.monotonic() < deadline:
        time.sleep(0.25)
    outcome = "confirmed" if alive else "failed" if error else "uncertain"
    if act:
        store.audit_note("desk.fix", nonce, dict(row, stage="outcome", outcome=outcome, error=error))
    if outcome == "failed":
        raise Refusal("failed", "This Mac couldn’t start %s." % name)
    if outcome == "uncertain":
        return dict(receipt="unconfirmed", text="%s was told to start but isn’t running yet. Check the status in a "
                                                "minute." % name)
    return dict(receipt="done", text="%s is running again." % name)


def _adapter_changed(name):
    return Refusal("changed", "%s’s message connection has changed, so nothing was started." % name)


def _adapter_up(label, wait, old=None):
    """True once one and the same process has been there for STEADY seconds. The process ``old`` doesn't count."""
    pid = since = None
    deadline = time.monotonic() + wait
    while True:
        now = _adapter_job(label)[1]
        at = time.monotonic()
        if now is None or now == old or now != pid:
            pid, since = None if now == old else now, at
        elif at - since >= STEADY:
            return True
        if at >= deadline:
            return False
        time.sleep(0.25)


def _start_adapter(store, human, nonce, label):
    name, home = store.identity()["name"], store.home
    path = _adapters(home).get(label)  # the label comes back from the app, so look it up again
    state = _adapter_job(label)[0] if path else "unknown"
    before = _click(store, nonce)  # after the look, as in _restart
    if state == "running" and not before:  # it came back by itself
        return dict(receipt="done", text="%s’s message connection is running." % name)
    error = None
    if before:
        error = before[-1].get("outcome") == "failed"
    elif state != "stopped" or _health(home, store.identity()["id"]) == "retired":
        raise _adapter_changed(name)
    else:
        row = dict(action="start_adapter", by=human, label=label)
        authority.require("adapter.manage", target_home=home, what="adapter start %s" % label,
                          extra=dict(op="start", label=label, by=human, via="desk"))
        store.audit_note("desk.fix", nonce, dict(row, stage="requested"))
        try:
            install.start_if_needed(path)  # never `kickstart -k`: a running adapter is left alone
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            error = type(exc).__name__
    if error:
        up = path is not None and _adapter_job(label)[0] == "running"
    else:
        up = path is not None and _adapter_up(label, START_WAIT)
    outcome = "confirmed" if up else "failed" if error else "uncertain"
    if not before:
        store.audit_note("desk.fix", nonce, dict(row, stage="outcome", outcome=outcome, error=error))
    if outcome == "failed":
        raise Refusal("failed", "This Mac couldn’t start %s’s message connection." % name)
    if outcome == "uncertain":
        return dict(receipt="unconfirmed", text="%s’s message connection was told to start but isn’t running "
                                                "steadily yet. Look again in a minute." % name)
    return dict(receipt="done", text="%s’s message connection is running again." % name)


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
            return _restart(store, human, request["nonce"], request["seen"])
        if action == "try_again":
            return _try_again(store, human, request["nonce"], request["seen"])
        if action == "start_adapter":
            return _start_adapter(store, human, request["nonce"], request["seen"])
        return _raise(store, human, request["nonce"], request["seen"])
    except Refusal as exc:
        return dict(error=dict(code=exc.code, text=str(exc)))
