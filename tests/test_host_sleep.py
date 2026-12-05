"""Gap 12-05: record how long the computer slept during every run (host_slept_s), measured by the engine.

Design: reviews/gap1205/freeze/P0-r0.md (Vesper), Codex GO event-60f84d11 (Q1 Lantern map, Q2 verdict unchanged,
Q3 engine-level) on rulings event-8243687d (R1-R5). Fail-first on ec7fa0ca. Temp homes and fake clocks only.

Clock semantics this rests on (probe 12-05, both supported Pythons on macOS): time.monotonic() is
mach_absolute_time(), which Apple documents as not advancing while the system sleeps. So the brains' subprocess
timeout (wait(timeout=) on time.monotonic) counts AWAKE time only. The engine's reading is brain.default_clocks():
(CLOCK_UPTIME_RAW = awake, CLOCK_MONOTONIC = boot, which keeps counting through sleep). Sleep = boot advance minus
awake advance; wall time = boot advance. A timeout is "slept" when sleep >= 50% of wall, i.e. at least as much sleep
as awake time on top of the full awake timeout, which is why it is expected to be rare.
"""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from synthetics import lantern, lookout, sharedstatus
from synthetics import store as store_module
from synthetics.brain import BrainError, ProviderUnavailable
from synthetics.engine import Engine
from synthetics.store import SESSION_ENV, Store


def clocks(*readings):
    """A fake default_clocks(): each call returns the next (awake, boot) reading; a reading may be an exception."""
    queue = list(readings)
    lock = threading.Lock()

    def read():
        with lock:
            value = queue.pop(0) if queue else None
        if isinstance(value, BaseException):
            raise value
        return value
    return read


def asleep(slept, awake=10.0):
    """Two readings: `awake` seconds awake and `slept` seconds asleep between them."""
    return clocks((100.0, 1000.0), (100.0 + awake, 1000.0 + awake + slept))


class Done:
    def run(self, context):
        return SimpleNamespace(summary="done", cost=0.01)


class Raising:
    def __init__(self, error):
        self.error = error

    def run(self, context):
        raise self.error


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "root" / "home"
        with Store(self.home) as store:
            store.initialize("Vesper", "Maintainer")
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(SESSION_ENV, None)

    def run_engine(self, brain, fake):
        with Store(self.home) as store:
            store.feed("david", "hello")
        with mock.patch.object(Engine, "clocks", staticmethod(fake), create=True):
            try:
                Engine(self.home, brain).run(max_turns=1)
            except BrainError:
                pass
        with Store(self.home) as store:
            return store.run_list(1)[0]


class T1Finished(Base):
    def test_t1_finished_run_records_sleep(self):
        run = self.run_engine(Done(), asleep(600))
        self.assertEqual(run["status"], "finished")
        self.assertEqual(run["host_slept_s"], 600)
        self.assertIs(type(run["host_slept_s"]), int)

    def test_t1_rounds_to_whole_seconds(self):
        self.assertEqual(self.run_engine(Done(), asleep(42.6))["host_slept_s"], 43)


class T2NoReading(Base):
    def test_t2_no_reading_leaves_the_field_absent(self):
        for fake in (clocks(None, None), clocks((1.0, 2.0), None), clocks(None, (1.0, 2.0)),
                     clocks(RuntimeError("clock"), (1.0, 2.0)), clocks((1.0, 2.0), OSError("clock")),
                     clocks("bad", "worse")):
            with self.subTest(fake=fake):
                run = self.run_engine(Done(), fake)
                self.assertEqual(run["status"], "finished")  # a broken clock never breaks a session
                self.assertNotIn("host_slept_s", run)


class T3NoSleep(Base):
    def test_t3_measured_zero_is_stored_as_zero(self):
        run = self.run_engine(Done(), asleep(0, awake=55))
        self.assertIn("host_slept_s", run)
        self.assertEqual(run["host_slept_s"], 0)

    def test_t3_clock_jitter_never_goes_negative(self):
        # boot clock advanced 2 s less than the awake clock: a reading was taken, so 0 is stored, not absent
        for after in ((110.0, 1009.5), (110.0, 1008.0)):
            with self.subTest(after=after):
                run = self.run_engine(Done(), clocks((100.0, 1000.0), after))
                self.assertIn("host_slept_s", run)
                self.assertEqual(run["host_slept_s"], 0)


