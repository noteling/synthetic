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
        for n, name, level, i in [(80, "warn", "background", 1), (90, "high", "background", 2),
                                  (100, "reached", "normal", 3)]:
            messages = self.evaluate(n)
            self.assertEqual(len(messages), i)
            m = messages[-1]
            self.assertEqual((m["to"], m.get("level", "normal")), ("person", level))
            self.assertFalse(m.get("project"))
            self.assertLessEqual(len(m["body"].splitlines()), 3)
            for part in ("Nobody", "about %s of 100 sessions this week (%s)" % (n, name),
                         "Dec 14", "warning only; work keeps going"):
                self.assertIn(part, m["body"])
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
