"""Private Floor mic control. No generic click fallback or model-visible IDs."""
from __future__ import annotations

import threading
import time


class BoundZoom:
    """Single Speech lane, constructed only from a verified launch binding.

    ensure(number, session, action, deadline) must independently check both
    identifiers before acting and on readback, refuse ambiguity, avoid toggling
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
                            and result.get("number") == self._number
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