class T4Timeout(Base):
    def timeout(self, fake):
        return self.run_engine(Raising(BrainError("Claude session exceeded 1800.0 seconds", failure_kind="timeout")),
                               fake)

    def test_t4_mostly_asleep_timeout_is_slept(self):
        run = self.timeout(asleep(1800 * 3, awake=1800))
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["failure_kind"], "slept")
        self.assertEqual(run["host_slept_s"], 5400)

    def test_t4_exactly_half_asleep_is_slept(self):
        self.assertEqual(self.timeout(asleep(1800, awake=1800))["failure_kind"], "slept")

    def test_t4_just_under_half_stays_timeout(self):
        run = self.timeout(asleep(1799, awake=1801))
        self.assertEqual(run["failure_kind"], "timeout")
        self.assertEqual(run["host_slept_s"], 1799)

    def test_t4_no_reading_stays_timeout(self):
        run = self.timeout(clocks(None, None))
        self.assertEqual(run["failure_kind"], "timeout")
        self.assertNotIn("host_slept_s", run)

    def test_t4_no_time_passed_stays_timeout(self):
        run = self.timeout(clocks((5.0, 5.0), (5.0, 5.0)))
        self.assertEqual(run["failure_kind"], "timeout")
        self.assertEqual(run["host_slept_s"], 0)

    def test_t4_q2_verdict_unchanged_slept_timeout_still_quarantines(self):
        """Codex Q2: in this slice a slept timeout is still a failure verdict (counts toward the streak)."""
        from synthetics.engine import failure_streak
        runs = []
        for _ in range(3):
            runs.append(self.timeout(asleep(3600, awake=1800)))
        self.assertEqual([r["failure_kind"] for r in runs], ["slept"] * 3)
        with Store(self.home) as store:
            self.assertIsNotNone(failure_streak(store.run_list(10)))


class T5OtherExits(Base):
    def test_t5_other_failure_keeps_its_kind(self):
        run = self.run_engine(Raising(BrainError("Claude CLI exited with status 1")), asleep(9000))
        self.assertNotIn("failure_kind", run)
        self.assertEqual(run["host_slept_s"], 9000)

    def test_t5_provider_refusal_carries_host_sleep(self):
        run = self.run_engine(Raising(ProviderUnavailable("refused", kind="quota")), asleep(120))
        self.assertEqual(run["provider"]["kind"], "quota")
        self.assertEqual(run["host_slept_s"], 120)
        self.assertNotIn("failure_kind", run)

    def test_t5_slept_provider_classification_unchanged(self):
        """#142 stays byte-identical: the brain's own slept_s is kept as it was; the engine's field is separate."""
        error = ProviderUnavailable("computer slept", kind="slept", api_error="computer_slept", slept_s=900)
        run = self.run_engine(Raising(error), asleep(905))
        self.assertEqual(run["provider"], {"kind": "slept", "status": None, "api_error": "computer_slept",
                                           "reset_at": None, "slept_s": 900})
        self.assertEqual(run["host_slept_s"], 905)

    def test_t5_yielded_run_carries_host_sleep(self):
        from tests.test_mtg_f1_yield import Blocking
        (self.home / "floor.json").write_text('{"enabled": true}')
        with Store(self.home) as store:
            store.feed("david", "hello")
        brain = Blocking()
        brain.home = self.home
        out = {}
        with mock.patch.object(Engine, "clocks", staticmethod(asleep(77)), create=True):
            engine = Engine(self.home, brain)
            engine.YIELD_POLL = 0.02
            thread = threading.Thread(target=lambda: out.setdefault("runs", engine.run()))
            thread.start()
            self.assertTrue(brain.started.wait(10))
            with Store(self.home) as store:
                store.meeting_begin("m1", "stand", grace=0.1)
            thread.join(30)
        self.assertFalse(thread.is_alive())
        with Store(self.home) as store:
            run = store.run_list(1)[0]
        self.assertEqual(run["yielded"], "m1")
        self.assertEqual(run["host_slept_s"], 77)


