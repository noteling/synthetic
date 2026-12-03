"""Owner-set public meeting appearance, separate from persona and private employee memory.

Only a small versioned drawing configuration crosses Floor. Reads are bounded and never create a file;
an absent or invalid configuration uses a deterministic color based on the permanent employee ID.
"""

import hashlib
import json
import os
import re
import stat
from pathlib import Path

FILE = "appearance.json"
VERSION = 1
MAX_BYTES = 1024
KEYS = frozenset(("v", "style", "accent"))
# All defaults remain visible against the renderer's dark background. Persisted IDs, not names, choose them.
PALETTE = ("#8B5CF6", "#0EA5E9", "#14B8A6", "#F59E0B", "#EC4899", "#6366F1", "#22C55E", "#F97316")


class AppearanceError(ValueError):
    """A safe diagnostic: never includes content from an invalid file."""


def path(home):
    return Path(home) / FILE


def validate(data):
    """Validate the public wire schema and return its canonical form; unknown fields are refused."""
    if not isinstance(data, dict) or set(data) != KEYS:
        raise AppearanceError("appearance.json must contain only v, style and accent")
    if type(data["v"]) is not int or data["v"] != VERSION:
        raise AppearanceError("appearance.json v must be 1")
    if data["style"] != "robot":
        raise AppearanceError("appearance.json style must be robot")
    accent = data["accent"]
    if not isinstance(accent, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", accent):
        raise AppearanceError("appearance.json accent must be a six-digit #RRGGBB color")
    return {"v": VERSION, "style": "robot", "accent": accent.upper()}


def default(employee_id):
    """The same permanent identity has the same default through rename, restart, and home relocation."""
    index = hashlib.sha256(str(employee_id).encode("utf-8")).digest()[0] % len(PALETTE)
    return {"v": VERSION, "style": "robot", "accent": PALETTE[index]}


def load(home):
    """Read the bounded appearance.json, or None when absent. Never returns arbitrary file content."""
    target = path(home)
    try:
        metadata = target.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise AppearanceError("appearance.json cannot be read")
    if not stat.S_ISREG(metadata.st_mode):
        raise AppearanceError("appearance.json must be a regular file, not a symlink or device")
    try:
        # No following a swapped symlink; NONBLOCK also prevents a replaced FIFO from hanging Floor before fstat.
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(str(target), flags), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise AppearanceError("appearance.json must be a regular file, not a symlink or device")
            raw = stream.read(MAX_BYTES + 1)
    except OSError:
        raise AppearanceError("appearance.json cannot be read")
    if len(raw) > MAX_BYTES:
        raise AppearanceError("appearance.json exceeds the 1024-byte limit")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise AppearanceError("appearance.json is not valid UTF-8 JSON")
    return validate(data)


def describe(home, employee_id):
    """Effective public appearance plus safe status. A malformed override never prevents a meeting."""
    try:
        value = load(home)
    except AppearanceError as error:
        return {"configured": True, "valid": False, "source": "default", "appearance": default(employee_id),
                "warning": str(error)}
    return {"configured": value is not None, "valid": True, "source": FILE if value is not None else "default",
            "appearance": value if value is not None else default(employee_id)}


def effective(home, employee_id):
    """The only appearance object sent to Stand: three validated public fields, never the diagnostic."""
    return describe(home, employee_id)["appearance"]


def _identity_id(home):
    # sqlro never creates or migrates a home; appearance show/set on a nonexistent home leaves it alone.
    import sqlite3
    from .byline import identity
    try:
        return identity(home)[1]
    except (OSError, ValueError, sqlite3.Error):
        raise AppearanceError("No readable employee identity; initialize the employee before choosing an appearance")


def show(home):
    return describe(home, _identity_id(home))


def set_config(home, accent):
    from . import authority
    from .byline import _atomic_write
    authority.owner_only("appearance set")
    employee_id = _identity_id(home)
    config = validate({"v": VERSION, "style": "robot", "accent": accent})
    _atomic_write(path(home), json.dumps(config, sort_keys=True) + "\n", 0o600)
    authority.audit(str(home), "appearance.set", {"what": "appearance set", "actor": "owner",
                                                "appearance": config})
    return describe(home, employee_id)


def reset(home):
    from . import authority
    authority.owner_only("appearance reset")
    employee_id = _identity_id(home)
    target = path(home)
    existed = os.path.lexists(str(target))
    if existed:
        target.unlink()
    authority.audit(str(home), "appearance.reset", {"what": "appearance reset", "actor": "owner",
                                                  "removed": existed})
    return dict(describe(home, employee_id), removed=existed)
