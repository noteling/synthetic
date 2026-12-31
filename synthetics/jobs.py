"""#180 slice 3: runtime-managed detached jobs (docs/jobs.md).

`synthetics job start --work W [--label L] [--max-seconds N] [--wait] -- CMD...` is run by a session through its Bash
tool. It is session-only and refuses work that is not this home's own open, non-routine work. It double-forks
synthetics.jobrun, returns only after the wrapper wrote DIR/started.json (pid + lstart), and records a `jobs` row.
Store.due_events settles a job: exit.json present -> exited/stopped, wrapper gone or its pid reused -> lost. Either way
a private job_exit event wakes the work. `job start` first settles jobs that already wrote exit.json (same path), so an
exited job never holds one of the MAX_RUNNING slots; only due_events decides a job is lost. `job stop` checks pid + lstart against the record; it never kills by pattern.
"""

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from .brain import stop_git_above_home
from .jobrun import proc_lstart
from .store import Store, timestamp

DEFAULT_SECONDS = 7200
CAP_SECONDS = 21600   # Codex ruling (c), event-17aa94ed: raised later only if a real job needs more
MAX_RUNNING = 4
TAIL_LINES = 20
TAIL_BYTES = 2048
START_TIMEOUT = 15.0
LABEL_MAX = 120


def _session(home, env):
    """The calling session's run id. Refuses outside a session, a foreign home, or a run that is not running."""
    from . import authority
    env = os.environ if env is None else env
    try:
        a = authority.actor(env)
    except authority.AuthorityError as exc:
        raise ValueError("job: %s" % exc)
    if a.get("owner"):
        raise ValueError("job start/stop is for an employee session (SYNTHETICS_SESSION_RUN is not set); "
                         "operators run long commands themselves.")
    if Path(a["home"]).resolve() != Path(home).expanduser().resolve():
        raise ValueError("job: --home %s is not this session's home %s." % (home, a["home"]))
    return a["run"]


def start(home, work_id, argv, label=None, max_seconds=None, wait=False, env=None, grace=None):
    home = Path(home).expanduser().resolve()
    run_id = _session(home, env)
    argv = [str(a) for a in (argv or [])]
    if not argv:
        raise ValueError("job start needs a command after --.")
    max_seconds = DEFAULT_SECONDS if max_seconds is None else int(max_seconds)
    if max_seconds < 1 or max_seconds > CAP_SECONDS:
        raise ValueError("--max-seconds must be between 1 and %d (6 h)." % CAP_SECONDS)
    label = (label or Path(argv[0]).name)[:LABEL_MAX]
    with Store(home, run_id=run_id) as store:
        work_id = store._resolve(work_id, "works")
        work = store._find("works", work_id)
        if work is None:
            raise ValueError("job: no work %s in this home (a job runs for your own work)." % work_id)
        if work["status"] not in ("ready", "waiting") or store._is_routine(work):
            raise ValueError("job: work %s is %s; a job needs your own open, non-routine work."
                             % (work_id, "a routine" if store._is_routine(work) else work["status"]))
        store.settle_exited_jobs()  # a job that already exited never holds a slot (settled once, as due_events would)
        running = [j for j in store._all("jobs") if j["status"] == "running"]
        if len(running) >= MAX_RUNNING:
            raise ValueError("job: %d jobs are already running in this home (max %d); wait for one or stop it."
                             % (len(running), MAX_RUNNING))
        job_id = "job-" + uuid.uuid4().hex
        job_dir = store.workspace / "jobs" / job_id
        job_dir.mkdir(parents=True, mode=0o700)
        spec = {"argv": argv, "cwd": os.getcwd(), "max_seconds": max_seconds, "label": label, "work_id": work_id}
        if grace is not None:
            spec["grace"] = float(grace)
        (job_dir / "cmd.json").write_text(json.dumps(spec, sort_keys=True))
        launcher = subprocess.Popen([sys.executable, "-m", "synthetics.jobrun", str(job_dir)],
                                    env=stop_git_above_home(dict(os.environ if env is None else env), home),
                                    cwd=os.getcwd(),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    close_fds=True)
        launcher.wait()
        started_file, exit_file = job_dir / "started.json", job_dir / "exit.json"
        end = time.time() + START_TIMEOUT
        while not started_file.exists() and not exit_file.exists() and time.time() < end:
            time.sleep(0.02)
        if not started_file.exists():
            detail = exit_file.read_text()[:300] if exit_file.exists() else "no started marker in %ds" % START_TIMEOUT
            raise ValueError("job: the wrapper did not start (%s); see %s." % (detail, job_dir))
        started = json.loads(started_file.read_text())
        try:
            record = store.job_record(job_id, work_id=work_id, label=label, argv=argv, dir=str(job_dir),
                                      log=str(job_dir / "log.txt"), pid=started["pid"], pid_started=started["lstart"],
                                      child_pid=started.get("child_pid"), child_started=started.get("child_lstart"),
                                      max_seconds=max_seconds, wait=bool(wait))
        except ValueError:
            # The work closed (or became a routine) after the check above: no record will ever settle this
            # job, so it must not keep running. Kill the command group, then the wrapper, each only while it
            # is still the process the wrapper recorded (pid + start time).
            _abandon(started)
            raise
    return {"job_id": record["id"], "pid": record["pid"], "dir": record["dir"], "log": record["log"],
            "work_id": work_id, "max_seconds": max_seconds, "waiting": bool(wait)}


