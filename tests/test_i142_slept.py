"""#142: a Claude session cut by the Mac sleeping (api_error "computer_slept") counted toward the three-failure stop.
It is now a provider pause of kind "slept" (Lookout reason host_slept) when the engine itself measured the sleep:
no failure count, no routine quarantine, no probation verdict, no owner message, retry after 1 min backing off to
1 h. A computer_slept claim without a measured sleep stays an ordinary failure, so a crash loop still stops.
Fail-first on 0a90105c. The result line is SYNTHETIC: built from the fields of run-48a644b3 (11-23), text replaced.
Untested against a real sleep."""

import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synthetics import brain as brainmod
from synthetics.brain import BrainError, ClaudeBrain, ProviderUnavailable
from synthetics.engine import PROVIDER_IDLE, ProviderStep, WorkerStopped, failure_streak
from synthetics.store import Store
from tests import test_rtn_p1_routines as rp1
from tests.test_i98_engine import OBSERVED, Base, FakeCli, Seq, quota
from tests.test_i138_auth import AUTH_SYNTHETIC

# SYNTHETIC: the fields of run-48a644b3's result line (terminal_reason, api_error, status/type None, turns,
# duration_ms, cost); the result text is not copied.
SLEPT_SAMPLE = {"type": "result", "subtype": "success", "is_error": True, "num_turns": 22, "duration_ms": 103750,
                "total_cost_usd": 1.91, "terminal_reason": "api_error", "api_error": "computer_slept",
                "api_error_status": None, "api_error_type": None, "result": "synthetic sample"}
ORDINARY = "Claude CLI exited with status 1"


def classify(raw, slept_s):
    try:
        return brainmod.classify_provider(raw, slept_s=slept_s)
    except TypeError:  # before #142 there is no measured sleep to pass
        return brainmod.classify_provider(raw)


def slept(seconds=900):
    """What ClaudeBrain raises for the sample when the engine measured `seconds` of sleep."""
    return classify(SLEPT_SAMPLE, seconds) or BrainError(ORDINARY + ". See stderr.")


class T1Classify(unittest.TestCase):
    def test_t1_measured_sleep_is_slept(self):
        error = classify(SLEPT_SAMPLE, 900)
        self.assertIsInstance(error, ProviderUnavailable)
        self.assertEqual(error.kind, "slept")
        self.assertIsNone(error.reset_at)
        self.assertEqual(error.provider()["slept_s"], 900)
        self.assertEqual(error.cost, 1.91)

    def test_t1_no_or_short_measured_sleep_stays_a_failure(self):
        for seconds in (None, 0, 29, 29.9, -5):
            with self.subTest(seconds=seconds):
                self.assertIsNone(classify(SLEPT_SAMPLE, seconds))
        self.assertEqual(classify(SLEPT_SAMPLE, 30).kind, "slept")

    def test_t1_threshold_is_30_seconds(self):
        self.assertEqual(getattr(brainmod, "SLEPT_MIN_SECONDS", None), 30)

    def test_t1_measured_sleep_alone_never_classifies(self):
        other = dict(SLEPT_SAMPLE, api_error="something_else")
        self.assertIsNone(classify(other, 900))
        self.assertIsNone(classify(dict(SLEPT_SAMPLE, terminal_reason="completed"), 900))

    def test_t1_other_kinds_carry_no_slept_s(self):
        self.assertNotIn("slept_s", classify(OBSERVED, 900).provider())


class T2Order(unittest.TestCase):
    def test_t2_auth_and_quota_win_over_computer_slept(self):
        self.assertEqual(classify(dict(AUTH_SYNTHETIC, api_error="computer_slept"), 900).kind, "auth")
        self.assertEqual(classify(dict(OBSERVED, api_error="computer_slept"), 900).kind, "quota")
        outage = dict(SLEPT_SAMPLE, api_error_status=529)
        self.assertEqual(classify(outage, 900).kind, "outage")


