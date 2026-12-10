"""Claim C2 follow-up (Codex, event-718f63ed): doctor hints when a home has the relay client's channel but no
claims coordinator, because cross-host follow-ups to a shared human request are then not de-duplicated."""
import tempfile
import unittest
from pathlib import Path

from synthetics import doctor, requestclaims
from synthetics.store import Store

COORD = "employee-" + "c" * 32


def _codes(report, level=None):
    return {f["code"] for f in report["findings"] if level is None or f["level"] == level}


class DoctorClaimsViaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        store = Store(self.home)
        store.initialize("Test", "tester")
        store.close()

    def tearDown(self):
        self.tmp.cleanup()

    def _diagnose(self):
        return doctor.diagnose(self.home, launchd=lambda label: (False, None))

    def _register(self, name):
        store = Store(self.home)
        store.channel_register(name, "0" * 64, [name + ":"], "operator", routes=["codex-manager"])
        store.close()

    def test_relay_channel_without_claims_via_hints(self):
        self._register("relay")
        report = self._diagnose()
        self.assertIn("claims_via_unset", _codes(report, "info"), report["findings"])
        detail = next(f["detail"] for f in report["findings"] if f["code"] == "claims_via_unset")
        self.assertIn("aren't de-duplicated", detail)
        self.assertTrue(report["ok"], report["findings"])  # a hint, never a failure

    def test_claims_via_set_no_hint(self):
        self._register("relay")
        store = Store(self.home)
        requestclaims.set_via(store, COORD)
        store.close()
        report = self._diagnose()
        self.assertNotIn("claims_via_unset", _codes(report))
        self.assertEqual(report["relay_claims_via"], COORD)

    def test_no_relay_channel_no_hint(self):
        self._register("fieldpost")
        self.assertNotIn("claims_via_unset", _codes(self._diagnose()))
        self.tearDown(); self.setUp()
        self.assertNotIn("claims_via_unset", _codes(self._diagnose()))  # no channels at all

    def test_other_remote_channel_name(self):
        self._register("relay-b")
        report = doctor.diagnose(self.home, launchd=lambda label: (False, None), remote_channel="relay-b")
        self.assertIn("claims_via_unset", _codes(report, "info"))


if __name__ == "__main__":
    unittest.main()
