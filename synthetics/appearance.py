"""Owner-set public meeting appearance, separate from persona and private employee memory.

Only a small versioned drawing configuration crosses Floor. Reads are bounded and never create a file;
an absent or invalid configuration uses a deterministic illustrated human preset and accent based on the
permanent employee ID. Explicit version-1 robot configurations remain unchanged.
"""

import hashlib
import json
import os
import re
import stat
from pathlib import Path

FILE = "appearance.json"
VERSION = 2
ROBOT_VERSION = 1
MAX_BYTES = 1024
ROBOT_KEYS = frozenset(("v", "style", "accent"))
HUMAN_KEYS = frozenset(("v", "style", "preset", "accent"))
PRESETS = ("portrait-01", "portrait-02", "portrait-03")
# All defaults remain visible against the renderer's dark background. Persisted IDs, not names, choose them.
PALETTE = ("#8B5CF6", "#0EA5E9", "#14B8A6", "#F59E0B", "#EC4899", "#6366F1", "#22C55E", "#F97316")


class AppearanceError(ValueError):
    """A safe diagnostic: never includes content from an invalid file."""


def path(home):
    return Path(home) / FILE


def validate(data):
    """Validate the public wire schema and return its canonical form; unknown fields are refused."""
    if not isinstance(data, dict):
        raise AppearanceError("appearance.json must be a versioned public appearance object")
    version = data.get("v")
    if type(version) is not int or version not in (ROBOT_VERSION, VERSION):
        raise AppearanceError("appearance.json v must be 1 (robot) or 2 (human)")
    if version == ROBOT_VERSION:
        if set(data) != ROBOT_KEYS or data["style"] != "robot":
            raise AppearanceError("version-1 appearance must contain only v, style robot and accent")
    elif set(data) != HUMAN_KEYS or data["style"] != "human" or data["preset"] not in PRESETS:
        raise AppearanceError("version-2 appearance must contain only v, style human, a supported portrait preset and accent")
    accent = data["accent"]
    if not isinstance(accent, str) or not re.fullmatch(r"#[0-9A-Fa-f]{6}", accent):
        raise AppearanceError("appearance.json accent must be a six-digit #RRGGBB color")
    if version == ROBOT_VERSION:
        return {"v": ROBOT_VERSION, "style": "robot", "accent": accent.upper()}
    return {"v": VERSION, "style": "human", "preset": data["preset"], "accent": accent.upper()}


def default(employee_id):
    """The same permanent identity has the same default through rename, restart, and home relocation."""
    digest = hashlib.sha256(str(employee_id).encode("utf-8")).digest()
    return {"v": VERSION, "style": "human", "preset": PRESETS[digest[1] % len(PRESETS)],
            "accent": PALETTE[digest[0] % len(PALETTE)]}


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
    """The only appearance object sent to Stand: validated versioned public fields, never the diagnostic."""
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


def set_config(home, accent=None, style=None, preset=None):
    from . import authority
    from .byline import _atomic_write
    authority.owner_only("appearance set")
    employee_id = _identity_id(home)
    if accent is None and style is None and preset is None:
        raise AppearanceError("appearance set needs at least one of --style, --preset or --accent")
    if style == "robot" and preset is not None:
        raise AppearanceError("--preset is only for a human appearance; omit it with --style robot")
    current = effective(home, employee_id)
    chosen_style = style if style is not None else ("human" if preset is not None else current["style"])
    chosen_accent = current["accent"] if accent is None else accent
    if chosen_style == "robot":
        config = validate({"v": ROBOT_VERSION, "style": "robot", "accent": chosen_accent})
    else:
        chosen_preset = preset if preset is not None else current.get("preset", default(employee_id)["preset"])
        config = validate({"v": VERSION, "style": chosen_style, "preset": chosen_preset, "accent": chosen_accent})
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
