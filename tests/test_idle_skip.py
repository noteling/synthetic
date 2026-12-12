"""Cost visibility S1 (plan r0, Codex GO 12-12 r1 (a) with h1-h5): the hourly-check idle skip.

When an hourly review routine comes due and nothing changed since its last review, Store.due_events re-arms it at the
next anchor target without a work_due input (no session). h1: only hourly-check and team-review may skip. h2: each
"something changed" condition runs the session, and anything that can't be evaluated runs it too (fail open). h3: a
full review at least every Nth due time (default 4), counted on the routine and shown by `usage`. h4: the owner switch
idle_skip (seeded on; absent = off; upgrade cost-defaults turns an unset one on unless --keep/--keep-idle).

Temporary homes only; no worker, no network.
"""
import contextlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import authority, costdefaults, routines
from synthetics.cli import main
from synthetics.store import Store, timestamp


def now():
    return datetime.now(timezone.utc)


def owner_env():
    return {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}


def call(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    environ = owner_env()
    environ.update(env or {})
    with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


class IdleCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "a"
        self.s = Store(self.home)
        self.addCleanup(self.s.close)
        self.s.initialize("A", "developer")

    def seed(self, kind="hourly-check", every=60):
        """Seed so that the first wake is 10 minutes from now."""
        moment = now() + timedelta(minutes=10 - every)
        out = self.s.routine_seed([kind], every={kind: every}, now=timestamp(moment))
        return out["created"][0]["work_id"]

    def work(self, work_id):
        return self.s.work_get(work_id)

    def due(self, work_id, seconds=1):
        """Run the clock just past the routine's wake_at; return (work_due inputs for it, the work)."""
        wake = routines.parse(self.work(work_id)["wake_at"])
        self.s.due_events(now=timestamp(wake + timedelta(seconds=seconds)))
        fired = [e for e in self.s.event_pending() if e["kind"] == "work_due" and e.get("work_id") == work_id]
        return fired, self.work(work_id)

    def review(self, work_id):
        """A session captures the fired routine and re-arms it (the real review)."""
        run = self.s.run_begin()
        sess = Store(self.home, run_id=run["id"])
        try:
            cycle = sess.work_get(work_id)["routine"]["anchor_at"]
            sess.routine_rearm(work_id, "reviewed", cycle=cycle)
        finally:
            sess.close()
        self.s.run_finish(run["id"], "done")

    def reviewed(self, kind="hourly-check", every=60):
        """Seeded, fired once (no previous review), reviewed: the routine is now waiting at its next due time."""
        wid = self.seed(kind, every)
        fired, _ = self.due(wid)
        self.assertEqual(len(fired), 1)
        self.review(wid)
        self.assertEqual(self.work(wid)["status"], "waiting")
        return wid

    def raw(self, table, record_id, change):
        with self.s._tx():
            record = self.s._get(table, record_id)
            change(record)
            self.s._save(table, record, "test.raw")

    def set_routine(self, wid, **fields):
        self.raw("works", wid, lambda w: w.update(routine=dict(w["routine"], **fields)))

    def assert_fired(self, wid, reason):
        fired, work = self.due(wid)
        self.assertEqual(len(fired), 1, work["routine"].get("idle_check"))
        self.assertEqual(work["status"], "ready")
        self.assertEqual(work["routine"]["idle_check"]["result"], "fired")
        self.assertEqual(work["routine"]["idle_check"]["reason"], reason)
        return work

    def assert_skipped(self, wid):
        before = self.work(wid)
        fired, work = self.due(wid)
        self.assertEqual(fired, [], work["routine"].get("idle_check"))
        self.assertEqual(work["status"], "waiting")
        self.assertEqual(work["routine"]["idle_check"]["result"], "skipped")
        return before, work


class Skip(IdleCase):
    def test_idle_due_time_re_arms_without_a_session(self):
        wid = self.reviewed()
        before, work = self.assert_skipped(wid)
        every = timedelta(minutes=60)
        self.assertEqual(routines.parse(work["wake_at"]), routines.parse(before["wake_at"]) + every)
        self.assertEqual(work["routine"]["anchor_at"], work["wake_at"])
        self.assertEqual(work["routine"]["idle_skips"], 1)
        self.assertEqual(work["routine"]["idle_skips_since_review"], 1)
        self.assertIsNotNone(work["routine"]["last_idle_skip_at"])
        self.assertEqual(work["routine"]["last_review"], before["routine"]["last_review"])
        self.assertEqual(work["routine"]["last_fired_at"], before["routine"]["last_fired_at"])
        self.assertIn("next review at %s" % work["wake_at"], work["waiting_for"])
        self.assertEqual(self.s.event_pending(), [])
        self.assertEqual(self.s.runnable_work(), [])

    def test_first_due_time_always_runs(self):
        wid = self.seed()
        self.assert_fired(wid, "no previous review")

    def test_team_review_skips_too(self):
        wid = self.reviewed(kind="team-review")
        self.assert_skipped(wid)

    def test_every_fourth_due_time_is_a_full_review_and_review_restarts_the_count(self):
        wid = self.reviewed()
        for n in (1, 2, 3):
            self.assertEqual(self.assert_skipped(wid)[1]["routine"]["idle_skips"], n)
        self.assert_fired(wid, "full review due (every 4 due times)")
        self.review(wid)
        work = self.work(wid)
        self.assertEqual(work["routine"]["idle_skips_since_review"], 0)
        self.assertEqual(work["routine"]["idle_skips"], 3)
        self.assert_skipped(wid)

    def test_full_every_is_configurable(self):
        wid = self.reviewed()
        self.s.routine_idle_skip("hourly-check", True, full_every=2)
        self.assert_skipped(wid)
        self.assert_fired(wid, "full review due (every 2 due times)")

    def test_full_every_below_one_is_refused(self):
        self.reviewed()
        for bad in (0, -1, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.s.routine_idle_skip("hourly-check", True, full_every=bad)

    def test_full_every_one_never_skips(self):
        wid = self.reviewed()
        self.s.routine_idle_skip("hourly-check", True, full_every=1)
        self.assert_fired(wid, "full review due (every 1 due times)")

    def test_a_session_can_review_after_skips(self):
        wid = self.reviewed()
        self.s.routine_idle_skip("hourly-check", True, full_every=2)
        self.assert_skipped(wid)
        self.assert_fired(wid, "full review due (every 2 due times)")
        self.review(wid)  # the cycle routines_due shows still matches anchor_at after a skip
        self.assertEqual(self.work(wid)["status"], "waiting")


class OnlyHourlyKinds(IdleCase):
    """h1: dream and compact always run, even if idle_skip were set on them."""

    def test_dream_always_runs(self):
        wid = self.reviewed(kind="dream", every=1440)
        self.set_routine(wid, idle_skip=True, idle_full_every=4)
        fired, work = self.due(wid)
        self.assertEqual(len(fired), 1)
        self.assertNotIn("idle_check", work["routine"])

    def test_switch_refuses_other_kinds(self):
        self.seed("dream", 1440)
        with self.assertRaises(ValueError):
            self.s.routine_idle_skip("dream", True)

    def test_kinds(self):
        self.assertEqual(routines.IDLE_SKIP_KINDS, ("hourly-check", "team-review"))


class Switch(IdleCase):
    """h4: seeded on; absent or off runs every due time."""

    def test_seed_turns_it_on(self):
        wid = self.seed()
        r = self.work(wid)["routine"]
        self.assertIs(r["idle_skip"], True)
        self.assertEqual(r["idle_full_every"], 4)
        dream = self.work(self.seed("dream", 1440))["routine"]
        self.assertNotIn("idle_skip", dream)

    def test_off_runs(self):
        wid = self.reviewed()
        self.s.routine_idle_skip("hourly-check", False)
        fired, work = self.due(wid)
        self.assertEqual(len(fired), 1)

    def test_absent_runs(self):
        wid = self.reviewed()
        self.raw("works", wid, lambda w: w["routine"].pop("idle_skip"))
        fired, work = self.due(wid)
        self.assertEqual(len(fired), 1)

    def test_switch_is_owner_only(self):
        self.seed()
        run = self.s.run_begin()
        sess = Store(self.home, run_id=run["id"])
        try:
            with self.assertRaises(ValueError):
                sess.routine_idle_skip("hourly-check", False)
        finally:
            sess.close()

    def test_cli_switch(self):
        wid = self.seed()
        self.s.close()
        code, out, err = call(["--home", str(self.home), "routine", "idle-skip", "hourly-check", "off"])
        self.assertEqual(code, 0, err)
        self.s = Store(self.home)
        self.assertIs(self.work(wid)["routine"]["idle_skip"], False)
        self.s.close()
        code, out, err = call(["--home", str(self.home), "routine", "idle-skip", "hourly-check", "on",
                               "--full-every", "6"])
        self.assertEqual(code, 0, err)
        self.s = Store(self.home)
        self.assertEqual(self.work(wid)["routine"]["idle_full_every"], 6)
        self.assertIs(self.work(wid)["routine"]["idle_skip"], True)

    def test_cli_refused_in_a_session(self):
        self.seed()
        run = self.s.run_begin()["id"]
        code, out, err = call(["--home", str(self.home), "routine", "idle-skip", "hourly-check", "off"],
                              env={authority.SESSION_ENV: run, authority.HOME_ENV: str(self.home)})
        self.assertNotEqual(code, 0, out)
        self.assertIn("owner_only", err)


class Changed(IdleCase):
    """h2: each change since the last review runs the session, with its own reason."""

    def test_new_event(self):
        wid = self.reviewed()
        self.s.feed("bo", "hello")
        self.assert_fired(wid, "new events")

    def test_question_answered(self):
        wid = self.reviewed()
        with self.s._tx():
            self.s._save("questions", dict(id="question-" + "1" * 32, status="answered", answered_at=timestamp(),
                                           to="bo", body="?"), "test.raw")
        self.assert_fired(wid, "a question was answered")

    def test_job_ended(self):
        wid = self.reviewed()
        with self.s._tx():
            self.s._save("jobs", dict(id="job-" + "1" * 32, work_id=wid, status="exited", started_at=timestamp(),
                                      ended_at=timestamp()), "test.raw")
        self.assert_fired(wid, "a job ended")

    def test_ready_work(self):
        other = self.s.work_put(title="something to do", status="ready")["id"]
        wid = self.reviewed()
        self.assertEqual(self.work(other)["status"], "ready")
        self.assert_fired(wid, "work in ready status")

    def test_another_wake_reached(self):
        far = timestamp(now() + timedelta(days=3))
        other = self.s.work_put(title="later", status="waiting", waiting_for="time", wake_at=far)["id"]
        wid = self.reviewed()
        due = timestamp(routines.parse(self.work(wid)["wake_at"]) + timedelta(seconds=1))
        self.raw("works", other, lambda w: w.update(wake_at=timestamp(now() - timedelta(minutes=1))))
        # due_events would fire the other work first (ready); the helper sees the reached wake on its own.
        with self.s._tx():
            self.raw_updated(other)
            reason = self.s._idle_reason(self.work(wid), due)
        self.assertEqual(reason, "another work's wake_at was reached")

    def raw_updated(self, work_id):
        """Put the other work's updated_at back before the review, so only its wake_at is new."""
        record = self.s._get("works", work_id)
        record["updated_at"] = "2000-01-01T00:00:00.000000Z"
        self.s._save("works", record, "test.raw")

    def test_work_changed(self):
        wid = self.reviewed()
        far = timestamp(now() + timedelta(days=3))
        self.s.work_put(title="new plan", status="waiting", waiting_for="time", wake_at=far)
        self.assert_fired(wid, "work changed since the last review")

    def test_failure_since_review(self):
        wid = self.reviewed()
        self.set_routine(wid, failures=[dict(at=timestamp(), reason="left ready", run="run-x")])
        self.assert_fired(wid, "failed since the last review")

    def test_old_failure_does_not_block(self):
        wid = self.reviewed()
        self.set_routine(wid, failures=[dict(at="2000-01-01T00:00:00.000000Z", reason="left ready", run="run-x")])
        self.assert_skipped(wid)

    def test_quarantined(self):
        """A quarantined routine is ready, so due_events never reaches it; the helper still refuses to skip it."""
        wid = self.reviewed()
        self.set_routine(wid, quarantine=dict(at=timestamp(), reason="left ready", run="run-x"))
        due = timestamp(routines.parse(self.work(wid)["wake_at"]) + timedelta(seconds=1))
        self.assertEqual(self.s._idle_reason(self.work(wid), due), "quarantined")

    def test_quarantine_recovery_review(self):
        wid = self.reviewed()
        self.set_routine(wid, last_review=dict(self.work(wid)["routine"]["last_review"], state="quarantined"))
        self.assert_fired(wid, "last review was a quarantine recovery")

    def test_new_outbox_problem(self):
        wid = self.reviewed()
        self.message(timestamp())
        self.assert_fired(wid, "new outbox problem")

    def test_old_outbox_problem_does_not_block(self):
        wid = self.reviewed()
        self.message("2000-01-01T00:00:00.000000Z")
        self.assert_skipped(wid)

    def message(self, created):
        """An undelivered message to an address no channel routes (no_route once 10 min old)."""
        with self.s._tx():
            self.s._save("messages", dict(id="message-" + "2" * 32, to="nobody-routes-this", body="x", kind="message",
                                          created_at=created, deliveries={}), "test.raw")
        self.assertEqual(self.s.delivery_summary(self.s._get("messages", "message-" + "2" * 32)), "pending")


class FailOpen(IdleCase):
    """h2: an input that can't be evaluated runs the session."""

    def test_error_runs_the_review(self):
        wid = self.reviewed()
        with mock.patch.object(Store, "outbox_stuck_from", side_effect=RuntimeError("boom")):
            self.assert_fired(wid, "could not evaluate (RuntimeError)")

    def test_missing_reviewing_run_runs_the_review(self):
        wid = self.reviewed()
        self.set_routine(wid, last_review=dict(self.work(wid)["routine"]["last_review"], run="run-" + "9" * 32))
        self.assert_fired(wid, "no previous review")

    def test_reference_is_the_reviewing_runs_start(self):
        """An input that arrived while the reviewing session ran (before its re-arm) still counts as new."""
        wid = self.seed()
        self.due(wid)
        run = self.s.run_begin()
        self.s.feed("bo", "arrived mid-session")
        sess = Store(self.home, run_id=run["id"])
        try:
            sess.routine_rearm(wid, "reviewed", cycle=sess.work_get(wid)["routine"]["anchor_at"])
        finally:
            sess.close()
        self.s.run_finish(run["id"], "done")
        self.assert_fired(wid, "new events")


class Usage(IdleCase):
    """h3: `usage` shows the skip count; the session snapshot does not grow."""

    def test_usage_cli_shows_skips(self):
        wid = self.reviewed()
        self.assert_skipped(wid)
        self.s.close()
        code, out, err = call(["--home", str(self.home), "usage"])
        self.assertEqual(code, 0, err)
        skips = json.loads(out)["idle_skips"]
        self.assertEqual([(r["kind"], r["idle_skip"], r["idle_skips"]) for r in skips], [("hourly-check", True, 1)])
        self.assertIsNotNone(skips[0]["last_idle_skip_at"])
        self.s = Store(self.home)

    def test_snapshot_usage_unchanged(self):
        wid = self.reviewed()
        self.assert_skipped(wid)
        self.assertNotIn("idle_skips", self.s.usage(days=3))

    def test_routine_list_shows_skips(self):
        wid = self.reviewed()
        self.assert_skipped(wid)
        row = [r for r in self.s.routine_list()["routines"] if r["work_id"] == wid][0]
        self.assertEqual((row["idle_skip"], row["idle_skips"]), (True, 1))


class Upgrade(unittest.TestCase):
    """h4: upgrade cost-defaults lists an unset idle skip as a change and turns it on, unless --keep/--keep-idle;
    an explicit off is obeyed."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "root"
        self.root.mkdir(mode=0o700)
        self.h = {n: self.root / n for n in ("ana", "bo", "cy")}
        for n, home in self.h.items():
            with Store(home) as s:
                s.initialize(n.title(), "engineer")
                s.routine_seed(["dream", "compact", "hourly-check"])
                wid = [w for w in s.work_list("open") if (w.get("routine") or {}).get("kind") == "hourly-check"][0]
                with s._tx():
                    rec = s._get("works", wid["id"])
                    if n == "cy":
                        rec["routine"]["idle_skip"] = False  # the owner's explicit off
                    else:
                        rec["routine"].pop("idle_skip")  # an older home: never set
                    s._save("works", rec, "test.raw")

    def idle(self, n):
        with Store(self.h[n]) as s:
            w = [w for w in s.work_list("open") if (w.get("routine") or {}).get("kind") == "hourly-check"][0]
            return w["routine"].get("idle_skip", "unset")

    def cost(self, *argv):
        return call(["--home", str(self.h["ana"]), "upgrade", "cost-defaults", "--all-homes", "--by", "vesper",
                     *argv])

    def test_state_names_unset(self):
        self.assertIn("hourly-check: %s (every idle due time starts a session)" % costdefaults.NO_IDLE_SKIP,
                      costdefaults.state(self.h["ana"])["problems"])
        self.assertEqual(costdefaults.state(self.h["cy"])["problems"], [])

    def test_dry_run_lists_it(self):
        code, out, err = self.cost()
        self.assertEqual(code, 0, err)
        line = [ln for ln in out.splitlines() if "/ana (" in ln][0]
        self.assertIn("would turn idle skip on for hourly-check", line)
        self.assertIn("-> already on the cost defaults", [ln for ln in out.splitlines() if "/cy (" in ln][0])
        self.assertIn("dry run: nothing written; run again with --confirm", out)
        self.assertEqual(self.idle("ana"), "unset")

    def test_confirm_turns_it_on(self):
        code, out, err = self.cost("--confirm")
        self.assertEqual(code, 0, err)
        self.assertEqual((self.idle("ana"), self.idle("bo"), self.idle("cy")), (True, True, False))
        self.assertEqual(costdefaults.state(self.h["ana"])["problems"], [])

    def test_keep_idle_leaves_it_unset(self):
        code, out, err = self.cost("--confirm", "--keep-idle", str(self.h["bo"]))
        self.assertEqual(code, 0, err)
        self.assertEqual((self.idle("ana"), self.idle("bo")), (True, "unset"))
        self.assertIn("idle skip left unset for hourly-check (--keep-idle)",
                      [ln for ln in out.splitlines() if "/bo (" in ln][0])

    def test_keep_leaves_it_unset(self):
        code, out, err = self.cost("--confirm", "--keep", str(self.h["bo"]))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.idle("bo"), "unset")

    def test_keep_idle_naming_no_home_is_a_usage_error(self):
        code, out, err = self.cost("--keep-idle", str(self.root / "nobody"))
        self.assertEqual(code, 2, out)


if __name__ == "__main__":
    unittest.main()
