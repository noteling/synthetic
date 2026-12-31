"""#180 slice 3: runtime-managed detached jobs (docs/jobs.md).

`synthetics job start --work W [--label L] [--max-seconds N] [--wait] -- CMD...` is run by a session through its Bash
tool. It is session-only and refuses work that is not this home's own open, non-routine work. It double-forks
synthetics.jobrun, returns only after the wrapper wrote DIR/started.json (pid + lstart), and records a `jobs` row.
Store.due_events settles a job: exit.json present -> exited/stopped, wrapper gone or its pid reused -> lost. Either way
a private job_exit event wakes the work. `job start` first settles jobs that already wrote exit.json (same path), so an
exited job never holds one of the MAX_RUNNING slots; only due_events decides a job is lost. `job stop` checks pid + lstart against the record; it never kills by pattern.

`synthetics job watch-pr --work W OWNER/REPO#N` (#178) is a job that runs synthetics.prwatch: it ends, and so wakes the
work, when the pull request changes. It may stay up for days, has slots of its own, and ends silently with its work.
"""

import json
import os
import re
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
WATCH_DAYS, WATCH_DAYS_CAP = 7, 30
MAX_WATCHES = 8       # two small processes each
WATCH_TICK = 2.0      # seconds: a wrapper that waits for days looks at its command less often
WATCH_CHECK = 60.0    # seconds between two checks that a watch's wrapper still runs (due_events passes every 2 s)
_checked = {}         # job id -> when this process last saw that wrapper alive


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
    max_seconds = DEFAULT_SECONDS if max_seconds is None else int(max_seconds)
    if max_seconds < 1 or max_seconds > CAP_SECONDS:
        raise ValueError("--max-seconds must be between 1 and %d (6 h)." % CAP_SECONDS)
    return _start(home, work_id, argv, label, max_seconds, wait, env, grace)


def _start(home, work_id, argv, label, max_seconds, wait, env, grace=None, watch=None):
    home = Path(home).expanduser().resolve()
    run_id = _session(home, env)
    argv = [str(a) for a in (argv or [])]
    if not argv:
        raise ValueError("job start needs a command after --.")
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
        watches = [j for j in running if j.get("watch")]
        if watch:
            same = [j["id"] for j in watches if j["work_id"] == work_id
                    and j["watch"]["ref"].lower() == watch["ref"].lower()]
            if same:
                raise ValueError("job: %s already watches %s for this work; stop it first to change it."
                                 % (same[0], watch["ref"]))
            if len(watches) >= MAX_WATCHES:
                raise ValueError("job: %d pull requests are already watched in this home (max %d); stop one first."
                                 % (len(watches), MAX_WATCHES))
        elif len(running) - len(watches) >= MAX_RUNNING:
            raise ValueError("job: %d jobs are already running in this home (max %d); wait for one or stop it."
                             % (len(running) - len(watches), MAX_RUNNING))
        job_id = "job-" + uuid.uuid4().hex
        job_dir = store.workspace / "jobs" / job_id
        job_dir.mkdir(parents=True, mode=0o700)
        spec = {"argv": argv, "cwd": os.getcwd(), "max_seconds": max_seconds, "label": label, "work_id": work_id}
        if grace is not None:
            spec["grace"] = float(grace)
        if watch:
            spec["tick"] = WATCH_TICK
        (job_dir / "cmd.json").write_text(json.dumps(spec, sort_keys=True))
        launcher = subprocess.Popen([sys.executable, "-m", "synthetics.jobrun", str(job_dir)],
                                    env=stop_git_above_home(dict(os.environ if env is None else env), home),
                                    # -m looks in the current folder first, which may be another clone; the
                                    # command itself runs in spec["cwd"]. machine.job_deadline reads this command line.
                                    cwd=str(Path(__file__).resolve().parent.parent),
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
                                      max_seconds=max_seconds, wait=bool(wait), watch=watch)
        except ValueError:
            # The work closed (or became a routine) after the check above: no record will ever settle this
            # job, so it must not keep running. Kill the command group, then the wrapper, each only while it
            # is still the process the wrapper recorded (pid + start time).
            _abandon(started)
            raise
    return {"job_id": record["id"], "pid": record["pid"], "dir": record["dir"], "log": record["log"],
            "work_id": work_id, "max_seconds": max_seconds, "waiting": bool(wait)}


