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

    def __init__(self, number, session, ensure):
        if (not isinstance(number, str) or not number.isascii() or not number.isdigit()
                or not isinstance(session, str) or not session.strip()):
            raise ValueError("invalid Zoom binding")
        self._number = number
        self._session = session
        self._ensure = ensure
        self._ended = False
        self._mode = "verified number"
        self._requires_evidence = False

    @property
    def mode(self):
        return self._mode

    @classmethod
    def from_launch(cls, number, evidence, ensure):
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
        zoom = cls(number, evidence.get("session"), ensure)
        if evidence.get("mode") == "token-only":
            zoom._mode = "token-only"
        if not zoom._identity_matches(evidence):
            raise ValueError("unverified Zoom identity")
        zoom._requires_evidence = True
        return zoom

    def _identity_matches(self, result):
        expected = None if self.mode == "token-only" else self._number
        return (result.get("mode") == self.mode and "number" in result
                and result["number"] == expected)

    def _matches(self, result):
        if not self._requires_evidence:
            return result.get("number") == self._number
        return (self._identity_matches(result)
                and all(result.get(k) is True for k in ("exclusive", "continuous", "unique")))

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
                if time.monotonic() >= deadline:
                    return
                result = self._ensure(self._number, self._session, action, deadline)
                verified = (type(result) is dict and result.get("verified") is True
                            and self._matches(result)
                            and result.get("session") == self._session
                            and result.get("state") == self.targets[action])
            except Exception:
                # Do not log exceptions containing private native data.
                pass
            finally:
                done.set()

        threading.Thread(target=attempt, daemon=True).start()
        return (done.wait(max(0, deadline - time.monotonic()))
                and time.monotonic() < deadline and verified)
