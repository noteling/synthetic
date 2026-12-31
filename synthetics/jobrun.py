"""#180 slice 3: the detached job wrapper (`python -m synthetics.jobrun DIR`). Started by `synthetics job start`.

It forks once so the starter can return, leaves the starter's session (setsid), and from then on is reparented to
PID 1: brain._stop_group at session end snapshots descendants of the CLI and never reaches it. It runs DIR/cmd.json's
argv in its own process group with stdout and stderr to DIR/log.txt (created exclusively: a log is never
overwritten), writes DIR/started.json (its pid + ps lstart, against pid reuse) before the starter returns, and on
exit writes DIR/exit.json atomically. It never opens the Store. The environment is passed through unchanged, so a
job keeps the session's SYNTHETICS_SESSION_RUN and SYNTHETICS_HOME, and the Store refuses that run once it ended."""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def proc_lstart(pid):
    """The process start time as `ps -o lstart=` prints it, or None when no such process exists."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=10)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    text = " ".join(out.stdout.split())
    return text or None


def write_atomic(path, data):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w") as handle:
        json.dump(data, handle, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _killpg(pgid, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def supervise(job_dir):
    job_dir = Path(job_dir)
    spec = json.loads((job_dir / "cmd.json").read_text())
    max_seconds = float(spec["max_seconds"])
    grace = float(spec.get("grace", 10))
    tick = float(spec.get("tick", 0))  # #178: a watch waits for days, so it looks at its command less often
    stopping = []

    def on_term(signum, frame):
        stopping.append(signum)

    signal.signal(signal.SIGTERM, on_term)
    log = os.open(str(job_dir / "log.txt"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    started_at = now()
    child = subprocess.Popen(spec["argv"], cwd=spec.get("cwd") or None, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=log, start_new_session=True)
    os.close(log)
    try:
        write_atomic(job_dir / "started.json", {"pid": os.getpid(), "lstart": proc_lstart(os.getpid()),
                                                "child_pid": child.pid, "child_lstart": proc_lstart(child.pid),
                                                "started_at": started_at})
        reason, deadline, killed_at = "exited", time.monotonic() + max_seconds, None
        while True:
            try:
                rc = child.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                if tick and killed_at is None and not stopping:
                    time.sleep(tick)
            if killed_at is None and (stopping or time.monotonic() >= deadline):
                reason = "stopped" if stopping else "timeout"
                _killpg(child.pid, signal.SIGTERM)
                killed_at = time.monotonic()
            elif killed_at is not None and time.monotonic() - killed_at >= grace:
                _killpg(child.pid, signal.SIGKILL)
                killed_at = float("inf")
    except BaseException:
        # Without this wrapper nothing enforces the time limit (and without started.json nobody knows the pid).
        if child.poll() is None:
            _killpg(child.pid, signal.SIGKILL)
            child.wait()
        raise
    if reason != "exited":
        _killpg(child.pid, signal.SIGKILL)  # leftovers in the group after its leader exited
    write_atomic(job_dir / "exit.json", {"rc": rc if rc >= 0 else None, "signal": -rc if rc < 0 else None,
                                         "reason": reason, "started_at": started_at, "ended_at": now()})
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python -m synthetics.jobrun DIR", file=sys.stderr)
        return 2
    if os.fork() != 0:
        os._exit(0)  # the starter waits for this exit; the grandchild below is reparented to PID 1
    os.setsid()
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    try:
        return supervise(argv[0])
    except BaseException as exc:  # never silent: leave a reason where due_events can read it
        try:
            write_atomic(Path(argv[0]) / "exit.json", {"rc": None, "signal": None, "reason": "wrapper_error",
                                                       "error": repr(exc)[:500], "ended_at": now()})
        except OSError:
            pass
        return 1


if __name__ == "__main__":
    os._exit(main() or 0)
