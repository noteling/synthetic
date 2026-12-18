"""Local Codex hires. A manager requests; only the installed owner runner can consume.

The manager's audit is the queue. Never take a path, command or route from a
hire record. The owner supplies a manifest pin independently of either home.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import authority, hire, profiles, roster
from .sqlro import connect_ro

REQUEST = "authority.hire.request"
FIELDS = {"release", "executable", "manager", "sha256", "peers", "expires"}


def _check(ok, step):
    if not ok:
        raise hire.HireError("hire_" + step, "stopped at " + step)


def _unique(items):
    data = dict(items)
    _check(len(items) == len(data), "profile")
    return data


def _active(state, employee):
    person = state["people"].get(employee, {})
    return person.get("kind") == "employee" and not person.get("retired")


def profile(manager, actor, key, state, pin=None):
    _check(isinstance(key, str) and re.fullmatch("[a-z][a-z0-9-]{0,47}", key), "profile")
    path = roster.company_path(manager.parent).with_name("hire-profiles.json")
    try:
        _check(path.resolve() == path, "profile")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            meta = os.fstat(fd)
            _check(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
                   and not meta.st_mode & 0o077 and meta.st_nlink == 1, "profile")
            raw = f.read(65537)
        digest = hashlib.sha256(raw).hexdigest()
        _check(len(raw) <= 65536 and (pin is None or digest == pin), "profile")
        data = json.loads(raw.decode(), object_pairs_hook=_unique)
        p = data[key]
        _check(isinstance(p, dict) and set(p) == FIELDS and p["manager"] == actor, "profile")
        for field in FIELDS - {"peers"}:
            _check(isinstance(p[field], str), "profile")
        exe = Path(p["executable"])
        _check(exe.is_absolute() and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", p["release"])
               and exe.parts[-4:] == ("releases", p["release"], "bin", "codex")
               and re.fullmatch("[0-9a-f]{64}", p["sha256"]), "profile")
        peers = p["peers"]
        _check(isinstance(peers, list) and actor in peers and len(peers) == len(set(peers))
               and all(isinstance(i, str) and _active(state, i) for i in peers), "roster")
        until = datetime.strptime(p["expires"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        _check(datetime.now(timezone.utc) < until, "profile_expired")
        return digest, p
    except hire.HireError:
        raise
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        raise hire.HireError("hire_profile", "missing or invalid owner executor profile") from None


def enqueue(store, warrant, target, record):
    """Final publication after provisioning, fenced by the manager's still-active grant."""
    data = dict(record, directory=target.name)

    def publish():
        authority.attach(store.db, warrant)
        try:
            with store._tx():
                authority.recheck(store.db, warrant)
                store._audit(REQUEST, record["employee"], data)
        finally:
            authority.detach(store.db, warrant)
    authority.fenced(warrant, publish)


def _fresh(target, employee, agents, request, staged):
    role_hash = request["role_sha256"]
    meta = target.stat()
    _check(meta.st_uid == os.getuid() and not meta.st_mode & 0o077, "fresh")
    allowed = {"state.sqlite3", "state.sqlite3-shm", "state.sqlite3-wal", "humans.json", "hire.json"}
    if role_hash:
        allowed.add(profiles.FILE)
    files, channels = staged or ({}, [])
    allowed.update(files)
    workspace = target / "workspace"
    _check(not os.path.lexists(hire.worker_plist(employee, agents)) and workspace.is_dir()
           and not workspace.is_symlink() and not any(workspace.iterdir()), "fresh")
    for file in target.iterdir():
        if file != workspace:
            meta = file.lstat()
            _check(file.name in allowed and stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1, "fresh")
    for name, raw in files.items():
        _check((target / name).read_bytes() == raw, "fresh")
    if role_hash:
        _check(hashlib.sha256(profiles.path(target).read_bytes()).hexdigest() == role_hash, "fresh")
    _check(authority.home_identity(target) == employee, "fresh")
    with closing(connect_ro(target / "state.sqlite3")) as db:
        rows = db.execute("SELECT data FROM audit WHERE action=? LIMIT 2",
                          (hire.RECEIPT[hire.HIRE],)).fetchall()
        _check(len(rows) == 1, "fresh")
        receipt = json.loads(rows[0][0])
        expected = dict(actor=request["hired_by"], run=request["run"], delegation=request["delegation"],
                        target=employee, home=str(target), action=hire.HIRE)
        _check(isinstance(receipt, dict) and all(receipt.get(k) == v for k, v in expected.items()), "fresh")
        _check([json.loads(r[0]) for r in db.execute("SELECT data FROM channels")] == channels, "fresh")
        for table in ("runs", "runtime_requests", "launch_ops"):
            _check(not db.execute("SELECT 1 FROM " + table + " LIMIT 1").fetchone(), "fresh")


def preflight(manager, employee, pin, *, agents, staged=None):
    """Read-only plan, NOT a claim or authorization to retry. No process invocation."""
    _check(authority.SESSION_ENV not in os.environ, "session")
    _check(agents and Path(agents).is_absolute(), "fresh")
    manager = Path(manager)
    _check(manager.is_absolute() and manager.resolve() == manager and pin, "profile")
    step = "request"
    try:
        with closing(connect_ro(manager / "state.sqlite3")) as db:
            rows = db.execute("SELECT data FROM audit WHERE action=? AND record_id=? LIMIT 2",
                              (REQUEST, employee)).fetchall()
        _check(len(rows) == 1, step)
        request = json.loads(rows[0][0])
        actor = authority.home_identity(manager)
        _check(actor and request["employee"] == employee and request["hired_by"] == actor
               and request["state"] == "requested" and request["version"] == 2, step)
        directory = request.pop("directory")
        _check(re.fullmatch("[a-z0-9][a-z0-9-]*", directory) and directory != "company", step)
        target = manager.parent / directory
        step = "roster"
        state = roster.company_state_for_home(manager)
        _check(actor != employee and _active(state, employee) and _active(state, actor), step)
        step = "grant"
        grant = authority.covering(state, actor, hire.HIRE, lambda scope: True)
        _check(grant and grant["id"] == request["delegation"], step)
        source = grant["sources"][0]
        _check(Path(source["home"]).resolve() == manager, step)
        step = "profile"
        digest, p = profile(manager, actor, request["executor_profile"], state, pin)
        _check(digest == request["manifest_sha256"] and employee not in p["peers"], step)
        step = "executor"
        exe = Path(p["executable"])
        _check(exe.resolve() == exe and exe.is_file() and os.access(exe, os.X_OK), step)
        sha = hashlib.sha256()
        with exe.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                sha.update(chunk)
        _check(sha.hexdigest() == p["sha256"], step)
        step = "fresh"
        _check(target.resolve() == target and target.is_dir(), step)
        _fresh(target, employee, agents, request, staged)
        _check(authority.humans_now(target)[0] == source["humans_sha256"], step)
        step = "request"
        record = hire.read_record(target)
        _check(record and all(record.get(k) == v for k, v in request.items()), step)
        return dict(p, employee=employee, home=str(target), delegation=grant["id"], manifest_sha256=digest)
    except hire.HireError:
        raise
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        raise hire.HireError("hire_" + step, "cannot verify " + step) from None