class T3Serve(Base):
    def bounded(self):
        """A wrong path must fail, not hang: serve is stopped after 30 s."""
        stop = threading.Event()
        guard = threading.Timer(30, stop.set)
        guard.start()
        self.addCleanup(guard.cancel)
        return stop

    def serve(self, script):
        self.feed()
        stop = threading.Event()
        brain = Seq(script, stop=stop)
        engine = self.engine(brain)
        engine.provider_backoff = (0.0,) * 5
        engine.slept_backoff = (0.0,) * 5
        guard = threading.Timer(30, stop.set)  # bounded: a wrong path must fail, not hang
        guard.start()
        self.addCleanup(guard.cancel)
        engine.serve(poll_seconds=0.01, retry_seconds=0.01, stop=stop)
        return brain

    def test_t3_three_slept_sessions_do_not_stop_serve(self):
        brain = self.serve([slept(), slept(), slept(), None])  # today: WorkerStopped after 3
        self.assertEqual(len(brain.contexts), 4)
        self.assertIsNone(failure_streak(self.runs()))
        kinds = [(r.get("provider") or {}).get("kind") for r in self.runs()]
        self.assertEqual(kinds.count("slept"), 3)
        self.assertEqual([(r.get("provider") or {}).get("slept_s") for r in self.runs() if r.get("provider")],
                         [900, 900, 900])

    def test_t4_crash_loop_guard_unmeasured_claims_still_stop(self):
        self.feed()
        engine = self.engine(Seq([slept(0), slept(None), slept(29)]))
        engine.slept_backoff = (0.0,) * 5
        with self.assertRaises(WorkerStopped):
            engine.serve(poll_seconds=0.01, retry_seconds=0.01, stop=self.bounded())
        self.assertTrue(all(not r.get("provider") for r in self.runs()))

    def test_t5_mixed_slept_neither_counts_nor_resets(self):
        boom = BrainError("boom")
        self.feed()
        engine = self.engine(Seq([boom, slept(), BrainError("boom2"), BrainError("boom3"), None]))
        engine.slept_backoff = (0.0,) * 5
        with self.assertRaises(WorkerStopped):
            engine.serve(poll_seconds=0.01, retry_seconds=0.01, stop=self.bounded())
        statuses = [(r["status"], bool(r.get("provider"))) for r in self.runs()[:4]]
        self.assertEqual(statuses, [("failed", False), ("failed", False), ("failed", True), ("failed", False)])


class T6SideEffects(Base):
    def test_t6_no_message_pause_and_inputs_pending(self):
        event = self.feed()
        engine = self.engine(Seq([slept()]))
        self.assertIsInstance(engine._step(), ProviderStep)
        self.assertEqual(self.outbox(), [])
        row = self.pause_row(engine)
        self.assertEqual(row["kind"], "slept")
        self.assertEqual(self.pause(engine)["reason"], "host_slept")
        self.assertEqual(self.pause(engine)["kind"], "slept")
        self.assertIs(engine._step(), PROVIDER_IDLE)
        with Store(self.home) as store:
            self.assertEqual([e["id"] for e in store.event_pending()], [event["id"]])

    def test_t6_lookout_reason_is_host_slept(self):
        from synthetics import sharedstatus
        self.feed()
        engine = self.engine(Seq([slept()]))
        engine._step()
        paused = sharedstatus.read(self.home)["session"]["paused"]
        self.assertEqual(paused["reason"], "host_slept")
        self.assertEqual(paused["kind"], "slept")

    def test_t6_slept_pause_ends_without_a_resume_message(self):
        self.feed()
        engine = self.engine(Seq([slept(), slept(), None]))
        for _ in range(2):
            self.assertIsInstance(engine._step(), ProviderStep)
            self.age_pause(engine)
        self.assertEqual(engine._step()["status"], "finished")
        self.assertIsNone(self.pause_row(engine))
        self.assertEqual(self.outbox(), [])
        self.assertEqual([a["action"] for a in self.audit()][-1], "provider.resumed")

    def test_t6_open_probation_stays_open(self):
        from tests.test_i138_auth import T5Probation
        helper = T5Probation.__new__(T5Probation)
        helper.home = self.home
        first = helper.controller()
        request = helper.request()
        with Store(self.home) as store:
            first.idle(store, failure_paused=False)
        second = helper.controller()
        self.assertEqual(second.probation, request["id"])
        self.feed()
        engine = self.engine(Seq([slept()]), runtime=second)
        self.assertIsInstance(engine._step(), ProviderStep)
        self.assertEqual(helper.status(request["id"]), "applied_unconfirmed")
        self.assertEqual(second.probation, request["id"])


