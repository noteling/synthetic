"""Desk inbound media validation. Decode only in the dedicated bridge process."""
import re
import sys
import unicodedata

from . import imagefile

SUFFIX = {"image/png": "png", "image/jpeg": "jpg", "application/pdf": "pdf",
          "text/plain": "txt", "text/markdown": "md", "text/csv": "csv",
          "application/octet-stream": "bin"}


class Unsupported(ValueError):
    pass


def safe_name(name):
    return (isinstance(name, str) and name.strip() not in ("", ".", "..") and len(name) <= 160
            and not any(c in "/\\:" or unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp")
                        for c in name) and len(name.encode()) <= 160)


def validate(name, mime, data):
    if not safe_name(name):
        raise ValueError("Invalid attachment name.")
    if mime == "application/octet-stream":
        return  # Opaque even when the name or bytes suggest a known format.
    if mime in ("text/plain", "text/markdown", "text/csv"):
        try:
            text = data.decode()
        except UnicodeError:
            pass
        else:
            if not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]", text):
                return
    elif mime == "application/pdf":
        if re.match(rb"%PDF-\d\.\d\s", data) and data.rstrip().endswith(b"%%EOF"):
            return  # Opaque download, never interpreted as a document here.
    elif mime in ("image/png", "image/jpeg"):
        try:
            info = imagefile.sniff(data)
        except imagefile.ImageError:
            pass
        else:
            if mime == "image/" + info["type"] and _decode(data, info):
                return
    raise Unsupported("Unsupported attachment type or contents.")


def _decode(data, info):
    """Require a complete single image. Force decoding now (ImageIO is lazy).
    Use the platform decoder on Desk's macOS host; no header-only fallback.
    """
    if sys.platform != "darwin":
        return False
    from contextlib import ExitStack
    from ctypes import CDLL, c_void_p as ptr, c_long, c_char_p, c_size_t, c_int, byref

    lib = CDLL("/System/Library/Frameworks/ImageIO.framework/ImageIO")

    def api(name, result, *args):
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
        return fn

    release = api("CFRelease", None, ptr)
    with ExitStack() as stack:
        def own(value):
            if not value:
                raise Unsupported("Image decoding failed.")
            stack.callback(release, value)
            return value

        raw = own(api("CFDataCreate", ptr, ptr, c_char_p, c_long)(None, data, len(data)))
        source = own(api("CGImageSourceCreateWithData", ptr, ptr, ptr)(raw, None))
        if api("CGImageSourceGetCount", c_size_t, ptr)(source) != 1:
            return False
        key = ptr.in_dll(lib, "kCGImageSourceShouldCacheImmediately")
        yes = ptr.in_dll(lib, "kCFBooleanTrue")
        options = own(api("CFDictionaryCreate", ptr, ptr, ptr, ptr, c_long, ptr, ptr)(
            None, byref(key), byref(yes), 1, None, None))
        image = own(api("CGImageSourceCreateImageAtIndex", ptr, ptr, c_size_t, ptr)(source, 0, options))
        return (api("CGImageSourceGetStatusAtIndex", c_int, ptr, c_size_t)(source, 0) == 0
                and api("CGImageGetWidth", c_size_t, ptr)(image) == info["width"]
                and api("CGImageGetHeight", c_size_t, ptr)(image) == info["height"])
