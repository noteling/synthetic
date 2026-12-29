"""Run the unit tests in parallel: python3 -m tests.parallel [FILE ...] [-j 4]

Each test file runs in its own process, with its own temp folder and its own log; -j says how many run at
once. Files in alone.txt run one at a time after the others. The launchd guard (launchguard.py), which a
normal run does as its last test, is done here once for the whole run.

A run passes only if every test that was found also ran. "Found" comes from a separate process, and in a
full run it must equal what `python3 -m unittest discover` finds. A part that crashes, runs out of time or
runs other tests than were found makes the run fail, whatever its rerun does.

A file with ordinary failures is run again alone at the end. If it passes then, it is listed as "passed only
alone" and the run still doesn't count as passed.

Exit code: 0 passed, 1 failed, 2 wrong use, 3 nothing worse than "passed only alone".
"""
import argparse
import collections
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests import launchguard

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
OK, FAILED, LOST = "ok", "failed", "lost"
STOPS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM)


# --- inside a child process

class Result(unittest.TextTestResult):
    """Remembers which tests started, and which classes or modules were skipped as a whole."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started, self.skipped_ids, self.skipped_groups = [], [], []

    def startTest(self, test):
        self.started.append(test.id())
        super().startTest(test)

    def addSkip(self, test, reason):
        name = test.id()
        if name.startswith(("setUpClass (", "setUpModule (")):  # its tests never start
            self.skipped_groups.append(name.split("(", 1)[1].rstrip(")"))
        else:
            self.skipped_ids.append(name)
        super().addSkip(test, reason)


def ids(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from ids(test)
        else:
            yield test.id()


def list_tests(names, whole, out):
    found = {name: list(ids(unittest.TestLoader().loadTestsFromName("tests." + name))) for name in names}
    total = unittest.TestLoader().discover(".").countTestCases() if whole else None
    Path(out).write_text(json.dumps({"files": found, "discover": total}))
    return 0


def run_part(name, out):
    suite = unittest.TestLoader().loadTestsFromName("tests." + name)
    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    good = result.wasSuccessful()
    bad = [t.id() for t, _ in result.failures + result.errors] + [t.id() for t in result.unexpectedSuccesses]
    Path(out).write_text(json.dumps({"ok": good, "started": result.started, "bad": sorted(set(bad)),
                                     "skipped": result.skipped_ids, "skipped_groups": result.skipped_groups}))
    return 0 if good else 1


# --- the parent

def kill_group(pid):
    """Kill what is left of a part's process group; True if anything was."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return False
    return True


class Part:
    def __init__(self, name, found, run, tag=""):
        self.name, self.found, self.run, self.done = name, found, run, False
        self.log = run.logs / (name + tag + ".log")
        self.out = run.logs / (name + tag + ".json")
        self.tmp = run.tmp / ("%d" % len(run.pids))  # short: a unix socket path is limited to about 100 bytes
        self.tmp.mkdir()
        with self.log.open("wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "tests.parallel", "--part", name, "--out", str(self.out)], cwd=str(ROOT),
                env=dict(os.environ, TMPDIR=str(self.tmp)), stdin=subprocess.DEVNULL, stdout=log,
                stderr=subprocess.STDOUT, start_new_session=True)
        run.pids.append(self.process.pid)
        self.began = time.monotonic()

    def finished(self):
        self.seconds = time.monotonic() - self.began
        late = self.process.poll() is None and self.seconds > self.run.limit
        if self.process.poll() is None and not late:
            return False
        self.left = kill_group(self.process.pid) and not late
        self.done = True
        self.process.wait()
        shutil.rmtree(str(self.tmp), ignore_errors=True)
        self.judge(late)
        return True

    def judge(self, late):
        self.ran, self.skipped, self.bad = 0, 0, []
        self.status, self.why = LOST, "ran out of time after %d s" % self.run.limit
        if late:
            return
        code = self.process.returncode
        try:
            data = json.loads(self.out.read_text())
        except (OSError, ValueError):
            data = None
        if data is None or code != (0 if data["ok"] else 1):
            self.why = "crashed: exit code %d%s" % (code, "" if data else ", no result")
            return
        self.ran, self.bad = len(data["started"]), data["bad"]
        started = collections.Counter(data["started"])
        missing = list((collections.Counter(self.found) - started).elements())
        whole = [t for t in missing if any(t.startswith(g + ".") for g in data["skipped_groups"])]
        missing = len(missing) - len(whole)
        extra = sum((started - collections.Counter(self.found)).values())
        self.skipped = len(data["skipped"]) + len(whole)
        # A failed setUpClass or setUpModule also keeps tests from starting; that is a failure, not a lost part.
        blocked = any(b.startswith(("setUpClass (", "setUpModule (")) for b in self.bad)
        if extra or (missing and not blocked):
            self.why = "found %d tests, but %d of them didn't run and %d others did" % (len(self.found), missing, extra)
        elif not data["ok"]:
            self.status, self.why = FAILED, ", ".join(self.bad[:5]) + (" ..." if len(self.bad) > 5 else "")
        else:
            self.status, self.why = OK, ""

    def record(self):
        return {"status": self.status, "why": self.why, "seconds": round(self.seconds, 2), "found": len(self.found),
                "ran": self.ran, "skipped": self.skipped, "bad": self.bad}


