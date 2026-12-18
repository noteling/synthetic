"""One bounded macOS Zoom handoff, independent of browser state."""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import uuid


# Isolate the blocking Launch Services call so the caller can time it out.
# Only fixed code goes in argv. The pipe contains one validated ASCII URI.
_HELPER = """
import ctypes as c
import sys

cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
ls = c.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
create = cf.CFURLCreateWithBytes
create.argtypes = [c.c_void_p, c.c_char_p, c.c_long, c.c_uint32, c.c_void_p]
create.restype = c.c_void_p
cf.CFRelease.argtypes = [c.c_void_p]
cf.CFRelease.restype = None
dispatch = ls.LSOpenCFURLRef
dispatch.argtypes = [c.c_void_p, c.c_void_p]
dispatch.restype = c.c_int32

data = sys.stdin.buffer.read()
url = create(None, data, len(data), 0x08000100, None)  # kCFStringEncodingUTF8
if not url:
    sys.exit(1)
try:
    accepted = dispatch(url, None) == 0
finally:
    cf.CFRelease(url)
sys.exit(0 if accepted else 1)
"""


def launch_zoom(number: str, password: str | None) -> str:
    """Dispatched means OS acceptance, not a join. Never retry an uncertain handoff."""
    if sys.platform != "darwin":
        return "refused"
    if type(number) is not str or not re.fullmatch(r"[0-9]{9,11}", number):
        return "refused"
    uri = "zoommtg://zoom.us/join?confno=" + number
    if password is not None:
        if type(password) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", password):
            return "refused"
        uri += "&pwd=" + password

    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-c", _HELPER],
            input=uri.encode("ascii"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except Exception:
        # Dispatch may already have happened; don't expose exception details.
        return "uncertain"
    return "dispatched" if result.returncode == 0 else "uncertain"


# Noteling 0.10.50 main executable. Stand transport is gated separately.
_AUDIO_SHA256 = "9d35b7521240db19d693f5c117c2795e9d7ddff00183a4a450d143e1d7e7d66b"
_BINARY = Path("/Applications/Noteling.app/Contents/MacOS/Noteling")


def floor_supported(store, run_id):
    """Mirror Floor attach for the exact caller, including legacy run records."""
    try:
        run = store.run_get(run_id)
        if run["status"] != "running":
            return False
        backend = run.get("executor")
        if backend is None:
            from . import runtime
            effective = (runtime.read_state(store.home) or {}).get("effective") or {}
            backend = effective.get("brain", "claude")
        return backend == "claude"
    except Exception:
        return False


def readiness_rule(active):
    """Observe startup, never retry an action or interpret elapsed time as ready."""
    def ready(audio):
        deadline = time.monotonic() + 10
        for attempt in range(20):
            if not active():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            observation = audio.observe_startup(remaining)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if observation != "waiting":
                return observation == "ready"
            if attempt < 19:
                time.sleep(min(.5, remaining))
        return False

    return ready


def pinned_binary(path, expected):
    if (not expected or sys.platform != "darwin" or not path.is_absolute()
            or path.resolve() != path or not path.is_file() or not os.access(path, os.X_OK)):
        return False
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest() == expected


def audio_pinned(executable):
    return executable == str(_BINARY) and pinned_binary(_BINARY, _AUDIO_SHA256)


def audio_session(number: str):
    from . import noteling_audio

    if not audio_pinned(str(_BINARY)):
        return None
    return noteling_audio.prepare(number, str(_BINARY), enabled=True)


def recover():
    """Independent public-test Leave. Native recovery owns eligibility."""
    import json
    import secrets
    try:
        if not audio_pinned(str(_BINARY)):
            return False
        result = subprocess.run([str(_BINARY), "--ensure", "recover", "--profile", "zoom",
                                 "--json", "--token", secrets.token_hex(32)],
                                input=b"", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=15, check=False)
        report = json.loads(result.stdout)
        return (result.returncode == 0 and type(report) is dict
                and type(report.get("exit")) is int and report["exit"] == 0
                and report.get("ok") is True and report.get("pressed") is True
                and report.get("state_after") == "left"
                and report.get("reason") is None and report.get("error") is None)
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        return False


def _enter(audio, number, password, active, ready, cleanup=None):
    try:
        outcome = launch_zoom(number, password)
        if outcome == "refused":
            return "refused"
        if (outcome == "dispatched" and active()
                and ready(audio) is True and active()
                and audio.audio_state() == "not_joined"
                and active()):
            # One bound Join Audio press with mic readback. If exposed,
            # mute immediately, even if the turn ended during the press.
            state = audio.ensure_audio_joined()
            if state == "unmuted" and audio.ensure_muted() is True:
                state = "muted"
            if state == "muted" and active():
                return "dispatched"
    except Exception:
        pass
    # A timeout can mean the OS accepted dispatch. Attempt bound cleanup
    # even after turn end; the ledger alerts regardless of cleanup success.
    try:
        (cleanup or audio.leave)()
    except Exception:
        pass
    return "uncertain"


PENDING_SECONDS = 5
ATTACH_SECONDS = 75


class Meeting:
    """Worker-owned, not tied to a browser tab or a single model turn.

    send is a bounded transport for an already running, dedicated Stand.
    No live transport until the Floor home/session can be verified. Never
    fall back to open(1): even End can launch an app or stop another room.
    """
    def __init__(self, send=None, *, room_ended=None, speech_observer=None,
                 mic_run=None, allowed=None, recover=None):
        self.recover = recover
        self.allowed = allowed
        # Read-only fixture seam only. No live room-end detection exists yet.
        self.room_ended = room_ended
        # Worker-only ports. Never synthesize launch evidence from entry,
        # Stand's begin line, or a generic helper receipt.
        self.speech_observer = speech_observer
        self.mic_run = mic_run
        self.listener = None
        self.speech_failed = threading.Event()
        self.send = send
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.watch_wake = threading.Event()
        self.attach_done = threading.Event()
        self.audio = None
        self.watcher = None
        self.attempt = None
        self.confirmed = None

    def _bind_speech(self, run_id, observe):
        from . import zoom_link
        from .floorzoom import BoundZoom

        self.listener = None
        try:
            if (self.audio.entry_muted is not True or self.audio.can_leave is not True
                    or not callable(observe) or not callable(self.mic_run)):
                raise ValueError("unverified speech entry")
            evidence = observe(self.audio)
            mic = self.audio.bind_speech(evidence, self.mic_run)
            if not isinstance(mic, BoundZoom) or self.audio.speech_mic is not mic:
                raise ValueError("invalid speech binding")
            self.listener = zoom_link.listen(self, run_id)
        except Exception:
            logging.getLogger(__name__).warning("speech worker: binding_failed")
            raise

    def _request(self, action):
        try:
            return self.send(dict(action=action, home=self.home, meeting=self.room)) is True
        except Exception:
            return False

    def _leave(self, audio, confirmed=False):
        leave = "unconfirmed"
        try:
            if confirmed and audio.can_leave is not True:
                leave = "ineligible"
            elif audio.leave() is True:
                return "verified"
        except Exception:
            pass
        if self.recover is not None:
            try:
                if self.recover() is True:
                    return "recovered"
            except Exception:
                pass
            logging.getLogger(__name__).warning("Zoom recovery unconfirmed; check meeting")
            return "recovery_failed"
        return leave

    def _finish(self, reason):
        """Caller holds lock. Consume ownership before either uncertain effect."""
        from .store import Store
        audio, self.audio = self.audio, None
        confirmed, self.confirmed = self.confirmed, None
        self.attach_done.set()
        ended = self._request("end")
        leave = self._leave(audio, confirmed)
        with Store(self.home) as store:
            record = confirmed or self.attempt
            if not confirmed and self.attempt:
                store.settle_join(self.attempt, "uncertain")
                self.attempt = None
            if record:
                # Cleanup is not another dispatch settlement or permission to retry.
                store.audit_note("join.cleanup", record, dict(
                    reason=reason, end="accepted" if ended else "unconfirmed", leave=leave))
        return ended and leave in ("verified", "recovered")

    def shutdown(self):
        self.closed.set()
        self.attach_done.set()
        self.watch_wake.set()
        with self.lock:
            ok = self.audio is None or self._finish("shutdown")
        if self.watcher and self.watcher.is_alive():
            self.watcher.join(timeout=2)
        if self.listener and self.listener.is_alive():
            self.listener.join(timeout=3)
            ok = ok and not self.listener.is_alive()
        return ok

    def _watch(self, room, run_id, deadline):
        from .store import Store
        floor_run = None
        reported = set()
        try:
            with Store(self.home) as store:
                while not self.closed.is_set():
                    self.watch_wake.wait(.1)
                    self.watch_wake.clear()
                    with self.lock:
                        if self.room != room or self.audio is None or self.closed.is_set():
                            return
                        if floor_run:
                            # The attach deadline no longer applies. Follow this
                            # exact run, not the next occupant of the worker.
                            if not store.stand_session_matches(room, floor_run):
                                self._finish("floor")
                                return
                            if self.speech_failed.is_set():
                                self._finish("speech_failed")
                                return
                            if self._room_over(store, reported):
                                self._finish("room")
                                return
                            continue
                        if time.monotonic() >= deadline:
                            break
                        # Attach atomically replaces pending with the hold.
                        # Read in that order: End can consume even a ready
                        # lease between ticks. Don't wait out the whole
                        # attach deadline in Zoom after losing both.
                        pending = store.meeting_pending() or {}
                        hold = store.worker_hold() or {}
                        if not any(row.get("meeting") == room and row.get("yield_run") == run_id
                                   and row.get("channel") == "stand" for row in (pending, hold)):
                            break
                        if not hold.get("ready_run"):
                            continue
                        status, ready = store.confirm_join(self.attempt, room, run_id)
                        if status == "dispatched" and ready:
                            self.confirmed, self.attempt = self.attempt, None
                            self.attach_done.set()
                            floor_run = ready
                        elif status != "claimed":
                            break
        except Exception:
            # Lost monitoring. Never expose raw provider or storage errors.
            print("Meeting monitor failed", file=sys.stderr)
        with self.lock:
            # Shutdown owns its result, including an unsuccessful teardown.
            if self.room == room and self.audio is not None and not self.closed.is_set():
                try:
                    self._finish("monitor_error")
                except Exception:
                    print("Meeting cleanup audit failed", file=sys.stderr)

    def _room_over(self, store, reported):
        if self.room_ended is None:
            reason = "unavailable"
        else:
            try:
                result = self.room_ended(self.audio)
            except Exception:
                reason = "error"
            else:
                if result is True or result is False:
                    return result
                reason = "unknown"
        # Once per reason per attempt, not ten writes per second.
        if reason not in reported:
            reported.add(reason)
            try:
                store.audit_note("join.room_probe", self.confirmed, dict(reason=reason))
            except Exception:
                print("Meeting room probe audit failed", file=sys.stderr)
        return False

    def _attend(self, store, run_id, active):
        if not active() or not self._request("attend"):
            return False
        deadline = time.monotonic() + PENDING_SECONDS
        while active() and time.monotonic() < deadline:
            pending = store.meeting_pending()
            if pending:
                if (not pending.get("session") or pending.get("channel") != "stand" or pending.get("meeting") != self.room
                        or pending.get("yield_run") != run_id or not active()):
                    return False
                self.watcher = threading.Thread(target=self._watch, daemon=True,
                    args=(self.room, run_id, time.monotonic() + ATTACH_SECONDS))
                self.watcher.start()
                return True
            self.closed.wait(.05)
        return False


def guarded_join(home, run_id: str, meeting_ref: str, start: str, number: str,
                 password: str | None, *, meeting: Meeting) -> str:
    """One in-flight or active meeting per worker. Never queue a second join."""
    if not meeting.lock.acquire(blocking=False):
        return "refused"
    try:
        if (meeting.closed.is_set() or meeting.audio is not None or not callable(meeting.send)
                or not callable(meeting.speech_observer) or not callable(meeting.mic_run)):
            return "refused"
        return _join(home, run_id, meeting_ref, start, number, password, meeting)
    finally:
        meeting.lock.release()


def _join(home, run_id, meeting_ref, start, number, password, meeting):
    """Worker-thread boundary. Only a fresh durable claim permits a handoff."""
    from .store import Store

    if not run_id:
        return "refused"
    # Worker owns settlement even if the requesting turn ends inside the helper.
    # Only the claim needs an active run, checked under its write lock.
    with Store(home) as store:
        if not floor_supported(store, run_id):
            return "refused"

        def active():
            return not meeting.closed.is_set() and store.run_get(run_id)["status"] == "running"

        try:
            if meeting.allowed is not None and meeting.allowed(store) is not True:
                return "refused"
            ready = readiness_rule(active)
            if not callable(ready):
                return "refused"
            audio = audio_session(number)
            if audio is None:
                return "refused"
            # Arm from this attempt's fresh baseline before claim and dispatch.
            # Only the returned observer may attest the post-entry window.
            observe = meeting.speech_observer(audio)
            if not callable(observe) or not active():
                return "refused"
        except Exception:
            return "refused"
        attempt = store.claim_join(run_id, meeting_ref, start, number)
        if not attempt:
            return "refused"

        if meeting.closed.is_set():
            return store.settle_join(attempt, "refused")
        leave = "unconfirmed"

        def cleanup():
            nonlocal leave
            leave = meeting._leave(audio)

        status = _enter(audio, number, password, active, ready, cleanup)
        if status == "dispatched":
            meeting.speech_failed.clear()
            meeting.audio = audio
            meeting.home = str(store.home.resolve())
            meeting.room = "stand-" + str(uuid.uuid4())
            meeting.attach_done = threading.Event()
            meeting.attempt = attempt
            try:
                meeting._bind_speech(run_id, observe)
                if meeting._attend(store, run_id, active):
                    # Dispatch is not settlement. Yield so Floor can attach.
                    return "dispatched"
            except Exception:
                pass
            meeting._finish("attach_failed")
            return "uncertain"
        if meeting.speech_observer is not None or meeting.mic_run is not None:
            logging.getLogger(__name__).warning("speech worker: entry_unverified")
        settled = store.settle_join(attempt, status, dialog=getattr(audio, "dialog", False))
        if status == "uncertain":
            store.audit_note("join.cleanup", attempt, dict(
                reason="entry_failed", end="not_requested", leave=leave))
        return settled
