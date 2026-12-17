"""Worker ↔ Floor private speech lane. No text, meeting numbers or native IDs.

Same trusted OS account as Floor; mutual possession of the current hold
token prevents cross-wiring. One connection, ordered authenticated bytes,
no reconnect or retry. The worker alone holds the native capability.
"""
from __future__ import annotations

import hmac
import json
import secrets
import select
import socket
import sqlite3
import struct
import time

from .floorzoom import speech_turn


def _host_ns():
    # macOS Python 3.9 monotonic_ns() starts at a process-local epoch.
    # Frames cross processes and may cross interpreter versions.
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def _read(peer, size, seconds):
    end = time.monotonic() + seconds
    data = bytearray()
    while len(data) < size:
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError
        peer.settimeout(left)
        chunk = peer.recv(size - len(data))
        if not chunk:
            raise ConnectionError
        data.extend(chunk)
    return bytes(data)


class _Stream:
    def __init__(self, peer, token, room, yielding, floor, challenge):
        self.peer = peer
        context = json.dumps(["zoom-speech-v1", room, yielding, floor]).encode()
        self.key = hmac.digest(token.encode(), context + challenge, "sha256")
        self.seq = 0

    def _tag(self, code):
        self.seq += 1
        return hmac.digest(self.key, self.seq.to_bytes(8, "big") + code, "sha256")

    def send(self, code):
        self.peer.settimeout(.5)
        frame = code + struct.pack(">QQ", time.time_ns(), _host_ns())
        self.peer.sendall(frame + self._tag(frame))

    def read(self, seconds):
        data = _read(self.peer, 49, seconds)
        if not hmac.compare_digest(self._tag(data[:17]), data[17:]):
            raise ValueError("invalid speech receipt")
        self.stamp = struct.unpack(">QQ", data[1:17])
        return data[:1]

    def current(self, seconds):
        # Same host. Wall time also catches sleep where monotonic pauses.
        # No inbound bytes expected at either permission boundary: readability
        # means EOF or out-of-order frames. Neither grants permission.
        wall, mono = self.stamp
        return (not select.select([self.peer], [], [], 0)[0]
                and 0 <= time.time_ns() - wall <= seconds * 1e9
                and 0 <= _host_ns() - mono <= seconds * 1e9)


class Remote:
    """Floor side. Used serially by floorsay.Speech. Never issues Leave."""
    max_words = 100

    def __init__(self, peer, room, yielding, floor, token):
        nonce = secrets.token_bytes(32)
        peer.settimeout(.5)
        peer.sendall(nonce)
        self.stream = _Stream(peer, token, room, yielding, floor, nonce + _read(peer, 32, 2))
        self.stream.send(b"A")
        self.mode = {b"V": "verified number", b"T": "token-only"}.get(self.stream.read(2))
        if not self.mode:
            raise ValueError("speech unavailable")
        self.open = False
        self.receipt = False

    def close(self):
        self.stream.peer.close()

    def can_write(self):
        return self.open and self.stream.current(.5)

    def __call__(self, action):
        try:
            if action == "unmute" and not self.open:
                self.receipt = False
                self.stream.send(b"S")
                code = self.stream.read(5)
                self.open = code == b"P"
                self.receipt = code == b"M"
                if not self.open:
                    self.close()
                return self.open
            if action in ("mute", "abort"):
                if self.open:
                    self.open = False
                    self.stream.send(b"D" if action == "mute" else b"F")
                    return self.stream.read(3) == b"M"
                return self.receipt
        except (OSError, ValueError):
            self.close()
        return False


def serve(peer, store, meeting, room, audio, yielding):
    nonce = _read(peer, 32, 2)
    hold = store.speech_hold(room, yielding)
    if not hold:
        return
    challenge = secrets.token_bytes(32)
    peer.settimeout(.5)
    peer.sendall(challenge)
    stream = _Stream(peer, hold["token"], room, yielding, hold["floor_run"], nonce + challenge)
    if stream.read(2) != b"A":
        return
    stream.send({"verified number": b"V", "token-only": b"T"}[audio.speech_mic.mode])

    def lease_valid():
        try:
            current = store.speech_hold(room, yielding)
        except sqlite3.Error:
            return False
        return bool(current and current["token"] == hold["token"]
                    and current["floor_run"] == current.get("ready_run") == hold["floor_run"]
                    and not meeting.closed.is_set())

    def live():
        nonlocal opened
        valid = lease_valid() and stream.current(4 if opened else .5)

        opened = True
        return valid

    def play():
        stream.send(b"P")
        # 100 words: 30s playback + settle and IPC margin. Interrupted
        # worker shutdown must not block for the entire playback budget.
        end = time.monotonic() + 32
        wall_end = time.time() + 32
        while time.monotonic() < end and not meeting.closed.is_set():
            done = select.select([peer], [], [], .2)[0]
            if time.time() >= wall_end or not lease_valid():
                return False
            if done:
                return stream.read(.5) == b"D"
        return False

    while not meeting.closed.is_set() and meeting.audio is audio:
        if not select.select([peer], [], [], .1)[0]:
            continue
        if stream.read(.5) != b"S":
            return
        opened = False
        muted = speech_turn(meeting, room, audio, live, play)
        stream.send(b"M" if muted else b"X")
        if not muted or meeting.speech_failed.is_set():
            return


def _directory(home, room):
    # Short enough for macOS sun_path even for deeply nested homes.
    import hashlib
    from pathlib import Path
    key = json.dumps([str(Path(home).resolve()), room]).encode()
    return Path("/tmp") / ("floor-" + hashlib.sha256(key).hexdigest())


def listen(meeting, yielding):
    """Bind before sending attend. Never replace a preexisting endpoint."""
    import threading
    from .store import Store
    home, room, audio = meeting.home, meeting.room, meeting.audio
    directory = _directory(home, room)
    path = directory / "s"
    listener = socket.socket(socket.AF_UNIX)

    def cleanup():
        listener.close()
        path.unlink(missing_ok=True)
        directory.rmdir()

    def run():
        try:
            while not meeting.closed.is_set() and meeting.audio is audio:
                if select.select([listener], [], [], .1)[0]:
                    peer, _ = listener.accept()
                    with peer, Store(home) as store:
                        store.db.execute("PRAGMA busy_timeout=150")
                        serve(peer, store, meeting, room, audio, yielding)
                    return
        except (OSError, ValueError, sqlite3.Error):
            pass  # Unauthenticated or disconnected: no retry.
        finally:
            cleanup()

    try:
        directory.mkdir(mode=0o700)
    except BaseException:
        listener.close()
        raise
    try:
        listener.bind(str(path))
        listener.listen(1)
        thread = threading.Thread(target=run, name="zoom-speech", daemon=True)
        thread.start()
        return thread
    except BaseException:
        cleanup()
        raise


def connect(home, room, hold, floor):
    if hold.get("channel") != "stand" or not hold.get("yield_run"):
        return None
    peer = socket.socket(socket.AF_UNIX)
    try:
        peer.settimeout(.5)
        peer.connect(str(_directory(home, room) / "s"))
        return Remote(peer, room, hold["yield_run"], floor, hold["token"])
    except (OSError, ValueError):
        peer.close()
        return None
