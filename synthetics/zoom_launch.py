"""One bounded macOS Zoom handoff, independent of browser state."""
from __future__ import annotations

import re
import subprocess
import sys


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


def audio_session(number: str):
    """Unavailable until Noteling can bind and verify every operation.

    A provider must take a pre-dispatch baseline, target only a new meeting
    matching number, bound all waits and never retry a possible press.
    Even leave must refuse an ambiguous or lost binding.
    """
    return None


def _enter(audio, number, password, active):
    try:
        outcome = launch_zoom(number, password)
        if outcome == "refused":
            return "refused"
        if (outcome == "dispatched" and active()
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
        audio.leave()
    except Exception:
        pass
    return "uncertain"


def guarded_join(home, run_id: str, meeting_ref: str, start: str, number: str,
                 password: str | None) -> str:
    """Worker-thread boundary. Only a fresh durable claim permits a handoff."""
    from .store import Store

    if not run_id:
        return "refused"
    # Worker owns settlement even if the requesting turn ends inside the helper.
    # Only the claim needs an active run, checked under its write lock.
    with Store(home) as store:
        try:
            audio = audio_session(number)
            if audio is None:
                return "refused"
        except Exception:
            return "refused"
        attempt = store.claim_join(run_id, meeting_ref, start, number)
        if not attempt:
            return "refused"
        status = _enter(audio, number, password,
                        lambda: store.run_get(run_id)["status"] == "running")
        return store.settle_join(attempt, status)
