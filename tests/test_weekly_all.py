"""Combined weekly estimates in disposable owner homes."""
import json
import unittest
from unittest import mock

from synthetics.store import Store
from tests import test_weekly as fixtures


class Combined(unittest.TestCase):
    call = fixtures.Commands.call

    def setUp(self):
        fixtures.Commands.setUp(self)
        self.other = self.home.parent / "other"
        with Store(self.other) as s:
            s.initialize("Second", "test")
            s.channel_register("fake", "b" * 64, ["fake:"], "test", ["person"])
            (self.other / "humans.json").write_text('{"default_human":"person"}')
            s.run_finish(s.run_begin(event_ids=[])["id"], "SECRET")
        self.rule = dict(fixtures.RULE, window={"kind": "rolling7d"}, allowance=1)
        self.file.write_text(json.dumps(self.rule))
        self.call("--install-weekly", self.file, "--enable-notices")
        self.path = self.other / "weekly.json"

    def read(self):
        with mock.patch.object(Store, "__init__", side_effect=AssertionError):
            raw = self.call("--all-homes")
        for secret in ("person", "SECRET", "trim_optional", "notify"):
            self.assertNotIn(secret, raw)
        report = json.loads(raw)
        return [r["weekly"] for r in report["employees"]], report["weekly_totals"]

    def test_reference_cap_not_multiplied(self):
        self.path.write_bytes(self.file.read_bytes())
        (armed, silent), (total,) = self.read()
        self.assertTrue(armed["notices"])
        self.assertFalse(silent["notices"])
        self.assertFalse(armed["pacing"])
        self.assertEqual(armed["level"], "limit")
        self.assertEqual(armed["remaining"], "0")
        self.assertTrue(armed["next_expiry"])
        self.assertEqual((total["homes"], total["known"], total["reference_cap"]), (2, "2", "1"))
        self.assertTrue(total["partial"])
        (self.home / "weekly.json").write_bytes(self.file.read_bytes() + b" ")
        self.assertFalse(self.read()[0][0]["notices"])

    def test_mixed(self):
        self.path.write_text(json.dumps(dict(self.rule, allowance=10)))
        self.assertIsNone(self.read()[1][0]["reference_cap"])
        self.path.write_text(json.dumps(fixtures.RULE))
        self.assertEqual(len(self.read()[1]), 2)
        self.path.write_text(json.dumps(dict(self.rule, unit="usd_equivalent")))
        rows, totals = self.read()
        self.assertEqual(len(totals), 2)
        self.assertIsNone(rows[1]["known"])
        self.assertIsNone(totals[1]["known"])
        self.assertTrue(totals[1]["partial"])

    def test_missing_and_invalid(self):
        rows, totals = self.read()
        self.assertEqual(rows[1], {"status": "missing"})
        self.assertEqual(totals[0]["homes"], 1)
        self.path.symlink_to(self.file)
        self.assertEqual(self.read()[0][1], {"status": "invalid"})
        self.path.unlink()
        self.path.write_text("SECRET")
        self.assertEqual(self.read()[0][1], {"status": "invalid"})
