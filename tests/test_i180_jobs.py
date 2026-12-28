"""#180 slice 3: a runtime-managed detached job. A session starts a long command with `synthetics job start`; the job
survives the end of the session (brain._stop_group), writes its own log and an exit record, and due_events turns the
exit into a private job_exit event that wakes the linked work. Real processes, short synthetic commands."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

from synthetics import jobrun, jobs
from synthetics.store import Store

ROOT = Path(__file__).resolve().parent.parent


def wait_for(predicate, timeout=20.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return predicate()


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Morgan", "Maintainer")
        self.work = self.store.work_put("Run the suite")
        self.run_id = self.store.run_begin()["id"]
        self.env = dict(os.environ, SYNTHETICS_SESSION_RUN=self.run_id, SYNTHETICS_HOME=str(self.home),
                        PYTHONPATH=str(ROOT))
        self.addCleanup(self.reap)

    def reap(self):
        # Stop only the processes this test started, never by pattern. The true pids come from each job's
        # started.json (some tests fake the store record); the wrapper goes first so it can't write into a
        # directory that the temp cleanup is removing.
        # Read the folders, not the store: a start that failed before its record was made may still have a process.
        for marker in (self.home / "workspace" / "jobs").glob("*/started.json"):
            try:
                real = json.loads(marker.read_text())
            except (OSError, ValueError):
                continue
            for pid, started in ((real.get("pid"), real.get("lstart")),
                                 (real.get("child_pid"), real.get("child_lstart"))):
                if pid and started and alive(pid) and jobs.proc_lstart(pid) == started:
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass

    def start(self, argv, **kw):
        kw.setdefault("env", self.env)
        return jobs.start(self.home, self.work["id"], argv, **kw)

    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.home)] + list(args),
                              cwd=str(ROOT), env=env or self.env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)

    def exited(self, job):
        return wait_for(lambda: (Path(job["dir"]) / "exit.json").exists())

    def job_events(self):
        rows = self.store.db.execute("SELECT data FROM events ORDER BY seq").fetchall()
        return [e for e in (json.loads(r[0]) for r in rows) if e.get("kind") == "job_exit"]

    def settle(self):
        self.store.due_events()
        return self.job_events()


class T1StartSurvivesAndWakes(Base):
    def test_cli_returns_after_started_marker_and_job_survives_starter_group_kill(self):
        # The starter plays the session: it runs `job start` and then lingers; killing its whole process group
        # (what _stop_group does at session end) must not touch the job.
        marker = self.home / "starter-done"
        script = ("%s -m synthetics --home %s job start --work %s --label suite --wait -- "
                  "sh -c 'sleep 1; echo payload-ok' > %s.out 2>&1; touch %s; sleep 60"
                  % (sys.executable, self.home, self.work["id"], marker, marker))
        starter = subprocess.Popen(["sh", "-c", script], cwd=str(ROOT), env=self.env, start_new_session=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: starter.poll() is None and os.killpg(starter.pid, signal.SIGKILL))
        self.assertTrue(wait_for(marker.exists), "job start never returned")
        result = json.loads(Path(str(marker) + ".out").read_text())
        job_dir = Path(result["dir"])
        # F1: the started marker (pid + lstart) exists by the time the CLI returned.
        started = json.loads((job_dir / "started.json").read_text())
        self.assertEqual(started["pid"], result["pid"])
        self.assertTrue(started["lstart"])
        os.killpg(starter.pid, signal.SIGKILL)
        starter.wait()
        self.assertTrue(wait_for(lambda: (job_dir / "exit.json").exists()), "job died with its starter")
        self.assertIn("payload-ok", (job_dir / "log.txt").read_text())
        work = self.store._get("works", self.work["id"])
        self.assertEqual(work["status"], "waiting")
        self.assertEqual(work["waiting_job_ids"], [result["job_id"]])
        events = self.settle()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["work_id"], self.work["id"])
        self.assertEqual(events[0]["sender"], "runtime")
        self.assertIn("rc=0", events[0]["body"])
        self.assertIn("payload-ok", events[0]["body"])
        self.assertEqual(self.store._get("works", self.work["id"])["status"], "ready")
        self.assertEqual(self.store._get("jobs", result["job_id"])["status"], "exited")
        self.assertEqual(self.settle(), events, "an exit is reported once")

    def test_each_job_gets_its_own_dir_and_log(self):
        a = self.start(["sh", "-c", "echo one"])
        b = self.start(["sh", "-c", "echo two"])
        self.assertNotEqual(a["dir"], b["dir"])
        self.assertTrue(Path(a["dir"]).is_relative_to(self.home / "workspace" / "jobs")
                        if hasattr(Path, "is_relative_to") else str(a["dir"]).startswith(str(self.home)))
        self.exited(a), self.exited(b)
        self.assertIn("one", Path(a["log"]).read_text())
        self.assertIn("two", Path(b["log"]).read_text())


class T2ExitStatus(Base):
    def test_nonzero_rc_is_reported(self):
        job = self.start(["sh", "-c", "echo bad >&2; exit 3"])
        self.exited(job)
        exit_record = json.loads((Path(job["dir"]) / "exit.json").read_text())
        self.assertEqual((exit_record["rc"], exit_record["reason"]), (3, "exited"))
        self.assertIn("rc=3", self.settle()[0]["body"])

    def test_signal_is_reported(self):
        job = self.start(["sh", "-c", "kill -9 $$"])
        self.exited(job)
        exit_record = json.loads((Path(job["dir"]) / "exit.json").read_text())
        self.assertEqual(exit_record["signal"], signal.SIGKILL)
        self.assertIn("signal=9", self.settle()[0]["body"])


class T3Timeout(Base):
    def test_timeout_kills_the_group(self):
        job = self.start(["sh", "-c", "sleep 30 & sleep 30"], max_seconds=1, grace=1)
        self.assertTrue(wait_for(lambda: (Path(job["dir"]) / "exit.json").exists(), timeout=15))
        exit_record = json.loads((Path(job["dir"]) / "exit.json").read_text())
        self.assertEqual(exit_record["reason"], "timeout")
        started = json.loads((Path(job["dir"]) / "started.json").read_text())
        self.assertTrue(wait_for(lambda: not alive(started["child_pid"]), timeout=5))
        self.assertIn("timeout", self.settle()[0]["body"])


class T4Lost(Base):
    def test_killed_wrapper_is_lost_never_silent(self):
        job = self.start(["sleep", "30"])
        os.killpg(job["pid"], signal.SIGKILL)
        self.assertTrue(wait_for(lambda: not alive(job["pid"])))
        events = self.settle()
        self.assertEqual(len(events), 1)
        self.assertIn("lost", events[0]["body"])
        self.assertEqual(self.store._get("jobs", job["job_id"])["status"], "lost")
        # Still bounded: the orphaned command group dies when the loss is settled.
        record = self.store._get("jobs", job["job_id"])
        self.assertTrue(record["child_pid"])
        self.assertTrue(wait_for(lambda: not alive(record["child_pid"]), timeout=5))
        self.assertIn("was killed", events[0]["body"])

    def test_reused_pid_is_lost(self):
        job = self.start(["sleep", "30"])
        record = self.store._get("jobs", job["job_id"])
        record["pid_started"] = "Thu Jan  1 00:00:00 1970"
        self.store._save("jobs", record, "test.fake_lstart")
        events = self.settle()
        self.assertEqual(len(events), 1)
        self.assertIn("lost", events[0]["body"])

    def test_running_job_is_left_alone(self):
        self.start(["sleep", "30"])
        self.assertEqual(self.settle(), [])


class T5Stop(Base):
    def test_stop_matching_pid(self):
        job = self.start(["sleep", "30"])
        out = jobs.stop(self.home, job["job_id"], env=self.env)
        self.assertEqual(out["job_id"], job["job_id"])
        self.exited(job)
        exit_record = json.loads((Path(job["dir"]) / "exit.json").read_text())
        self.assertEqual(exit_record["reason"], "stopped")
        self.settle()
        self.assertEqual(self.store._get("jobs", job["job_id"])["status"], "stopped")

    def test_stop_refuses_mismatched_lstart(self):
        job = self.start(["sleep", "30"])
        record = self.store._get("jobs", job["job_id"])
        record["pid_started"] = "Thu Jan  1 00:00:00 1970"
        self.store._save("jobs", record, "test.fake_lstart")
        with self.assertRaises(ValueError) as caught:
            jobs.stop(self.home, job["job_id"], env=self.env)
        self.assertIn("no longer", str(caught.exception))
        self.assertTrue(alive(job["pid"]))


class T6Limits(Base):
    def test_fifth_running_job_is_refused(self):
        for _ in range(jobs.MAX_RUNNING):
            self.start(["sleep", "30"])
        with self.assertRaises(ValueError) as caught:
            self.start(["sleep", "30"])
        self.assertIn("4 jobs are already running", str(caught.exception))

    def test_cap_and_default(self):
        self.assertEqual((jobs.DEFAULT_SECONDS, jobs.CAP_SECONDS, jobs.MAX_RUNNING), (7200, 21600, 4))
        with self.assertRaises(ValueError):
            self.start(["true"], max_seconds=21601)
        job = self.start(["true"])
        self.assertEqual(self.store._get("jobs", job["job_id"])["max_seconds"], 7200)
        self.assertEqual(json.loads((Path(job["dir"]) / "cmd.json").read_text())["max_seconds"], 7200)


class T7Refusals(Base):
    def test_outside_a_session_is_refused(self):
        env = {k: v for k, v in self.env.items() if k != "SYNTHETICS_SESSION_RUN"}
        with self.assertRaises(ValueError) as caught:
            jobs.start(self.home, self.work["id"], ["true"], env=env)
        self.assertIn("session", str(caught.exception))
        self.assertEqual(self.store._all("jobs"), [])

    def test_unknown_or_foreign_work_is_refused(self):
        with self.assertRaises(ValueError):
            jobs.start(self.home, "work-" + "0" * 32, ["true"], env=self.env)
        other = Path(self.temp.name) / "other"
        with Store(other) as foreign:
            foreign.initialize("Rook", "Other")
            theirs = foreign.work_put("Theirs")
        with self.assertRaises(ValueError):
            jobs.start(self.home, theirs["id"], ["true"], env=self.env)
        self.assertEqual(self.store._all("jobs"), [])

    def test_closed_work_is_refused(self):
        self.store.work_put("x", id=self.work["id"], status="cancelled", cancel_reason="test")
        with self.assertRaises(ValueError):
            self.start(["true"])

    def test_refused_work_starts_nothing(self):
        # The check runs before the wrapper starts: a refused start leaves no job dir and runs no command.
        self.store.work_put("x", id=self.work["id"], status="cancelled", cancel_reason="test")
        with self.assertRaises(ValueError):
            self.start(["true"])
        jobs_dir = self.home / "workspace" / "jobs"
        self.assertEqual(list(jobs_dir.iterdir()) if jobs_dir.exists() else [], [])

    def test_work_closed_during_start_kills_the_job(self):
        original = Store.job_record

        def closing(store, job_id, **kw):
            store.work_put("x", id=kw["work_id"], status="cancelled", cancel_reason="test")
            return original(store, job_id, **kw)

        with mock.patch.object(Store, "job_record", closing):
            with self.assertRaises(ValueError):
                self.start(["sleep", "30"])
        dirs = list((self.home / "workspace" / "jobs").iterdir())
        self.assertEqual(len(dirs), 1)
        started = json.loads((dirs[0] / "started.json").read_text())
        self.assertTrue(wait_for(lambda: not alive(started["child_pid"]), timeout=10))
        self.assertTrue(wait_for(lambda: not alive(started["pid"]), timeout=10))
        self.assertEqual(self.store._all("jobs"), [])

    def test_cli_refuses_outside_session(self):
        env = {k: v for k, v in self.env.items() if k != "SYNTHETICS_SESSION_RUN"}
        result = self.cli("job", "start", "--work", self.work["id"], "--", "true", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.store._all("jobs"), [])


class T8Wake(Base):
    def test_running_job_counts_as_a_wake(self):
        self.store.work_put("Run the suite", id=self.work["id"], status="waiting", waiting_for="suite")
        self.assertTrue(self.store._without_wake(self.work["id"]))
        self.start(["sleep", "30"])
        self.assertFalse(self.store._without_wake(self.work["id"]))

    def test_wait_needs_no_wake_at_guess(self):
        job = self.start(["sleep", "30"], wait=True)
        work = self.store._get("works", self.work["id"])
        self.assertEqual((work["status"], work.get("wake_at")), ("waiting", None))
        self.assertEqual(work["waiting_for"], "job %s" % job["job_id"])
        self.assertFalse(self.store._without_wake(self.work["id"]))

    def test_a_routine_is_never_woken_by_a_job(self):
        routine = self.store.work_put("Routine-like", status="waiting", wake_at="2999-01-01T00:00:00Z")
        record = self.store._get("works", routine["id"])
        record["routine"] = {"kind": "hourly-check", "every_minutes": 60}
        self.store._save("works", record, "test.routine")
        with self.assertRaises(ValueError):
            jobs.start(self.home, routine["id"], ["true"], env=self.env)


class T9StaleSession(Base):
    def test_job_keeps_session_env_and_cannot_act_after_the_run_ends(self):
        # The wait is bounded (about a minute): if this test is killed or fails, the probe still ends by itself.
        probe = ("echo RUN=$SYNTHETICS_SESSION_RUN; echo HOME=$SYNTHETICS_HOME; n=0; "
                 "while [ ! -e %s ]; do n=$((n+1)); [ $n -le 600 ] || exit 9; sleep 0.1; done; "
                 "%s -m synthetics --home %s job start --work %s -- true; echo cli-rc=$?"
                 % (self.home / "go", sys.executable, self.home, self.work["id"]))
        job = self.start(["sh", "-c", probe])
        self.store.run_finish(self.run_id, "done")
        (self.home / "go").touch()
        self.exited(job)
        log = Path(job["log"]).read_text()
        self.assertIn("RUN=%s" % self.run_id, log)
        self.assertIn("HOME=%s" % self.home, log)
        self.assertIn("run_inactive", log)
        self.assertNotIn("cli-rc=0", log)
        self.assertEqual(len(self.store._all("jobs")), 1)


class T9WrapperFailure(Base):
    def test_a_wrapper_that_fails_after_starting_the_command_stops_it(self):
        # The job folder disappears between the start and the started marker. Nothing else knows the command's
        # pid then, so the wrapper must not exit and leave it running without a time limit.
        job_dir = self.home / "workspace" / "jobs" / "job-gone"
        job_dir.mkdir(parents=True)
        (job_dir / "cmd.json").write_text(json.dumps({"argv": ["sleep", "30"], "cwd": str(self.home),
                                                      "max_seconds": 60}))
        pids = []

        def no_folder(path, data):
            pids.append(data["child_pid"])
            raise FileNotFoundError(str(path))

        def kill_leftover():
            for pid in pids:
                if alive(pid):
                    os.killpg(pid, signal.SIGKILL)

        self.addCleanup(kill_leftover)
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        with mock.patch.object(jobrun, "write_atomic", no_folder):
            with self.assertRaises(FileNotFoundError):
                jobrun.supervise(job_dir)
        self.assertEqual(len(pids), 1)
        self.assertFalse(alive(pids[0]), "the command outlived its wrapper")


class T10Tail(Base):
    def test_tail_is_capped(self):
        job = self.start([sys.executable, "-c", "print('\\n'.join('line-%03d ' % i + 'x' * 300 for i in range(100)))"])
        self.exited(job)
        body = self.settle()[0]["body"]
        self.assertIn("line-099", body)
        self.assertNotIn("line-079", body)
        self.assertLessEqual(len(body.encode()), jobs.TAIL_BYTES + 512)
        self.assertIn(job["log"], body)


    def test_tail_keeps_only_the_last_lines(self):
        job = self.start([sys.executable, "-c", "print('\\n'.join('line-%03d' % i for i in range(100)))"])
        self.exited(job)
        body = self.settle()[0]["body"]
        self.assertIn("line-099", body)
        self.assertIn("line-%03d" % (100 - jobs.TAIL_LINES), body)
        self.assertNotIn("line-%03d" % (99 - jobs.TAIL_LINES), body)

    def test_wrapper_never_overwrites_an_existing_log(self):
        job_dir = self.home / "workspace" / "jobs" / "job-manual"
        job_dir.mkdir(parents=True)
        marker = self.home / "ran"
        (job_dir / "cmd.json").write_text(json.dumps({"argv": ["touch", str(marker)], "cwd": str(self.home),
                                                      "max_seconds": 60, "label": None,
                                                      "work_id": self.work["id"]}))
        (job_dir / "log.txt").write_text("earlier log\n")
        subprocess.run([sys.executable, "-m", "synthetics.jobrun", str(job_dir)], env=self.env, cwd=str(ROOT),
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        wait_for(marker.exists, timeout=3)
        self.assertFalse(marker.exists())
        self.assertEqual((job_dir / "log.txt").read_text(), "earlier log\n")


class T11Private(Base):
    def test_job_exit_is_never_captured_or_uncovered(self):
        from synthetics import capture
        job = self.start(["true"])
        self.exited(job)
        event = self.settle()[0]
        self.assertIn("job_exit", Store.SYSTEM_EVENT_KINDS)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM capture_outbox WHERE event_id=?",
                                               (event["id"],)).fetchone()[0], 0)
        self.assertNotIn("project_ref", event)
        private = capture.uncovered(self.store, self.store.identity()["id"], projects=[])["private"]
        self.assertNotIn(event["id"], [p["event_id"] for p in private])


class T12Snapshot(Base):
    def test_snapshot_lists_running_and_recent_jobs(self):
        running = self.start(["sleep", "30"], label="long")
        done = self.start(["true"], label="short")
        self.exited(done)
        self.settle()
        view = self.store.jobs_view()
        ids = {row["job_id"]: row for row in view}
        self.assertEqual(ids[running["job_id"]]["status"], "running")
        self.assertEqual(ids[done["job_id"]]["status"], "exited")
        self.assertEqual(ids[running["job_id"]]["label"], "long")


if __name__ == "__main__":
    unittest.main()
