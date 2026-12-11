"""Reap test Postgres clusters left behind by test processes that died (tests/pgcluster.py; storage P5c).

Every cluster tests/pgcluster.py starts lives in /tmp/<prefix>XXXX (prefix from SYNTHETICS_TEST_PG_PREFIX, default
"spg") and has an owner.json written before initdb: {pid, started, created}, where started is that process's start
time as `ps -o lstart=` prints it. A cluster is reaped (pg_ctl stop -m immediate, then the directory removed) only
when its owner is gone:
- owner.json's pid is not running, or it runs with another start time (the pid was reused by another process);
- or there is no readable owner.json and the directory is older than --older-hours (default 6).
It is never reaped by its name alone. Only real directories owned by the current user are looked at: a symlink is
skipped (it could point at someone else's data) and so is another user's directory, each with the reason printed.

    python -m tests.pgreap [--prefix spgv] [--older-hours 6] [--apply]

Without --apply it is a dry run: it prints what it would do and changes nothing. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone

PREFIX_ENV = "SYNTHETICS_TEST_PG_PREFIX"
DEFAULT_PREFIX = "spg"
OWNER_FILE = "owner.json"
_PREFIX_RE = re.compile(r"^[a-z]{1,6}$")


def prefix(value: str | None = None) -> str:
    """The cluster directory prefix: ``value``, else $SYNTHETICS_TEST_PG_PREFIX, else "spg". 1-6 lowercase letters,
    so it can never name a path outside /tmp or match by wildcard."""
    if value is None:
        value = os.environ.get(PREFIX_ENV, DEFAULT_PREFIX)
    if not _PREFIX_RE.match(value):
        raise RuntimeError("%s must be 1-6 lowercase letters (a-z), not %r" % (PREFIX_ENV, value))
    return value


def process_start(pid: int) -> str | None:
    """The process's start time as `ps -o lstart=` prints it, or None when no such process runs."""
    try:
        res = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    except OSError:
        return None
    out = " ".join(res.stdout.split())
    return out if res.returncode == 0 and out else None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it runs, as another user
    return True


def write_owner(root: str, pid: int | None = None) -> dict:
    """Write <root>/owner.json naming the process that owns the cluster (default: this one)."""
    pid = os.getpid() if pid is None else pid
    rec = {"pid": pid, "started": process_start(pid),
           "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    path = os.path.join(root, OWNER_FILE)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(rec, fh)
    return rec


def _read_owner(root: str):
    try:
        with open(os.path.join(root, OWNER_FILE), encoding="utf-8") as fh:
            rec = json.load(fh)
        return rec if isinstance(rec, dict) and isinstance(rec.get("pid"), int) else None
    except (OSError, ValueError):
        return None


def verdict(path: str, *, uid: int, older_hours: float, now: float) -> tuple[str, str]:
    """("keep" | "reap" | "skip", reason) for one directory entry."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        return "skip", "cannot stat (%s)" % type(exc).__name__
    if stat.S_ISLNK(st.st_mode):
        return "skip", "a symlink: never followed (it could point at another cluster or another user's data)"
    if not stat.S_ISDIR(st.st_mode):
        return "skip", "not a directory"
    if st.st_uid != uid:
        return "skip", "owned by uid %d, not this user (uid %d)" % (st.st_uid, uid)
    has_owner = os.path.exists(os.path.join(path, OWNER_FILE))
    if not has_owner and not os.path.isdir(os.path.join(path, "data")):
        return "skip", "not a test cluster (no data/ and no %s)" % OWNER_FILE
    rec = _read_owner(path) if has_owner else None
    if rec is not None:
        pid = rec["pid"]
        if not _alive(pid):
            return "reap", "owner pid %d is gone" % pid
        started = process_start(pid)
        if started is None:
            return "reap", "owner pid %d is gone" % pid
        if started != rec.get("started"):
            return "reap", "pid %d runs with another start time (%s, recorded %s): reused" % (
                pid, started, rec.get("started"))
        return "keep", "owner pid %d is running" % pid
    age = (now - st.st_mtime) / 3600.0
    why = "no readable %s" % OWNER_FILE
    if age > older_hours:
        return "reap", "%s and %.1f h old (> %g h)" % (why, age, older_hours)
    return "keep", "%s, only %.1f h old (<= %g h)" % (why, age, older_hours)


def scan(tmp: str, pfx: str, *, uid: int | None = None, older_hours: float = 6.0, now: float | None = None):
    """[(path, action, reason)] for the entries of ``tmp`` whose name starts with ``pfx``."""
    pfx = prefix(pfx)
    uid = os.getuid() if uid is None else uid
    now = time.time() if now is None else now
    out = []
    for name in sorted(os.listdir(tmp)):
        if name.startswith(pfx):
            path = os.path.join(tmp, name)
            action, reason = verdict(path, uid=uid, older_hours=older_hours, now=now)
            out.append((path, action, reason))
    return out


def reap(path: str, bindir: str | None) -> None:
    data = os.path.join(path, "data")
    if os.path.exists(os.path.join(data, "postmaster.pid")):
        if not bindir:
            raise RuntimeError("%s has a running server; --bindir or SYNTHETICS_TEST_PG_BIN names pg_ctl" % path)
        subprocess.run([os.path.join(bindir, "pg_ctl"), "-D", data, "-m", "immediate", "-w", "stop"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    shutil.rmtree(path, True)


def main(argv=None, *, uid: int | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tests.pgreap", description=__doc__.split("\n\n")[0])
    ap.add_argument("--prefix", default=None, help="cluster name prefix (default $%s or spg)" % PREFIX_ENV)
    ap.add_argument("--older-hours", type=float, default=6.0,
                    help="reap a cluster without owner.json only when older than this (default 6)")
    ap.add_argument("--apply", action="store_true", help="act; without it, a dry run")
    ap.add_argument("--bindir", default=os.environ.get("SYNTHETICS_TEST_PG_BIN"), help="directory with pg_ctl")
    ap.add_argument("--tmp", default="/tmp", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    try:
        pfx = prefix(args.prefix)
    except RuntimeError as exc:
        print("pgreap: %s" % exc, file=sys.stderr)
        return 2
    rc = 0
    for path, action, reason in scan(args.tmp, pfx, uid=uid, older_hours=args.older_hours):
        if action == "reap" and args.apply:
            try:
                reap(path, args.bindir)
                print("reaped %s: %s" % (path, reason))
            except Exception as exc:  # report and go on with the next cluster
                print("FAILED %s: %s (%s)" % (path, reason, exc))
                rc = 1
        elif action == "reap":
            print("would reap %s: %s" % (path, reason))
        else:
            print("%s %s: %s" % (action, path, reason))
    return rc


if __name__ == "__main__":
    sys.exit(main())