def _abandon(started):
    for pid, lstart, group in ((started.get("child_pid"), started.get("child_lstart"), True),
                               (started.get("pid"), started.get("lstart"), False)):
        if pid and lstart and proc_lstart(pid) == lstart:
            try:
                (os.killpg if group else os.kill)(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def stop(home, job_id, env=None):
    home = Path(home).expanduser().resolve()
    run_id = _session(home, env)
    with Store(home, run_id=run_id) as store:
        job_id = store._resolve(job_id, "jobs")
        job = store._find("jobs", job_id)
        if job is None:
            raise ValueError("job: no job %s in this home." % job_id)
        if job["status"] != "running":
            raise ValueError("job %s is already %s." % (job_id, job["status"]))
        if proc_lstart(job["pid"]) != job["pid_started"]:
            raise ValueError("job %s: pid %s is no longer the recorded wrapper (start time differs); nothing "
                             "was signalled. due_events will report it lost." % (job_id, job["pid"]))
        os.kill(job["pid"], signal.SIGTERM)
        store.audit_note("job.stop_requested", job_id, {"pid": job["pid"], "at": timestamp()})
    return {"job_id": job_id, "pid": job["pid"], "signalled": "SIGTERM"}


def list_jobs(home):
    with Store(Path(home).expanduser().resolve()) as store:
        return store.jobs_view(limit=50)


def tail(path, lines=TAIL_LINES, limit=TAIL_BYTES):
    """The last `lines` lines of a log, at most `limit` bytes (cut at the front)."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - limit * 4))
            data = handle.read()
    except OSError:
        return ""
    text = "\n".join(data.decode("utf-8", "replace").rstrip("\n").split("\n")[-lines:])
    encoded = text.encode()
    if len(encoded) > limit:
        text = encoded[-limit:].decode("utf-8", "ignore")
    return text


def add_parser(sub):
    p = sub.add_parser("job", help="session-only: detached long-running jobs that wake their work on exit (#180)")
    jsub = p.add_subparsers(dest="job_command", required=True)
    s = jsub.add_parser("start", help="start CMD detached; the work wakes when it exits")
    s.add_argument("--work", required=True)
    s.add_argument("--label")
    s.add_argument("--max-seconds", type=int)
    s.add_argument("--wait", action="store_true", help="also put the work in waiting on this job")
    s.add_argument("argv", nargs=argparse_remainder())
    t = jsub.add_parser("stop", help="stop a running job (pid + start time checked)")
    t.add_argument("job_id")
    jsub.add_parser("list", help="running jobs and recent exits")
    return p


def argparse_remainder():
    import argparse
    return argparse.REMAINDER


def cli(args, home):
    if args.job_command == "start":
        argv = list(args.argv)
        if argv and argv[0] == "--":
            argv = argv[1:]
        return start(home, args.work, argv, label=args.label, max_seconds=args.max_seconds, wait=args.wait)
    if args.job_command == "stop":
        return stop(home, args.job_id)
    return {"jobs": list_jobs(home)}