class Run:
    def __init__(self, logs, tmp, limit):
        self.logs, self.tmp, self.limit, self.pids, self.active = logs, tmp, limit, [], []
        self.starting = self.stopped = False

    def on_stop(self, *_):
        """Signal handler. A part that is just being started isn't in `active` yet, so start() exits after adding it."""
        for number in STOPS:
            signal.signal(number, signal.SIG_IGN)  # a second signal must not cut the cleaning up short
        self.stopped = True
        if not self.starting:
            sys.exit("STOPPED")

    def start(self, *args):
        self.starting = True
        self.active.append(Part(*args))
        self.starting = False
        if self.stopped:
            sys.exit("STOPPED")

    def parts(self, names, found, jobs, tag=""):
        """Run the named files, at most `jobs` at once; yields each part as it finishes."""
        waiting = collections.deque(names)
        while waiting or self.active:
            while waiting and len(self.active) < jobs:
                name = waiting.popleft()
                self.start(name, found[name], self, tag)
            for part in [p for p in self.active if p.finished()]:
                self.active.remove(part)
                yield part
            time.sleep(0.02)

    def stop(self):
        for part in self.active:
            if not part.done:  # the process number of a finished part may already belong to someone else
                kill_group(part.process.pid)
            part.process.wait()


def leaked(before, pids):
    """launchd plists and labels gained during the run. A test label counts when it carries a pid of ours."""
    plists = launchguard.agent_plists(before["agents_dir"]) - before["plists"]
    now = launchguard.loaded_labels(before["launchctl"])
    labels = frozenset() if now is None or before["labels"] is None else now - before["labels"]
    return sorted(plists) + sorted(l for l in labels if any(not launchguard.foreign_test_label(l, p) for p in pids))


def alone_files():
    lines = (HERE / "alone.txt").read_text().splitlines()
    return [line.split()[0][:-3] for line in lines if line.strip() and not line.startswith("#")]