class T6Quarantine(rp1.RoutineCase):
    def test_t6_ready_routine_is_not_quarantined_by_a_slept_run(self):
        work, run, sess = self.fire_and_capture()
        sess.close()
        self.s.run_fail(run["id"], "provider_unavailable slept", provider=slept().provider())
        self.assertIsNone(self.s.work_get(work["id"])["routine"]["quarantine"])
        self.assertEqual(self.s.run_get(run["id"])["provider"]["slept_s"], 900)

    def test_t6_engine_slept_run_leaves_routine_ready(self):
        from synthetics.engine import Engine
        work, run, sess = self.fire_and_capture()
        sess.close()
        engine = Engine(self.home, Seq([]))
        engine._provider_run(run["id"], slept())
        self.assertIsNone(self.s.work_get(work["id"])["routine"]["quarantine"])


class T7Schedule(Base):
    def test_t7_backoff_60_300_900_1800_3600_cap(self):
        self.feed()
        engine = self.engine(Seq([slept()] * 6))
        got = []
        for _ in range(6):
            before = datetime.now(timezone.utc)
            self.assertIsInstance(engine._step(), ProviderStep)
            next_try = datetime.fromisoformat(self.pause_row(engine)["next_try_at"].replace("Z", "+00:00"))
            got.append(round((next_try - before).total_seconds() / 10) * 10)
            self.age_pause(engine)
        self.assertEqual(got, [60, 300, 900, 1800, 3600, 3600])
        self.assertEqual(self.pause_row(engine)["attempts"], 6)


class T8OtherPause(Base):
    def test_t8_slept_try_in_a_quota_pause_keeps_kind_and_messages(self):
        self.feed()
        engine = self.engine(Seq([quota(), slept(), None]))
        engine._step()
        before = dict(self.pause_row(engine))
        self.age_pause(engine)
        self.assertIsInstance(engine._step(), ProviderStep)
        row = self.pause_row(engine)
        self.assertEqual(row["kind"], "quota")
        self.assertEqual(row["text"], before["text"])
        self.assertEqual(row["attempts"], 2)
        self.assertEqual(self.pause(engine)["reason"], "provider_unavailable")
        self.assertEqual(len(self.outbox()), 1)  # the quota entry only
        self.age_pause(engine)
        engine._step()
        self.assertEqual(len(self.outbox("accepted sessions again")), 1)  # quota pause keeps its resume message

    def test_t8_slept_try_in_an_auth_pause_keeps_auth_fields(self):
        from tests.test_i138_auth import auth
        self.feed()
        engine = self.engine(Seq([auth(), slept()]))
        engine._step()
        before = dict(self.pause_row(engine))
        self.age_pause(engine)
        engine._step()
        row = self.pause_row(engine)
        self.assertEqual((row["kind"], row["auth_told"], row["auth_since"]),
                         ("auth", before["auth_told"], before["auth_since"]))
        self.assertEqual(len(self.outbox()), 1)

    def test_t8_quota_after_a_slept_pause_still_tells_the_owner(self):
        self.feed()
        engine = self.engine(Seq([slept(), quota()]))
        engine._step()
        self.age_pause(engine)
        engine._step()
        self.assertEqual(self.pause_row(engine)["kind"], "quota")
        self.assertEqual(len(self.outbox("refused a session")), 1)


