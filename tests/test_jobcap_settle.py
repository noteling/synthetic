"""#180 s3 follow-up (job cap): `job start` must not count jobs that already exited. Before this fix a running row
settled only in due_events (between sessions), so four fast jobs blocked a fifth for the rest of the session even
though all four had written exit.json. Codex rulings (12-05, event-728b0972): start() settles only running rows that
have exit.json, through due_events' own code path, firing job_exit exactly once; lost/pid detection stays in
due_events. Real processes, short commands."""

import json
import os
import signal
from pathlib import Path

from synthetics import jobs

from tests.test_i180_jobs import Base, alive, wait_for


class J1ExitedJobsFreeTheCap(Base):
    def test_four_fast_jobs_then_a_fifth_starts_in_the_same_session(self):
        done = [self.start(["true"]) for _ in range(jobs.MAX_RUNNING)]
        for job in done:
            self.assertTrue(self.exited(job))
        fifth = self.start(["sleep", "30"])  # no due_events in between: the same session
        self.assertTrue(fifth["job_id"])
        statuses = {j["id"]: j["status"] for j in self.store._all("jobs")}
        for job in done:
            self.assertEqual(statuses[job["job_id"]], "exited")
        self.assertEqual(statuses[fifth["job_id"]], "running")

    def test_one_exited_among_four_frees_exactly_one_slot(self):
        for _ in range(jobs.MAX_RUNNING - 1):
            self.start(["sleep", "30"])
        fast = self.start(["true"])
        self.assertTrue(self.exited(fast))
        self.start(["sleep", "30"])  # the exited one is settled, so this is the 4th running
        with self.assertRaises(ValueError) as caught:
            self.start(["sleep", "30"])
        self.assertIn("4 jobs are already running", str(caught.exception))


class J2RunningJobsStillCount(Base):
    def test_four_still_running_jobs_refuse_a_fifth(self):
        for _ in range(jobs.MAX_RUNNING):
            self.start(["sleep", "30"])
        with self.assertRaises(ValueError) as caught:
            self.start(["sleep", "30"])
        self.assertIn("4 jobs are already running", str(caught.exception))
        self.assertEqual(self.job_events(), [])
        self.assertEqual(sum(1 for j in self.store._all("jobs") if j["status"] == "running"), jobs.MAX_RUNNING)

    def test_a_lost_job_is_not_settled_by_start(self):
        # Ruling (a): no lost/pid detection in start(). A killed wrapper with no exit.json keeps counting until
        # due_events reports it lost, with the same single job_exit as before.
        jobs_ = [self.start(["sleep", "30"]) for _ in range(jobs.MAX_RUNNING)]
        os.killpg(jobs_[0]["pid"], signal.SIGKILL)
        self.assertTrue(wait_for(lambda: not alive(jobs_[0]["pid"])))
        self.assertFalse((Path(jobs_[0]["dir"]) / "exit.json").exists())
        with self.assertRaises(ValueError):
            self.start(["sleep", "30"])
        self.assertEqual(self.store._get("jobs", jobs_[0]["job_id"])["status"], "running")
        self.assertEqual(self.job_events(), [])
        events = self.settle()
        self.assertEqual(len(events), 1)
        self.assertIn("lost", events[0]["body"])

    def test_an_unreadable_exit_record_keeps_the_job_running(self):
        jobs_ = [self.start(["sleep", "30"]) for _ in range(jobs.MAX_RUNNING)]
        # A partial exit.json (as a non-atomic writer could leave) is retried later, never guessed.
        (Path(jobs_[0]["dir"]) / "exit.json").write_text("{")
        with self.assertRaises(ValueError):
            self.start(["sleep", "30"])
        self.assertEqual(self.store._get("jobs", jobs_[0]["job_id"])["status"], "running")
        self.assertEqual(self.job_events(), [])


class J3JobExitOnce(Base):
    def test_a_job_settled_by_start_gets_exactly_one_job_exit(self):
        job = self.start(["sh", "-c", "echo hello; exit 3"])
        self.assertTrue(self.exited(job))
        self.start(["sleep", "30"])  # settles the first one
        events = self.job_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["external_id"], job["job_id"])
        self.assertIn("rc=3", events[0]["body"])
        self.assertIn("hello", events[0]["body"])  # same body as due_events: log tail included
        record = self.store._get("jobs", job["job_id"])
        self.assertEqual(record["event_id"], events[0]["id"])
        self.assertEqual(record["outcome"]["rc"], 3)
        self.store.due_events()
        self.store.due_events()
        self.assertEqual(len(self.job_events()), 1)

    def test_settled_by_start_wakes_the_waiting_work_like_due_events(self):
        job = self.start(["true"], wait=True)
        self.assertTrue(self.exited(job))
        work = self.store._get("works", self.work["id"])
        self.assertEqual(work["status"], "waiting")
        self.start(["sleep", "30"])
        work = self.store._get("works", self.work["id"])
        # The second start left no wait of its own (no --wait), and the first job's wait is gone.
        self.assertEqual(work["status"], "ready")
        self.assertNotIn(job["job_id"], work.get("waiting_job_ids") or [])

    def test_a_job_that_exits_with_a_signal_settles_as_stopped_or_exited_like_due_events(self):
        job = self.start(["sleep", "30"])
        jobs.stop(self.home, job["job_id"], env=self.env)
        self.assertTrue(self.exited(job))
        self.assertEqual(json.loads((Path(job["dir"]) / "exit.json").read_text())["reason"], "stopped")
        self.start(["sleep", "30"])
        self.assertEqual(self.store._get("jobs", job["job_id"])["status"], "stopped")
        self.assertEqual(len(self.job_events()), 1)


class J4Atomic(Base):
    def test_a_failed_settle_in_start_leaves_no_event_and_the_job_running(self):
        # The settle is one transaction: if saving the job fails after its job_exit was made, both roll back, so
        # due_events later settles it with exactly one job_exit (never an orphan event plus a second one).
        from unittest import mock
        from synthetics.store import Store
        job = self.start(["true"])
        self.assertTrue(self.exited(job))
        real = Store._save

        def failing(store, table, record, action):
            if table == "jobs" and action == "job.exited":
                raise RuntimeError("disk full")
            return real(store, table, record, action)
        with mock.patch.object(Store, "_save", failing):
            with self.assertRaises(RuntimeError):
                self.start(["sleep", "30"])
        self.assertEqual(self.job_events(), [])
        self.assertEqual(self.store._get("jobs", job["job_id"])["status"], "running")
        self.assertEqual(len(self.settle()), 1)
