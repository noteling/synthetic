"""Pacing requires separate consent and a confirmed warning for this episode."""
import json
import unittest
from datetime import timedelta

from synthetics import weekly
from synthetics.store import Store
from tests import test_weekly as fixtures

NOW = fixtures.NOW


class Consent(unittest.TestCase):
    setUp = fixtures.Commands.setUp
    call = fixtures.Commands.call

    def install(self, *extra):
        return self.call("--install-weekly", self.file, "--enable-notices", *extra)

    def check(self, count, active, at=NOW, confirm=False):
        rows = [fixtures.run(i, at) for i in range(count)]
        with Store(self.home) as s:
            weekly.evaluate(s, at, rows)
            messages = s._all("messages")
            if confirm:
                m = messages[-1]
                m["channel_states"] = {"fake": {"state": "delivered", "receipt": "ok",
                                                "updated_at": at.isoformat()}}
                s._save("messages", m, "test")
            self.assertEqual(weekly.pacing_active(s, at, rows), active)
            return len(messages)

    def test_no_implicit_upgrade(self):
        self.install()
        self.check(90, False, confirm=True)
        self.install("--enable-pacing")
        self.assertEqual(self.check(90, False), 1)
        self.check(100, True, confirm=True)
        self.install()
        self.check(100, False)

    def test_reinstall_and_new_week(self):
        self.install("--enable-pacing")
        self.check(80, False, confirm=True)
        self.check(90, False)
        self.check(90, True, confirm=True)
        self.check(89, False)
        self.call("--clear-weekly")
        self.install("--enable-pacing")
        self.assertEqual(self.check(90, False), 2)
        self.check(100, True, confirm=True)
        later = NOW + timedelta(days=7)
        self.check(90, False, later)
        self.check(90, True, later, confirm=True)

    def test_owner_and_notices_required(self):
        flags = ("--install-weekly", self.file, "--enable-pacing")
        self.assertIn("owner-only", self.call(*flags, "--enable-notices", session=True, ok=False))
        self.assertIn("--enable-notices", self.call(*flags, ok=False))
        self.file.write_text(json.dumps(dict(fixtures.RULE, action="notify")))
        self.assertIn("trim_optional", self.call(*flags, "--enable-notices", ok=False))