def wanted(files, parser):
    every = sorted(p.stem for p in HERE.glob("test*.py"))
    for name in alone_files():
        if name not in every:
            parser.error("alone.txt names %s.py, which doesn't exist" % name)
    names = []
    for given in files:
        name = given[:-3] if given.endswith(".py") else given
        name = name.replace("/", ".").rsplit(".", 1)[-1]
        if name not in every or ("/" in given and Path(given).resolve().parent != HERE):
            parser.error("no such test file: %s" % given)
        if name not in names:
            names.append(name)
    return names or every


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m tests.parallel", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", metavar="FILE", help="test files, e.g. tests/test_store.py (default: all)")
    parser.add_argument("-j", "--jobs", type=int, default=4, help="files running at once (default 4)")
    parser.add_argument("--limit", type=float, default=1200, help="seconds one file may take (default 1200)")
    parser.add_argument("--logs", help="new folder for the logs (default: one in the temp folder)")
    parser.add_argument("--times", help="summary.json of an earlier run, to start the slowest files first")
    for hidden in ("--part", "--out"):
        parser.add_argument(hidden, help=argparse.SUPPRESS)
    parser.add_argument("--list", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--whole", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.part:
        return run_part(args.part, args.out)
    if args.list:
        return list_tests(args.files, args.whole, args.out)
    if args.jobs < 1 or args.limit <= 0:
        parser.error("--jobs and --limit must be more than 0")
    names = wanted(args.files, parser)
    times = {}
    if args.times:
        try:
            times = {n: f["seconds"] for n, f in json.loads(Path(args.times).read_text())["files"].items()}
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error("can't read --times: %s" % error)
    if args.logs:
        logs = Path(args.logs).resolve()
        try:
            logs.mkdir(parents=True)
        except FileExistsError:
            parser.error("--logs must be a new folder: %s" % logs)
    else:
        logs = Path(tempfile.mkdtemp(prefix="synthetics-tests-"))
    # The slowest first, so that none is left running by itself at the end. Without times: the biggest first.
    names.sort(key=lambda n: (-times.get(n, 0), -(HERE / (n + ".py")).stat().st_size))
    tmp = Path(tempfile.mkdtemp(prefix="st-", dir="/tmp" if os.path.isdir("/tmp") else None))
    run = Run(logs, tmp, args.limit)
    for number in STOPS:  # the parts have their own sessions, so nothing else would stop them
        if signal.getsignal(number) != signal.SIG_IGN:  # nohup stays nohup
            signal.signal(number, run.on_stop)
    try:
        return whole_run(run, names, args.jobs, not args.files)
    finally:
        run.stop()
        shutil.rmtree(str(tmp), ignore_errors=True)


def whole_run(run, names, jobs, whole):
    began = time.monotonic()
    print("logs: %s" % run.logs, flush=True)
    before = launchguard.snapshot()
    out = run.logs / "found.json"
    with (run.logs / "found.log").open("wb") as log:
        done = subprocess.run([sys.executable, "-m", "tests.parallel", "--list", "--out", str(out)]
                              + (["--whole"] if whole else []) + names, cwd=str(ROOT), stdin=subprocess.DEVNULL,
                              stdout=log, stderr=subprocess.STDOUT)
    if done.returncode or not out.exists():
        print("FAILED: couldn't list the tests, see found.log")
        return 1
    listed = json.loads(out.read_text())
    found = listed["files"]
    count = sum(len(tests) for tests in found.values())
    if whole and listed["discover"] != count + 1:  # + 1: the launchd guard
        print("FAILED: the test files hold %d tests, but unittest discover finds %d (expected %d with the launchd "
              "guard)" % (count, listed["discover"], count + 1))
        return 1
    empty = [] if whole else [n for n in names if not found[n]]
    if empty:
        print("FAILED: no tests in %s" % ", ".join(empty))
        return 1
    alone = [n for n in names if n in alone_files()]
    together = [n for n in names if n not in alone]
    print("%d tests in %d files; %d files run alone at the end" % (count, len(names), len(alone)), flush=True)

    files, again = {}, []

    def take(part, note=""):
        if part.status != OK:
            print("%s %s%s: %s" % (part.status.upper(), part.name, note, part.why), flush=True)
        if part.left:
            print("note: %s%s left processes running; they were killed" % (part.name, note), flush=True)

    for part in run.parts(together, found, jobs):
        files[part.name] = part.record()
        take(part)
        if part.status != OK:
            again.append(part.name)
        if len(files) % 50 == 0:
            print("%d of %d files, %d s" % (len(files), len(names), time.monotonic() - began), flush=True)
    for part in run.parts(alone, found, 1):
        files[part.name] = dict(part.record(), alone=True)
        take(part, " (alone)")
    only_alone = []
    for part in run.parts(again, found, 1, ".again"):
        files[part.name]["again"] = part.record()
        take(part, " (again, alone)")
        if part.status == OK:
            if files[part.name]["status"] == FAILED:
                only_alone.append(part.name)
            else:
                print("%s passed alone, but its first run was lost, so it still counts as failed" % part.name)

    leaks = leaked(before, run.pids)
    failed = [n for n in names if files[n]["status"] != OK and n not in only_alone]
    ran, skipped = (sum(f[k] for f in files.values()) for k in ("ran", "skipped"))
    code = 1 if failed or leaks else 3 if only_alone else 0
    seconds = time.monotonic() - began
    (run.logs / "summary.json").write_text(json.dumps(
        {"code": code, "python": sys.version.split()[0], "jobs": jobs, "seconds": round(seconds, 1), "found": count,
         "ran": ran, "skipped": skipped, "failed": failed, "passed_only_alone": only_alone, "launchd": leaks,
         "files": files}, indent=1, sort_keys=True))
    slowest = sorted(files, key=lambda n: -files[n]["seconds"])[:5]
    print("slowest: " + ", ".join("%s %d s" % (n, files[n]["seconds"]) for n in slowest))
    if leaks:
        print("FAILED launchd guard: the run added real launchd jobs: %s. Remove them with the owner, or rerun if "
              "someone installed them meanwhile." % ", ".join(leaks))
    for name in only_alone:
        print("PASSED ONLY ALONE %s: %s" % (name, files[name]["why"]))
    for name in failed:
        print("FAILED %s: %s" % (name, files[name]["why"]))
    print("%s: found %d tests, ran %d, skipped %d, in %d s with %d at once (Python %s)" % (
        {0: "PASSED", 1: "FAILED", 3: "NOT PASSED, some files passed only alone"}[code], count, ran, skipped, seconds,
        jobs, sys.version.split()[0]))
    return code


if __name__ == "__main__":
    sys.exit(main())
