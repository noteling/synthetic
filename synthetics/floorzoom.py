"""Private Floor mic control. No generic click fallback or model-visible IDs."""
from __future__ import annotations

import threading
import time


class BoundZoom:
    """Single Speech lane, constructed only from a verified launch binding.

    ensure(number, session, action, deadline) must independently check the
    pinned session and identity mode before acting and on readback, refuse ambiguity, avoid toggling
    an already correct state, and never act past the absolute monotonic
    deadline. The local wait bounds cleanup latency, NOT native execution.
    No live transport until those guarantees have been verified.
    """
    budget = 2.
    targets = {"unmute": "Mute", "mute": "Unmute", "leave": "left"}

    @property
    def mode(self):
        return self._mode

    @classmethod
    def from_launch(cls, number, evidence, ensure):
        return cls(number, evidence, ensure)

    def __init__(self, number, evidence, ensure):
        """Normalized private evidence from the trusted launch observer only.

        session pins pid, window and generation. None explicitly denotes an
        unreadable number; missing data or a mismatch must never map to None.
        ensure must enforce the same binding before each action, not merely
        report violations afterwards. No native protocol implied here.
        """
        if (type(evidence) is not dict
                or type(evidence.get("before")) is not int or evidence["before"] != 0
                or type(evidence.get("after")) is not int or evidence["after"] != 1
                or not all(evidence.get(k) is True for k in
                           ("own_launch", "prompt", "exclusive", "continuous", "unique_new"))):
            raise ValueError("unverified Zoom launch")
        session = evidence.get("session")
        if (not isinstance(number, str) or not number.isascii() or not number.isdigit()
                or not isinstance(session, str) or not session.strip()):
            raise ValueError("invalid Zoom binding")
        self._number = number
        self._session = session
        self._ensure = ensure
        self._ended = False
        self._mode = "token-only" if evidence.get("mode") == "token-only" else "verified number"
        if not self._identity_matches(evidence):
            raise ValueError("unverified Zoom identity")

    def _identity_matches(self, result):
        expected = None if self.mode == "token-only" else self._number
        return (result.get("mode") == self.mode and "number" in result
                and result["number"] == expected)

    def _matches(self, result):
        return (self._identity_matches(result)
                and all(result.get(k) is True for k in ("exclusive", "continuous", "unique")))

    def _readback(self, action, deadline):
        try:
            if self._ended and action != "leave" or time.monotonic() >= deadline:
                return False
            result = self._ensure(self._number, self._session, action, deadline)
            return (time.monotonic() < deadline and type(result) is dict
                    and result.get("verified") is True and self._matches(result)
                    and result.get("session") == self._session
                    and result.get("state") == self.targets[action])
        except Exception:
            # Do not log exceptions containing private native data.
            return False

    def __call__(self, action):
        if self._ended or action not in self.targets:
            return False
        if action == "leave":
            self._ended = True
        deadline = time.monotonic() + self.budget
        done = threading.Event()
        verified = False

        def attempt():
            nonlocal verified
            try:
                verified = self._readback(action, deadline)
            finally:
                done.set()

        threading.Thread(target=attempt, daemon=True).start()
        return (done.wait(max(0, deadline - time.monotonic()))
                and time.monotonic() < deadline and verified)


def speech_turn(meeting, room, audio, live, play):
    """Worker side of one Floor exchange. Returns ONLY the mute receipt.

    live checks the exact authenticated Floor run/lease. play grants playback
    and waits for its bounded completion frame, not a claim of audibility.
    The worker's native adapter must enforce deadlines synchronously: never
    release the meeting lock with an outstanding native action. The confirmed
    watcher owns End and any eligible Leave, even on lost IPC.
    """
    # Allow a short watcher read. live() still checks request age and the
    # lease under the lock before opening the mic. Never retry an action.
    # Floor can be ready one watcher tick before confirm_join. Wait only
    # within the same contention budget and never hold the watcher lock
    # while waiting for that transition.
    until = time.monotonic() + .2
    for check in range(2):
        remaining = until - time.monotonic()
        if remaining <= 0 or not meeting.lock.acquire(timeout=remaining):
            return False
        if meeting.attempt is None:
            break
        # Prompt a fresh lease check instead of spending half the
        # budget on the monitor's ordinary poll interval. Never grant
        # based on this signal; the monitor still owns confirm_join.
        done = meeting.attach_done
        meeting.watch_wake.set()
        meeting.lock.release()
        # Timer sleeps can overshoot the whole budget. Wait for this
        # attempt only, then recheck the deadline and state under lock.
        if check or not done.wait(max(0., until - time.monotonic())):
            return False
    try:
        mic = getattr(audio, "speech_mic", None)
        if (meeting.room != room or meeting.audio is not audio or not meeting.confirmed
                or not isinstance(mic, BoundZoom) or meeting.closed.is_set()
                or meeting.speech_failed.is_set() or live() is not True):
            return False
        complete = False
        try:
            if (mic._readback("unmute", time.monotonic() + mic.budget)
                    and not meeting.closed.is_set() and live() is True):
                complete = play() is True
        except Exception:
            pass
        finally:
            muted = mic._readback("mute", time.monotonic() + mic.budget)
            if not muted or not complete:
                meeting.speech_failed.set()
        return muted
    finally:
        meeting.lock.release()
