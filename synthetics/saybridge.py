"""Private Floor attach ↔ meeting MCP speech link. One grant per lookup."""
from __future__ import annotations

import json
import secrets
import select
import socket
import tempfile
import threading
import time
from pathlib import Path

from .floorsay import timeout


def _line(value):
    return (json.dumps(value) + "\n").encode("ascii")


def _read(peer):
    deadline = time.monotonic() + peer.gettimeout()
    data = bytearray()
    while len(data) < 8192:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        peer.settimeout(remaining)
        chunk = peer.recv(8192 - len(data))
        if not chunk:
            break
        data.extend(chunk)
        if data.endswith(b"\n"):
            return json.loads(data)
    raise ValueError("bad speech frame")


def request(path, ticket, text):
    """Never resend: losing the reply doesn't imply the room heard nothing."""
    if not isinstance(text, str) or len(text) > 8192:
        return dict(outcome="invalid")
    frame = _line([ticket, text])
    if len(frame) > 8192:
        return dict(outcome="invalid")
    try:
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(1)
            peer.connect(path)
            peer.sendall(frame)
            peer.settimeout(timeout(text) + 10)
            return _read(peer)
    except (OSError, ValueError, RecursionError):
        return dict(outcome="unknown")


class Bridge:
    """Single attach-owned worker. report persists cleanup even if MCP dies."""
    def __init__(self, lane, report):
        self.lane = lane
        self.report = report
        self.lock = threading.Lock()
        self.failed = False
        self.active = False
        self.ticket = None
        self.stop = threading.Event()
        self.directory = tempfile.TemporaryDirectory(prefix="say-")
        self.path = str(Path(self.directory.name) / "s")
        self.server = socket.socket(socket.AF_UNIX)
        try:
            self.server.bind(self.path)
            self.server.listen(1)
            self.server.settimeout(.05)
            self.worker = threading.Thread(target=self._serve, daemon=True, name="floor-say")
            self.worker.start()
        except BaseException:
            self.server.close()
            self.directory.cleanup()
            raise

    def issue(self):
        with self.lock:
            if self.active or self.stop.is_set():
                return None
            self.ticket = secrets.token_hex(24)
            return self.ticket

    def revoke(self):
        with self.lock:
            self.ticket = None
            if self.active:
                self.lane.close()

    def close(self):
        self.stop.set()
        self.revoke()
        self.lane.close()
        self.worker.join(8)
        self.server.close()
        self.directory.cleanup()
        if self.worker.is_alive():
            raise TimeoutError("speech cleanup not confirmed")
        if self.failed:
            raise RuntimeError("speech transaction or reporting failed")

    def _serve(self):
        while not self.stop.is_set():
            try:
                peer, _ = self.server.accept()
            except socket.timeout:
                continue
            with peer:
                peer.settimeout(.5)
                try:
                    value = _read(peer)
                except (OSError, ValueError, RecursionError):
                    continue
                result = self._call(peer, value)
                try:
                    peer.sendall(_line(result))
                except OSError:
                    pass

    def _watch(self, peer, finished):
        # Only one request on this connection. EOF or extra data cancels.
        while not finished.is_set():
            try:
                if not select.select([peer], [], [], .05)[0]:
                    continue
            except (OSError, ValueError):
                pass
            self.lane.close()
            return

    def _call(self, peer, value):
        with self.lock:
            if (not self.ticket or not isinstance(value, list) or len(value) != 2
                    or value[0] != self.ticket or self.stop.is_set()):
                return dict(outcome="unavailable")
            self.ticket = None
            self.active = True
        finished = threading.Event()
        watcher = threading.Thread(target=self._watch, args=(peer, finished), daemon=True)
        try:
            watcher.start()
            try:
                result = self.lane.say(value[1])
            finally:
                finished.set()
                watcher.join(1)
            if result.get("mic") == "unknown":
                # Playback may have happened; never invite a retry. Fail drain
                # even if the requesting MCP disappeared before the receipt.
                self.failed = True
                self.stop.set()
                result = dict(outcome="cleanup_failed", playback=result["outcome"], mic="unknown")
            self.report(result)
            return result
        except Exception:
            self.lane.close()
            self.failed = True
            self.stop.set()
            return dict(outcome="unknown")
        finally:
            with self.lock:
                self.active = False


def lookup(grant, store, run_id, meeting, text):
    """The path lasts one MCP generation; only a live lookup has a ticket."""
    unavailable = dict(outcome="unavailable")
    try:
        with Path(grant).open(encoding="ascii") as f:
            value = json.loads(f.read(2048))
        if (not isinstance(value, list) or len(value) != 4
                or not all(isinstance(x, str) and x for x in value)
                or value[2:] != [run_id, meeting]):
            return unavailable
        run = store.run_get(run_id)
        if (not run or run.get("status") != "running" or run.get("kind") != "meeting"
                or run.get("meeting") != meeting):
            return unavailable
    except (ValueError, OSError, RecursionError):
        return unavailable
    return request(value[0], value[1], text)