class T6Store(Base):
    def begin(self):
        with Store(self.home) as store:
            return store.run_begin()

    def test_t6_kinds(self):
        self.assertEqual(store_module.RUN_FAILURE_KINDS, ("timeout", "slept"))

    def test_t6_only_non_negative_ints_are_stored(self):
        for value in (True, False, -1, 1.5, "60", None, [60]):
            with self.subTest(value=value):
                with Store(self.home) as store:
                    run = store.run_begin()
                    self.assertNotIn("host_slept_s", store.run_finish(run["id"], "ok", host_slept_s=value))
                    run = store.run_begin()
                    self.assertNotIn("host_slept_s", store.run_fail(run["id"], "boom", host_slept_s=value))
        with Store(self.home) as store:
            run = store.run_begin()
            self.assertEqual(store.run_finish(run["id"], "ok", host_slept_s=0)["host_slept_s"], 0)
            run = store.run_begin()
            self.assertEqual(store.run_fail(run["id"], "boom", host_slept_s=61)["host_slept_s"], 61)

    def test_t6_lantern_maps_slept_to_host_slept(self):
        """Codex Q1 (a): a slept timeout reads as host_slept in contract 2, the class #142 already uses."""
        self.assertEqual(lantern.failure_class("failed", None, "slept"), "host_slept")
        self.assertEqual(lantern.failure_class("failed", None, "timeout"), "timeout")
        self.assertEqual(lantern.failure_class("failed", None, None), "error")


class T7Lookout(Base):
    def page_for(self, slept):
        run = self.run_engine(Done(), asleep(slept) if slept is not None else clocks(None, None))
        status = sharedstatus.read(self.home)
        row = [r for r in status["runs"] if r["id"] == run["id"]][0]
        return row, lookout.team_page(self.home.parent, agents={})

    def test_t7_below_30_seconds_shows_nothing(self):
        row, html = self.page_for(29)
        self.assertEqual(row["host_slept_s"], 29)
        self.assertNotIn("computer was asleep", html)

    def test_t7_30_seconds_reads_about_1_min(self):
        _, html = self.page_for(30)
        self.assertIn("computer was asleep about 1 min", html)

    def test_t7_an_hour_reads_about_60_min(self):
        _, html = self.page_for(3600)
        self.assertIn("computer was asleep about 60 min", html)

    def test_t7_absent_shows_nothing(self):
        row, html = self.page_for(None)
        self.assertNotIn("host_slept_s", row)
        self.assertNotIn("computer was asleep", html)

    def test_t7_threshold_is_the_brain_threshold(self):
        from synthetics.brain import SLEPT_MIN_SECONDS
        self.assertEqual(lookout.SLEPT_SHOW_SECONDS, SLEPT_MIN_SECONDS)
        self.assertEqual(lookout._slept_note({"host_slept_s": 89}), " (computer was asleep about 1 min)")
        self.assertEqual(lookout._slept_note({"host_slept_s": 90}), " (computer was asleep about 2 min)")

    def test_t7_bad_value_in_status_json_shows_nothing(self):
        for value in ("<b>600</b>", True, -60, 60.5):
            with self.subTest(value=value):
                self.assertEqual(lookout._slept_note({"host_slept_s": value}), "")


class T8CodexExecutor(Base):
    def test_t8_a_brain_without_clocks_still_gets_measured(self):
        """The Codex executor takes no clock readings; the engine measures around any brain."""
        brain = Done()
        brain.backend = "codex"
        self.assertFalse(hasattr(brain, "clocks"))
        self.assertEqual(self.run_engine(brain, asleep(300))["host_slept_s"], 300)


if __name__ == "__main__":
    unittest.main()
