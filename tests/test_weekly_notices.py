"""Owner warnings: fake clock, route and employee only."""
import json
import unittest
from datetime import timedelta
from unittest import mock

from synthetics import weekly
from synthetics.store import Store
from tests import test_weekly as fixtures

NOW = fixtures.NOW


class Notices(unittest.TestCase):
    setUp = fixtures.Commands.setUp
    call = fixtures.Commands.call

    def arm(self, **kwargs):
        self.file.write_text(json.dumps(dict(fixtures.RULE, **kwargs)))
        self.call("--install-weekly", self.file, "--enable-notices")

    def evaluate(self, count, at=NOW, **kw):
        rows = [fixtures.run(i, at, **kw) for i in range(count)]
        with Store(self.home) as store:
            weekly.evaluate(store, at, rows)
            return store._all("messages")

    def test_explicit(self):
        self.call("--enable-notices", ok=False)
        self.call("--weekly", "--enable-notices", ok=False)
        self.assertIn("owner-only", self.call("--install-weekly", self.file, "--enable-notices",
                                             session=True, ok=False))
        self.call("--install-weekly", self.file)
        self.assertFalse(self.evaluate(100))
        self.arm()
        path = self.home / "weekly.json"
        path.write_bytes(self.file.read_bytes() + b" ")
        self.assertFalse(self.evaluate(100))
        self.assertIn("off", self.call("--weekly"))
        self.call("--install-weekly", self.file)
        self.assertFalse(self.evaluate(100))
        self.arm()
        self.call("--clear-weekly")
        path.write_bytes(self.file.read_bytes())
        self.assertFalse(self.evaluate(100))

    def test_levels(self):
        self.arm()
        self.assertFalse(self.evaluate(79))
        for n, name, level, i in [
            (80, "Usage is getting high", "background", 1),
            (90, "Usage is high", "background", 2),
            (100, "Weekly allowance reached", "normal", 3),
        ]:
            messages = self.evaluate(n)
            self.assertEqual(len(messages), i)
            m = messages[-1]
            self.assertEqual((m["to"], m.get("level", "normal")), ("person", level))
            self.assertFalse(m.get("project"))
            self.assertLessEqual(len(m["body"].splitlines()), 3)
            for part in ("Nobody", "about %s of 100 sessions this week. %s" % (n, name),
                         "Dec 14", "warning only; work keeps going", "unchanged idle checks",
                         "batch FYIs", "defer optional background research"):
                self.assertIn(part, m["body"])
            reading = weekly.compute([fixtures.run(j) for j in range(n)], NOW, fixtures.RULE)
            self.assertIn(name + ".", weekly.render("Nobody", reading, fixtures.RULE))
            self.assertEqual(self.evaluate(n), messages)
        self.assertIn("queued", self.call("--weekly"))

    def test_jump_and_reinstall(self):
        self.arm()
        self.assertEqual(len(self.evaluate(101)), 1)
        self.call("--clear-weekly")
        self.arm()
        self.assertEqual(len(self.evaluate(81)), 1)
        self.assertEqual(len(self.evaluate(81, NOW + timedelta(days=7))), 2)
        self.arm(allowance=50)
        self.assertEqual(len(self.evaluate(81)), 3)

    def test_rolling(self):
        self.arm(window={"kind": "rolling7d"})
        for count in (92, 76, 92, 75):
            messages = self.evaluate(count)
            self.assertEqual(len(messages), 1)
            self.assertIn("expires", messages[0]["body"])
        self.assertEqual(len(self.evaluate(80)), 2)

    def test_missing(self):
        self.arm(unit="usd_equivalent", allowance=10, window={"kind": "rolling7d"})
        self.assertFalse(self.evaluate(20))
        with Store(self.home) as store:
            weekly.evaluate(store, NOW, [fixtures.run(1), fixtures.run(2, cost=9)])
        messages = self.evaluate(1, cost=2)
        self.assertIn("estimate may be low", messages[0]["body"])
        self.assertEqual(len(self.evaluate(1, cost=9)), 2)

    def test_atomic(self):
        self.arm()
        with mock.patch.object(weekly, "_save_state", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.evaluate(80)
        with Store(self.home) as s:
            self.assertFalse(s._all("messages"))
        self.assertEqual(len(self.evaluate(80)), 1)

    def seed(self, count=1):
        with Store(self.home) as s:
            s.db.execute("DELETE FROM runs")
            for i in range(count):
                s._save("runs", fixtures.run(i, NOW, summary="SECRET", tokens={"input": 7}), "test")

    @mock.patch("synthetics.weekly.now", return_value=NOW)
    def test_idle(self, clock):
        from synthetics.engine import Engine
        self.seed()
        self.arm(allowance=1)
        worker = Engine(self.home, None)
        stop = mock.Mock()
        stop.is_set.side_effect = [False, False, True]
        with mock.patch.object(weekly, "projection", wraps=weekly.projection) as scan:
            worker.serve(stop=stop)
            self.assertEqual(scan.call_count, 1)
            clock.return_value += timedelta(days=1)
            worker._step()
            self.assertEqual(scan.call_count, 2)
            clock.return_value = NOW
            worker._step()
            self.assertEqual(scan.call_count, 3)
        with Store(self.home) as s:
            self.assertEqual(len(s._all("messages")), 1)
            self.assertNotIn("SECRET", str(list(weekly.projection(s))))
            self.assertEqual(weekly.compute(weekly.projection(s), NOW, fixtures.RULE),
                             weekly.compute(s._all("runs"), NOW, fixtures.RULE))

    def test_failure_after(self):
        from synthetics.engine import Engine
        self.seed(0)
        self.arm(allowance=1)
        worker = Engine(self.home, None)

        def fail():
            self.seed()
            raise RuntimeError("original")

        with mock.patch.object(worker, "_step", side_effect=fail), mock.patch.object(weekly, "now", return_value=NOW):
            with self.assertRaisesRegex(RuntimeError, "original"):
                worker.run()
        with Store(self.home) as s:
            self.assertEqual(len(s._all("messages")), 1)

    @mock.patch("synthetics.weekly.now", return_value=NOW)
    def test_route_backoff(self, clock):
        from synthetics.engine import Engine
        self.seed()
        self.arm(allowance=1)
        updates = []
        worker = Engine(self.home, None, on_update=updates.append)
        route = self.home / "humans.json"
        raw = route.read_bytes()
        route.unlink()
        worker.run()
        worker._step()
        self.assertEqual(sum(u["type"] == "weekly_failed" for u in updates), 1)
        with Store(self.home) as s:
            self.assertFalse(s._all("messages"))
        route.write_bytes(raw)
        clock.return_value += timedelta(minutes=2)
        worker._step()
        with Store(self.home) as s:
            self.assertEqual(len(s._all("messages")), 1)

    def test_delivery(self):
        self.arm()
        m, = self.evaluate(80)
        for outcome, label in [("uncertain", "uncertain"), ("failed", "failed"), ("delivered", "delivery confirmed")]:
            with Store(self.home) as s:
                m["channel_states"] = {"fake": {"state": outcome}}
                s._save("messages", m, "test")
            self.assertIn("Last warning: " + label, self.call("--weekly"))
            self.assertEqual(len(self.evaluate(80)), 1)

    def test_clear_during_read(self):
        self.arm(allowance=1)

        def interrupt():
            self.call("--clear-weekly")
            yield fixtures.run(1)

        with Store(self.home) as s:
            weekly.evaluate(s, NOW, interrupt())
            self.assertFalse(s._all("messages"))
            self.assertNotIn("enabled", weekly._state(s))

    def test_compact(self):
        self.arm(unit="usd_equivalent", allowance=1)
        body = self.evaluate(1, cost=1.23456789012345e+90)[0]["body"]
        self.assertLess(len(body.split("about ")[1].split(" of ")[0]), 14)

    @mock.patch("synthetics.weekly.now", return_value=NOW)
    def test_hold_then_admit(self, clock):
        from synthetics.engine import Engine
        from tests.test_engine import Brain
        self.seed()
        self.arm(allowance=1)
        brain = Brain(lambda ctx: None)
        with Store(self.home) as s:
            s.feed("test", "hello")
            hold = s.worker_hold_acquire({})
        self.assertEqual(Engine(self.home, brain).run(), [])
        with Store(self.home) as s:
            self.assertEqual(len(s._all("messages")), 1)
            s.worker_hold_release(hold["token"])
        self.assertEqual(len(Engine(self.home, brain).run()), 1)
        self.assertEqual(brain.calls, 1)

    def test_restore(self):
        from synthetics import satchel
        self.arm()
        satchel.extract(self.home, self.home.parent)
        with Store(self.home) as s:
            self.assertIn("enabled", weekly._state(s))
            satchel._restore_store(s, "backup", NOW.isoformat(), True, "test", {})
            self.assertFalse(weekly._state(s))
        self.assertFalse(self.evaluate(100))

    def test_retire(self):
        self.arm()
        self.evaluate(80)
        later = NOW + timedelta(days=20)
        with mock.patch.object(weekly, "now", return_value=later):
            self.arm(allowance=10)
        self.evaluate(10, later)
        with Store(self.home) as s:
            self.assertEqual(len(weekly._state(s)["history"]), 2)
        self.evaluate(10, later + timedelta(days=16))
        with Store(self.home) as s:
            self.assertEqual(len(weekly._state(s)["history"]), 1)

    def test_rollback(self):
        self.arm()
        with Store(self.home) as s:
            for table in ("messages", "audit", "weekly_state"):
                s.db.execute("CREATE TEMP TRIGGER fault BEFORE INSERT ON " + table +
                             " BEGIN SELECT RAISE(ABORT, 'fault'); END")
                import sqlite3
                with self.assertRaisesRegex(sqlite3.IntegrityError, "fault"):
                    weekly.evaluate(s, NOW, [fixtures.run(i) for i in range(80)])
                self.assertFalse(s._all("messages"))
                self.assertNotIn("history", weekly._state(s))
                s.db.execute("DROP TRIGGER fault")
        self.assertEqual(len(self.evaluate(80)), 1)

    def test_projection(self):
        self.seed(0)
        with Store(self.home) as s:
            for i, cost in enumerate([1.0000000000000002, 5e-324, 1e308, True, None]):
                s._save("runs", fixtures.run(i, created_at=None, cost=cost, tokens={"input": 2**55 + i},
                                            executor="configured", executor_config={"adapter": "codex-cli"}), "test")
            rows = sorted(weekly.projection(s), key=lambda r: r["id"])
            self.assertEqual(rows, sorted(s._all("runs"), key=lambda r: r["id"]))
            self.assertIs(rows[3]["cost"], True)

    @mock.patch("synthetics.weekly.now", return_value=NOW)
    def test_future_and_expiry(self, clock):
        self.seed(0)
        self.arm(window={"kind": "rolling7d"}, allowance=1)
        worker = weekly.Warnings()
        with Store(self.home) as s:
            future = NOW + timedelta(hours=1)
            s._save("runs", fixtures.run(1, future), "test")
            worker.poll(s, self.fail)
            self.assertFalse(s._all("messages"))
            clock.return_value = future
            worker.poll(s, self.fail)
            self.assertEqual(len(s._all("messages")), 1)
            clock.return_value += timedelta(days=7)
            worker.poll(s, self.fail)
            record, = weekly._state(s)["history"].values()
            self.assertEqual(record["high"], 0)

    def test_invalid_no_rearm(self):
        self.arm(window={"kind": "rolling7d"})
        self.evaluate(90)
        self.evaluate(1, started_at="invalid")
        self.assertEqual(len(self.evaluate(90)), 1)

    @mock.patch("synthetics.weekly.now", return_value=NOW)
    def test_success_after(self, clock):
        from synthetics.engine import Engine
        self.seed(0)
        self.arm(allowance=1)
        worker = Engine(self.home, None)

        def success():
            self.seed()
            return "completed"

        with mock.patch.object(worker, "_step", side_effect=success):
            self.assertEqual(worker.run(), ["completed"])
        with Store(self.home) as s:
            self.assertEqual(len(s._all("messages")), 1)

    def test_edit_during_read(self):
        self.arm(allowance=1)

        def interrupt():
            (self.home / "weekly.json").write_text(json.dumps(fixtures.RULE))
            yield fixtures.run(1)

        with Store(self.home) as s:
            weekly.evaluate(s, NOW, interrupt())
            self.assertFalse(s._all("messages"))
            self.assertNotIn("history", weekly._state(s))
