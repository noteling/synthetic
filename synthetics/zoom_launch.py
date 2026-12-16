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