class T9Measure(Base):
    def outcome(self, clocks, stream=True, steps=None):
        fake = FakeCli(Path(self.temp.name), steps or [{"result": SLEPT_SAMPLE, "exit": 1}])
        if fake.counter.exists():
            fake.counter.unlink()
        brain = ClaudeBrain(self.home, executable=str(fake.path), timeout=60, stream_output=stream)
        brain.clocks = clocks
        with self.assertRaises(BrainError) as caught:
            brain.run({"run": {"id": "run-m%d" % stream, "profile": None}})
        return caught.exception

    def test_t9_fake_clocks_measure_900_in_both_modes(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                ticks = iter([(100.0, 1000.0), (105.0, 1905.0)])  # awake +5, boot +905
                error = self.outcome(lambda: next(ticks), stream)
                self.assertIsInstance(error, ProviderUnavailable)
                self.assertEqual(error.kind, "slept")
                self.assertEqual(error.provider()["slept_s"], 900)

    def test_t9_missing_clocks_fail_closed(self):
        error = self.outcome(lambda: None)
        self.assertNotIsInstance(error, ProviderUnavailable)
        self.assertIn(ORDINARY, str(error))

    def test_t9_raising_clocks_fail_closed(self):
        def broken():
            raise OSError("no clock")
        error = self.outcome(broken)
        self.assertNotIsInstance(error, ProviderUnavailable)

    def test_t9_no_sleep_measured_is_ordinary(self):
        ticks = iter([(100.0, 1000.0), (210.0, 1110.0)])
        error = self.outcome(lambda: next(ticks))
        self.assertNotIsInstance(error, ProviderUnavailable)
        self.assertIn(ORDINARY, str(error))

    def test_t9_engine_records_slept_s_on_the_run(self):
        self.feed()
        engine = self.engine(Seq([slept(905)]))
        engine._step()
        self.assertEqual(self.runs()[0]["provider"]["slept_s"], 905)


class T10Clocks(unittest.TestCase):
    """Codex C1 (event-1cbdafee): read both clocks by name, never rely on what time.monotonic is."""

    def fake_time(self, **constants):
        calls = []

        def clock_gettime(which):
            calls.append(which)
            return {8: 40.0, 1: 70.0}[which]
        return calls, SimpleNamespace(clock_gettime=clock_gettime, monotonic=lambda: 999.0, **constants)

    def test_t10_default_clocks_read_uptime_raw_then_monotonic(self):
        calls, fake = self.fake_time(CLOCK_UPTIME_RAW=8, CLOCK_MONOTONIC=1)
        with mock.patch.object(brainmod, "time", fake):
            self.assertEqual(brainmod.default_clocks(), (40.0, 70.0))
        self.assertEqual(calls, [8, 1])

    def test_t10_missing_constant_gives_none(self):
        for constants in ({"CLOCK_MONOTONIC": 1}, {"CLOCK_UPTIME_RAW": 8}, {}):
            with self.subTest(constants=sorted(constants)):
                _calls, fake = self.fake_time(**constants)
                with mock.patch.object(brainmod, "time", fake):
                    self.assertIsNone(brainmod.default_clocks())

    def test_t10_brain_uses_default_clocks(self):
        brain = ClaudeBrain(Path("/tmp"), executable="claude")
        self.assertIs(brain.clocks, brainmod.default_clocks)

    def test_t10_real_clocks_on_this_host(self):
        value = brainmod.default_clocks()
        import time
        if hasattr(time, "CLOCK_UPTIME_RAW"):
            # Only the advance between two readings is used (measured_sleep). The totals can't be compared: on
            # 2026-12-29 the boot clock stood 5.28 s behind the awake one, 80 minutes after a restart.
            time.sleep(0.05)
            after = brainmod.default_clocks()
            for name, start, end in zip(("awake", "boot"), value, after):
                self.assertGreater(end, start, name)
            self.assertGreater(brainmod.measured_sleep(value, after), -1.0)
        else:
            self.assertIsNone(value)


if __name__ == "__main__":
    unittest.main()
