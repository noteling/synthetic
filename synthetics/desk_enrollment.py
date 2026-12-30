"""Server-side enrollment. The launcher pins the exact approved file, not just its owner."""
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Member:
    home: Path
    employee: str
    slot: str
    digest: str
    owner_questions: bool = None  # absent only in v1


@dataclass(frozen=True)
class Enrollment:
    human: str
    generation: str
    members: tuple


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _exists(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def load(root, pin):
    """None means explicitly legacy; invalid, missing or drifting state raises.

    A member whose folder is gone is left out: one deleted folder must not hide the others."""
    root = Path(root).resolve(strict=True)
    state = root / "answer-desk"
    path = state / "enrollment.json"
    if state.is_symlink() or _exists(state / "maintenance"):
        raise ValueError
    if pin is None:
        if _exists(path):
            raise ValueError
        return None
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError
    return parse(root, raw)


def absent(home):
    """True only when nothing, or a link, has this name. A folder we can't look at isn't absent."""
    try:
        return stat.S_ISLNK(home.lstat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return True


def parse(root, raw):
    """The list these exact bytes describe, for a resolved root. Raises on anything invalid."""
    state = root / "answer-desk"
    doc = json.loads(raw.decode("utf8"), object_pairs_hook=_unique)
    if (not isinstance(doc, dict) or set(doc) != {"v", "human", "generation", "homes"}
            or type(doc["v"]) is not int or doc["v"] not in (1, 2)
            or not isinstance(doc["human"], str) or not doc["human"].strip()
            or not re.fullmatch("[0-9a-f]{32}", doc["generation"])
            or not isinstance(doc["homes"], list) or not doc["homes"]):
        raise ValueError
    patterns = dict(home=r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", employee=r"employee-[0-9a-f]{32}",
                    slot=r"[0-9a-f]{32}", digest=r"[0-9a-f]{64}")
    seen = {k: set() for k in patterns}
    members = []
    expected = set(patterns)
    if doc["v"] == 2:
        expected.add("owner_questions")
    for row in doc["homes"]:
        if not isinstance(row, dict) or row.keys() != expected:
            raise ValueError
        if doc["v"] == 2 and type(row["owner_questions"]) is not bool:
            raise ValueError
        for key, pattern in patterns.items():
            value = row[key]
            if not re.fullmatch(pattern, value) or value in seen[key]:
                raise ValueError
            seen[key].add(value)
        home = root / row["home"]
        if absent(home):
            continue
        if not home.is_dir() or home.samefile(state) or any(
                home.samefile(m.home) for m in members):
            raise ValueError
        members.append(Member(home, row["employee"], row["slot"], row["digest"], row.get("owner_questions")))
    if not members:
        raise ValueError
    return Enrollment(doc["human"], doc["generation"], tuple(members))
