"""Dry inspection only. Bundle data never supplies executable code or paths."""

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
import unicodedata
from contextlib import ExitStack

_LIMITS = {"manifest.json": 8192, "evidence.txt": 65536}
_FIELDS = {"v", "artifact", "operation", "contributors", "expires", "evidence_sha256"}
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _digest(files):
    h = hashlib.sha256(b"steward-v1\0")
    for name, (mode, data) in sorted(files.items()):
        h.update(len(name).to_bytes(8, "big"))
        h.update(name.encode("ascii"))
        h.update(mode.to_bytes(8, "big"))
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)
    return h.hexdigest()


def _require(ok):
    if not ok:
        raise ValueError


def _metadata(s):
    # atime may change because we just read the file.
    return (s.st_dev, s.st_ino, s.st_uid, s.st_gid, s.st_mode, s.st_nlink,
            s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _listing(fd):
    # A fresh descriptor gives us an independent directory offset.
    directory = os.open(".", _READ | os.O_DIRECTORY, dir_fd=fd)
    try:
        with os.scandir(directory) as entries:
            names = set()
            for entry in entries:
                _require(entry.name in _LIMITS and entry.name not in names)
                names.add(entry.name)
            _require(names == _LIMITS.keys())
    finally:
        os.close(directory)


def _read(root, uid, artifact, *, staged_fd=None):
    # Hold every descriptor until the final check so inodes can't be
    # recycled underneath the comparison. This is not an atomic snapshot.
    with ExitStack() as stack:
        chain = []

        def acquire(parent, name, limit=None):
            before = os.stat(name, dir_fd=parent, follow_symlinks=False)
            _require(before.st_uid == uid)
            flags = _READ
            if limit is None:
                _require(stat.S_ISDIR(before.st_mode))
                if parent is not None:
                    _require(stat.S_IMODE(before.st_mode) == 0o700)
                flags |= os.O_DIRECTORY
            else:
                _require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1)
                _require(stat.S_IMODE(before.st_mode) == (0o600 if staged_fd is None else 0o400))
                _require(0 < before.st_size <= limit)
            fd = os.open(name, flags, dir_fd=parent)
            stack.callback(os.close, fd)
            expected = _metadata(before)
            _require(_metadata(os.fstat(fd)) == expected)
            chain.append((parent, name, fd, expected))
            return fd, before

        if staged_fd is None:
            folder, _ = acquire(None, root)
            for child in (".synthetics-steward", "inbox", artifact):
                folder, _ = acquire(folder, child)
        else:
            folder = staged_fd
            initial = os.fstat(folder)
            _require(initial.st_uid == uid and stat.S_ISDIR(initial.st_mode)
                     and stat.S_IMODE(initial.st_mode) == 0o500)
        _listing(folder)
        files = {}
        for name, limit in _LIMITS.items():
            fd, info = acquire(folder, name, limit)
            data = os.read(fd, info.st_size + 1)
            _require(len(data) == info.st_size)
            files[name] = stat.S_IMODE(info.st_mode), data
        _listing(folder)
        for parent, name, fd, expected in reversed(chain):
            _require(_metadata(os.fstat(fd)) == expected)
            _require(_metadata(os.stat(name, dir_fd=parent, follow_symlinks=False)) == expected)
        if staged_fd is not None:
            _require(_metadata(initial) == _metadata(os.fstat(folder)))
        return files


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _manifest(data, artifact, sha):
    m = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    _require(isinstance(m, dict) and m.keys() == _FIELDS)
    _require(type(m["v"]) is int and m["v"] == 1)
    _require(m["artifact"] == artifact and m["operation"] == "meetings.mkdir")
    _require(m["evidence_sha256"] == sha)
    people = m["contributors"]
    _require(isinstance(people, list) and 1 <= len(people) <= 16)
    _require(all(re.fullmatch(r"employee-[a-f0-9]{32}", person) for person in people))
    _require(len(set(people)) == len(people))
    expires = m["expires"]
    _require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", expires))
    return m, dt.datetime.fromisoformat(expires[:-1]).replace(tzinfo=dt.timezone.utc)


def inspect_bundle(artifact, *, root=None, clock=None):
    """root and clock are internal test seams, never command options."""
    if not re.fullmatch(r"[0-9a-f]{32}", artifact):
        return {"error": "invalid_id"}
    try:
        uid = os.geteuid()
        _require(uid != 0)
        if root is None:
            root = Path(pwd.getpwuid(uid).pw_dir)
        _require(root.is_absolute() and root.lstat().st_uid == uid)
    except (KeyError, OSError, ValueError):
        return {"error": "unsafe_account"}
    try:
        files = _read(root, uid, artifact)
    except (OSError, ValueError):
        return {"error": "unsafe_bundle"}
    evidence = files["evidence.txt"][1]
    try:
        _require(all(c == "\n" or unicodedata.category(c) not in {"Cc", "Cf"}
                     for c in evidence.decode("utf-8")))
    except ValueError:
        return {"error": "invalid_evidence"}
    sha = hashlib.sha256(evidence).hexdigest()
    try:
        m, expires = _manifest(files["manifest.json"][1], artifact, sha)
    except (ValueError, TypeError, RecursionError):
        return {"error": "invalid_manifest"}
    if expires <= (clock or _now)():
        return {"error": "expired"}
    return {
        "artifact": artifact, "dry_run": True, "approved": False, "digest": _digest(files),
        "claimed_contributors": m["contributors"], "expires": m["expires"],
        "evidence": {"name": "evidence.txt", "bytes": len(evidence), "sha256": sha},
        "operation": "meetings.mkdir", "target": "account home/Synthetics-meetings",
        "effect": "Create directory 0700 only if absent; no contents access or removal.",
        "requires": ["account home", "installed runtime and policy pins"],
        "precheck": "Owned real directory 0700 is a no-op; refuse links, mismatch or race.",
        "postcheck": "Independently verify owner, real directory and mode 0700.",
        "verified_provenance": False, "checks_performed": False,
    }
