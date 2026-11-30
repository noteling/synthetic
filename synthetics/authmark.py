"""#144: one owner notice per expired Claude sign-in, per recipient, across the homes of one roster root.

Every home run by this OS account shares one Claude sign-in (brain.py sets no CLAUDE_CONFIG_DIR), so one expiry
pauses every home at once. Before #144 each home told its own `limit_notify` (4 homes: 4 entry, 4 escalation and 4
resume messages, David getting 2 of each). Now the homes share one small marker, `<root>/provider/auth.json`,
read and written under `fcntl.flock` on `<root>/provider/auth.lock`. It holds one *episode* of the sign-in being
refused, and which recipients have been told, escalated to and told it works again. Each home still pauses,
retries and resumes on its own (engine.py); only the messages are shared.

The marker holds no provider text, no message bodies and no credentials (KEYS). Any marker or lock error makes the
caller send exactly as before #144 (fail open): a duplicate is the safe failure, silence is not. The marker is used
only under a roster root (one with a `company/` directory); a home elsewhere keeps the per-home behaviour.
"""

import errno
import fcntl
import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

DIR = "provider"
FILE = "auth.json"
LOCK = "auth.lock"
STALE_SECONDS = 2 * 3600  # R4: no auth try in any home for this long (the backoff cap is 60 min) -> a new episode
HOMES_WINDOW = 2 * 3600  # Q4: homes counted in the escalation are those with an auth try this recent
ESCALATE_SECONDS = 12 * 3600  # R3: measured from the episode's since (engine.AUTH_ESCALATE_SECONDS)
LOCK_WAIT = 5.0  # seconds; past it the caller fails open
KEYS = ("episode", "since", "updated_at", "closed_at", "homes", "told", "escalated", "resumed")
_hook = None  # tests only: called while the lock is held, between read and write


class MarkerError(Exception):
    """The marker could not be used; the caller sends as before #144."""


def _iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(value):
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def root_for(home):
    """The shared root for this home, or None when the home is not under a roster root."""
    root = Path(home).resolve().parent
    return root if (root / "company").is_dir() else None


def canonical(home, name):
    """The recipient as the company roster names it (routines.route does the same), else as configured."""
    try:
        from .roster import company_state_for_home, resolve
        hit = resolve(company_state_for_home(home), name)
        return hit["id"] or name
    except Exception:  # noqa: BLE001 - an unreadable roster leaves the configured name
        return name


class _Locked:
    def __init__(self, root):
        self.dir = Path(root) / DIR
        self.path = self.dir / FILE
        self.fd = None

    def __enter__(self):
        try:
            os.mkdir(self.dir, 0o700)
        except FileExistsError:
            pass
        except OSError as problem:
            raise MarkerError("mkdir: %s" % problem) from None
        try:
            self.fd = os.open(self.dir / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
            deadline = time.monotonic() + LOCK_WAIT
            while True:
                try:
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as problem:
                    if problem.errno not in (errno.EAGAIN, errno.EWOULDBLOCK) or time.monotonic() > deadline:
                        raise
                    time.sleep(0.02)
        except OSError as problem:
            self._close()
            raise MarkerError("lock: %s" % problem) from None
        return self

    def _close(self):
        if self.fd is not None:
            os.close(self.fd)  # closing the descriptor releases the flock
            self.fd = None

    def __exit__(self, *exc):
        self._close()
        return False

    def read(self):
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as problem:
            raise MarkerError("read: %s" % problem) from None
        try:
            state = json.loads(raw)
        except ValueError:
            raise MarkerError("corrupt marker") from None
        if not isinstance(state, dict) or not isinstance(state.get("episode"), str):
            raise MarkerError("corrupt marker")
        for key in ("homes", "told", "escalated", "resumed"):
            if not isinstance(state.get(key), dict):
                raise MarkerError("corrupt marker")
        return state

    def write(self, state):
        state = {key: state.get(key) for key in KEYS}
        try:
            fd, temp = tempfile.mkstemp(dir=self.dir, prefix=".auth-", suffix=".tmp")  # mode 0600
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(state, handle, sort_keys=True)
                os.replace(temp, self.path)
            except BaseException:
                try:
                    os.unlink(temp)
                except OSError:
                    pass
                raise
        except OSError as problem:
            raise MarkerError("write: %s" % problem) from None


def _open(state, now):
    """The episode in force: the current one if open and fresh, else a new one (R4)."""
    if state is not None and not state.get("closed_at"):
        updated = _parse(state.get("updated_at"))
        if updated is not None and (now - updated).total_seconds() < STALE_SECONDS:
            return state
    return {"episode": uuid.uuid4().hex, "since": _iso(now), "updated_at": _iso(now), "closed_at": None,
            "homes": {}, "told": {}, "escalated": {}, "resumed": {}}


def refused(root, home, recipient, now, want_tell, want_escalate):
    """One auth try in `home` was refused. Under the lock: refresh the episode, then claim the entry notice
    (want_tell) and the escalation (want_escalate) for `recipient` if nobody has sent them yet in this episode.

    Returns {episode, since, tell, told_by, escalate, escalated_by, homes}: tell/escalate say this home sends;
    told_by/escalated_by name the home that already did; homes counts homes with an auth try in HOMES_WINDOW.
    Raises MarkerError when the marker can't be used."""
    name = Path(home).name
    with _Locked(root) as lock:
        state = _open(lock.read(), now)
        if _hook is not None:
            _hook()
        state["updated_at"] = _iso(now)
        state["homes"][name] = _iso(now)
        result = {"episode": state["episode"], "since": state["since"], "tell": False, "told_by": None,
                  "escalate": False, "escalated_by": None}
        if want_tell:
            told = state["told"].get(recipient)
            if told is None:
                state["told"][recipient] = {"home": name, "at": _iso(now)}
                result["tell"] = True
            else:
                result["told_by"] = told.get("home")
        since = _parse(state["since"])
        if want_escalate and not result["tell"] and since is not None and (now - since).total_seconds() >= ESCALATE_SECONDS:
            done = state["escalated"].get(recipient)
            if done is None:
                state["escalated"][recipient] = {"home": name, "at": _iso(now)}
                result["escalate"] = True
            else:
                result["escalated_by"] = done.get("home")
        result["homes"] = sum(1 for at in state["homes"].values()
                              if _parse(at) is not None and (now - _parse(at)).total_seconds() < HOMES_WINDOW)
        lock.write(state)
        return result


def resumed(root, home, recipient, episode, now):
    """`home`'s auth pause ended with a finished session: the sign-in works again. Close the episode and claim the
    resume message for `recipient`. True: this home sends it. False: already sent for this episode. A marker
    whose episode is not `episode` (replaced since) gives True (fail open). Raises MarkerError."""
    name = Path(home).name
    with _Locked(root) as lock:
        state = lock.read()
        if state is None or state.get("episode") != episode:
            return True
        if _hook is not None:
            _hook()
        if not state.get("closed_at"):
            state["closed_at"] = _iso(now)
        if recipient in state["resumed"]:
            lock.write(state)
            return False
        state["resumed"][recipient] = {"home": name, "at": _iso(now)}
        lock.write(state)
        return True
