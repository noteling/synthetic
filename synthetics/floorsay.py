"""Attach-owned, single-flight Zoom speech transaction (Stand say wire r1)."""
from __future__ import annotations

import sys
import threading
import time
import uuid

from .floor import wire_line


def advertised(begin):
    accepts = begin.get("accepts")
    return isinstance(accepts, list) and all(isinstance(s, str) for s in accepts) and "say" in accepts


def timeout(text):
    return 10 + .2 * len(text.split())


def _seconds(value):
    return (type(value) in (int, float) and 0 <= value <= sys.float_info.max)


def _outcome(item):
    # Never forward Stand diagnostics (e.g. provider errors) to the model.
    outcome = item.get("outcome")
    if item.get("type") != "say_done" or type(item.get("v")) is not int or item["v"] != 1:
        return "bad_reply"
    if outcome == "played" and _seconds(item.get("played_s")) and "cut_at" not in item:
        return outcome
    if isinstance(item.get("reason"), str) and item["reason"]:
        if outcome == "cut" and _seconds(item.get("cut_at")):
            return outcome
        if outcome == "failed" and ("cut_at" not in item or _seconds(item["cut_at"])):
            return outcome
        if outcome == "refused":
            return outcome
    return "bad_reply"


class Speech:
    """Call say on a worker, done/close on the reader. Inject bounded send and
    mic callbacks; mic must return literal True only on verified read-back.
    close signals cancellation; the owner must drain the worker for cleanup.
    """
    settle = .6

    def __init__(self, meeting, mic, send):
        self.meeting = meeting
        self.mic = mic
        self.send = send
        self._busy = threading.Lock()
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._wake = threading.Event()
        self._pending = None
        self._reply = None

    def close(self):
        with self._lock:
            self._closed.set()
            self._wake.set()

    def write_pending(self, key, write):
        # The caller already owns the output lock. Only hold this lock for
        # a nonblocking write, never while waiting for another writer.
        with self._lock:
            if self._closed.is_set() or key != self._pending:
                raise OSError("speech cancelled")
            from .zoom_link import Remote
            if isinstance(self.mic, Remote) and not self.mic.can_write():
                raise OSError("speech grant expired")
            return write()

    def done(self, item):
        with self._lock:
            if self._pending is not None and item.get("id") == self._pending and self._reply is None:
                self._reply = (time.monotonic(), _outcome(item))
                self._wake.set()

    def _verified(self, action):
        try:
            return self.mic(action) is True
        except Exception:
            return False

    def _play(self, obj):
        with self._lock:
            if self._closed.is_set():
                return "cancelled"
            self._pending = obj["id"]
            self._reply = None
            self._wake.clear()
        deadline = time.monotonic() + timeout(obj["text"])
        try:
            self.send(obj)
        except Exception:
            return "write_failed"
        self._wake.wait(max(0, deadline - time.monotonic()))
        with self._lock:
            if self._closed.is_set():
                return "cancelled"
            if self._reply is None or self._reply[0] > deadline:
                return "timeout"
            outcome = self._reply[1]
        if outcome == "played" and self._closed.wait(self.settle):
            return "cancelled"
        return outcome

    def say(self, text):
        if not isinstance(text, str) or not text.strip() or not text.isprintable():
            return dict(outcome="invalid")
        from .zoom_link import Remote
        if isinstance(self.mic, Remote) and len(text.split()) > self.mic.max_words:
            return dict(outcome="invalid")
        obj = dict(type="say", meeting=self.meeting, id=uuid.uuid4().hex, text=text)
        if len(wire_line(obj).encode()) > 8192:
            return dict(outcome="invalid")
        if not self._busy.acquire(False):
            return dict(outcome="busy")
        try:
            if self._closed.is_set():
                return dict(outcome="closed")
            outcome = "unverified"
            try:
                if self._verified("unmute"):
                    outcome = self._play(obj)
            finally:
                with self._lock:
                    self._pending = None
                terminal = outcome not in ("played", "cut", "failed", "refused")
                # A terminal Floor failure must still collect a mute receipt,
                # but is not a completed exchange for the worker watcher.
                abort = terminal and isinstance(self.mic, Remote)
                if self._verified("abort" if abort else "mute"):
                    state = "muted"
                else:
                    self.close()
                    state = "left" if self._verified("leave") else "unknown"
                if terminal:
                    self.close()
            return dict(outcome=outcome, mic=state)
        finally:
            self._busy.release()