def watch_pr(home, work_id, ref, wants=None, days=None, every=None, wait=False, env=None, head=None):
    """#178: look once now, so that the caller sees what the watch starts from and a wrong name or a missing login shows
    at once; then start the watch as a job. Only synthetics.prwatch talks to GitHub, always in a process of its own."""
    from . import prwatch
    _session(home, env)
    prwatch.parse_ref(ref)
    wants = prwatch.parse_wants(wants or "review,checks")
    days = WATCH_DAYS if days is None else days
    every = prwatch.EVERY // 60 if every is None else every
    if not 1 <= days <= WATCH_DAYS_CAP:
        raise ValueError("--days must be between 1 and %d." % WATCH_DAYS_CAP)
    if head is not None and not re.fullmatch(r"[0-9a-f]{7,64}", head):
        raise ValueError("--head takes the commit you last saw, at least 7 characters of it.")
    if not 1 <= every <= 60:
        raise ValueError("--every must be between 1 and 60 minutes.")
    # By path: -m would look in the current folder first, which may be another clone. -I keeps the engine's file names off
    # the import path; the program needs only the standard library.
    program = [sys.executable, "-I", os.path.abspath(prwatch.__file__)]
    done = subprocess.run(program + ["look", ref], env=dict(os.environ if env is None else env),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True)
    try:
        now = json.loads(done.stdout)
    except ValueError:
        now = {"error": "failed"}
    if "error" in now:
        help_ = prwatch.HELP.get(now["error"]) or "GitHub couldn't be asked just now (%s); try again." % now["error"]
        raise ValueError("job: not watching %s. %s" % (ref, help_))
    if now["state"] != "OPEN":
        raise ValueError("job: %s is already %s%s; there is nothing to wait for." % (
            ref, now["state"].lower(), " as " + now["merge"] if now["merge"] else ""))
    if head and not now["head"].startswith(head):
        raise ValueError("job: %s changed since you last looked: its newest commit was %s, now it is %s. Not watching; look "
                         "at it first. Now: %s." % (ref, head, now["head"], prwatch.describe(now)))
    if wants == ["checks"] and prwatch.checks_done(now):
        raise ValueError("job: %s, %s, at %s; there is nothing to wait for." % (
            ref, prwatch.describe_checks(now["checks"]), now["head"]))
    argv = program + ["wait", ref, "--for", ",".join(wants), "--seen", json.dumps(prwatch.seen(now), sort_keys=True),
                      "--every", str(every * 60)]
    job = _start(home, work_id, argv, "PR %s: %s" % (ref, ", ".join(wants)), days * 86400, wait, env,
                 watch={"ref": ref, "for": wants})
    return dict(job, watching=wants + ["merged", "closed"], every_minutes=every, days=days, now=dict(
        head=now["head"], review_decision=now["decision"] or None, reviews=len(now["reviews"]),
        last_review=" by ".join(now["reviews"][-1]) if now["reviews"] else None,
        checks=prwatch.describe_checks(now["checks"])))


def wrapper_gone(job):
    """Is a running job's wrapper gone (or its pid another process now)? A process that exists while ps gives no answer
    counts as running. A watch is asked about once a minute, not on every pass, because it stays for days."""
    watch = bool(job.get("watch"))
    if watch and time.monotonic() - _checked.get(job["id"], float("-inf")) < WATCH_CHECK:
        return False
    found = proc_lstart(job["pid"])
    if found is None:
        try:
            os.kill(job["pid"], 0)
            return False
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
    if found != job["pid_started"]:
        return True
    if watch:
        _checked[job["id"]] = time.monotonic()
    return False


def end_watch(job):
    """The work of this watch is closed: end the wrapper, which ends its command. Only while it is that process. False
    when ps gave no answer about a process that exists: nothing was signalled, so ask again on the next pass."""
    _checked.pop(job["id"], None)
    found = proc_lstart(job["pid"])
    try:
        if found == job["pid_started"]:
            os.kill(job["pid"], signal.SIGTERM)
        elif found is None:
            os.kill(job["pid"], 0)
            return False
    except (ProcessLookupError, PermissionError):
        pass
    return True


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
    w = jsub.add_parser("watch-pr", help="wake the work when a pull request changes; needs gh, logged in (#178)")
    w.add_argument("ref", metavar="OWNER/REPO#NUMBER")
    w.add_argument("--work", required=True)
    w.add_argument("--for", dest="wants", help="review, checks, commits; several with commas (default review,checks). "
                                               "A merge or a close always counts")
    w.add_argument("--head", help="the newest commit you saw; if it is another one by now, this says so and starts nothing")
    w.add_argument("--days", type=int, help="give up after this many days (default %d, at most %d)"
                                            % (WATCH_DAYS, WATCH_DAYS_CAP))
    w.add_argument("--every", type=int, help="minutes between two looks (default 5)")
    w.add_argument("--wait", action="store_true", help="also put the work in waiting on this watch")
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
    if args.job_command == "watch-pr":
        return watch_pr(home, args.work, args.ref, args.wants, args.days, args.every, args.wait, head=args.head)
    if args.job_command == "stop":
        return stop(home, args.job_id)
    return {"jobs": list_jobs(home)}
