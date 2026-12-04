"""Relay R5 (#194): doctor --relay-routes checks that each pair is carried by exactly one channel.

synthetics-relay P0 r3.1 §3 "Split with local Fieldpost": same-host pairs stay with Fieldpost, remote pairs go
to the `relay` channel record. Delivery state is kept per channel (`_chan_state(message, channel_id)`), so two
channel records that route one address can both claim and deliver the same message.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synthetics import doctor
from synthetics.store import Store
from tests.humans_fixture import write_host_humans

ROOT = Path(__file__).resolve().parents[1]
PEER = "employee-peer"      # same host: carried by Fieldpost
REMOTE = "employee-remote"  # other host: carried by the relay
NEW = (("route_double_carried", "error"), ("route_on_both_channels", "warning"),
       ("remote_route_is_local", "warning"))


def _codes(report, level=None):
    return {f["code"] for f in report["findings"] if level is None or f["level"] == level}


def _finding(report, code):
    found = [f for f in report["findings"] if f["code"] == code]
    return found[0] if len(found) == 1 else None


class RelaySplitDoctor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.routes = Path(self.tmp.name) / "routes.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _home(self, fieldpost, relay=None, relay_id="relay"):
        store = Store(self.home)
        self.me = store.initialize("Me", "tester")["id"]
        store.channel_register("fieldpost", Store.credential_hash("f" * 40), ["fieldpost"], "test",
                               routes=[self.me if r == "SELF" else r for r in fieldpost])
        if relay is not None:
            store.channel_register(relay_id, Store.credential_hash("r" * 40), ["relay:"], "test",
                                   routes=[self.me if r == "SELF" else r for r in relay])
        store.close()

    def _file(self, recipients):
        rows = [{"sender_id": self.me, "recipient_id": r} for r in recipients]
        rows.append({"sender_id": "employee-other", "recipient_id": REMOTE})  # other homes' routes are ignored
        self.routes.write_text(json.dumps({"aliases": {"peer": PEER, "remote": REMOTE}, "routes": rows}))

    def _diagnose(self, **kwargs):
        return doctor.diagnose(self.home, relay_routes=self.routes, launchd=lambda label: (False, None), **kwargs)

    def test_no_remote_channel_is_unchanged(self):
        self._home([PEER])
        self._file([PEER])
        report = self._diagnose()
        self.assertFalse(_codes(report) & {c for c, _ in NEW})
        self.assertIsNone(report["relay"]["remote_channel"])
        self.assertEqual(report["relay"]["route_without_relay"], [])

    def test_clean_split_has_no_finding(self):
        self._home([PEER], relay=[REMOTE])
        self._file([PEER])
        report = self._diagnose()
        self.assertFalse(_codes(report) & ({c for c, _ in NEW} | {"route_without_relay",
                                                                   "relay_without_channel_route"}), report)
        self.assertEqual(report["relay"]["remote_channel"], "relay")
        self.assertEqual(report["relay"]["remote_routes"], [REMOTE])
        self.assertTrue(report["ok"])

    def test_both_channels_and_fieldpost_route_is_an_error(self):
        # Both records route the same literal address: each channel claims the message (routed_by matches "to").
        self._home([PEER], relay=[PEER])
        self._file([PEER])
        report = self._diagnose()
        f = _finding(report, "route_double_carried")
        self.assertIsNotNone(f, report["findings"])
        self.assertEqual(f["level"], "error")
        self.assertIn(PEER, f["detail"])
        self.assertIn("relay", f["detail"])
        self.assertEqual(report["relay"]["double_carried"], [PEER])
        self.assertFalse(report["ok"])
        self.assertNotIn("route_on_both_channels", _codes(report))
        # One finding per pair: the local record routes it too, so it is not "remote only".
        self.assertNotIn("remote_route_is_local", _codes(report))
        self.assertEqual(report["relay"]["remote_route_is_local"], [])

    def test_literal_alias_on_both_is_an_error(self):
        self._home(["peer"], relay=["peer"])
        self._file([PEER])
        report = self._diagnose()
        self.assertEqual(report["relay"]["double_carried"], [PEER])
        self.assertIn("route_double_carried", _codes(report, "error"))

    def test_alias_only_overlap_on_a_carried_pair_is_a_warning(self):
        # Vesper l1 (PR #195): routes match the literal address, so a message to "peer" goes out on Fieldpost
        # and one to PEER on the relay; each once. A mis-split, not a double delivery.
        for local, remote in ((["peer"], [PEER]), ([PEER], ["peer"])):
            with self.subTest(local=local, remote=remote):
                self.tearDown(); self.setUp()
                self._home(local, relay=remote)
                self._file([PEER])
                report = self._diagnose()
                self.assertEqual(report["relay"]["double_carried"], [])
                self.assertNotIn("route_double_carried", _codes(report))
                f = _finding(report, "remote_route_is_local")
                self.assertIsNotNone(f, report["findings"])
                self.assertEqual(f["level"], "warning")
                self.assertEqual(report["relay"]["remote_route_is_local"], [PEER])
                self.assertNotIn("route_on_both_channels", _codes(report))
                self.assertTrue(report["ok"])

    def test_alias_only_overlap_on_a_remote_pair_is_on_both(self):
        self._home(["remote"], relay=[REMOTE])
        self._file([PEER])
        report = self._diagnose()
        self.assertEqual(report["relay"]["on_both_channels"], [REMOTE])
        self.assertNotIn("route_double_carried", _codes(report))
        self.assertTrue(report["ok"])

    def test_remote_channel_equal_to_local_is_not_a_second_record(self):
        # Vesper n1 (mutant m2): naming the Fieldpost record as the remote one must not flag every route.
        self._home([PEER, REMOTE])
        self._file([PEER])
        report = self._diagnose(remote_channel="fieldpost")
        self.assertFalse(_codes(report) & {c for c, _ in NEW}, report["findings"])
        self.assertIsNone(report["relay"]["remote_channel"])
        self.assertEqual(report["relay"]["double_carried"], [])

    def test_remote_route_is_local_without_a_local_record(self):
        # Vesper n2: no Fieldpost record at all still reports a relay route for a same-host pair.
        store = Store(self.home)
        self.me = store.initialize("Me", "tester")["id"]
        store.channel_register("relay", Store.credential_hash("r" * 40), ["relay:"], "test", routes=[PEER, REMOTE])
        store.close()
        self._file([PEER])
        report = self._diagnose()
        self.assertIn("relay_channel_unregistered", _codes(report, "info"))
        f = _finding(report, "remote_route_is_local")
        self.assertIsNotNone(f, report["findings"])
        self.assertIn(PEER, f["detail"])
        self.assertNotIn(REMOTE, f["detail"])
        self.assertEqual(report["relay"]["remote_route_is_local"], [PEER])

    def test_both_channels_without_fieldpost_route_is_a_warning(self):
        self._home([PEER, REMOTE], relay=[REMOTE])
        self._file([PEER])
        report = self._diagnose()
        f = _finding(report, "route_on_both_channels")
        self.assertIsNotNone(f, report["findings"])
        self.assertEqual(f["level"], "warning")
        self.assertIn(REMOTE, f["detail"])
        self.assertEqual(report["relay"]["on_both_channels"], [REMOTE])
        # The relay carries it, so "messages stay pending" would be wrong.
        self.assertNotIn("route_without_relay", _codes(report))
        self.assertEqual(report["relay"]["route_without_relay"], [])
        self.assertNotIn("route_double_carried", _codes(report))
        self.assertTrue(report["ok"])

    def test_remote_route_for_a_local_pair_is_a_warning(self):
        self._home([], relay=["peer"])
        self._file([PEER])
        report = self._diagnose()
        f = _finding(report, "remote_route_is_local")
        self.assertIsNotNone(f, report["findings"])
        self.assertEqual(f["level"], "warning")
        self.assertIn(PEER, f["detail"])
        self.assertEqual(report["relay"]["remote_route_is_local"], [PEER])
        self.assertNotIn("relay_without_channel_route", _codes(report))
        self.assertEqual(report["relay"]["relay_without_channel_route"], [])
        self.assertTrue(report["ok"])

    def test_neither_is_still_reported(self):
        # Fieldpost carries PEER but no channel routes it; the channel routes REMOTE but nothing carries it.
        self._home([REMOTE])
        self._file([PEER])
        codes = _codes(self._diagnose())
        self.assertIn("relay_without_channel_route", codes)
        self.assertIn("route_without_relay", codes)

    def test_named_remote_channel(self):
        self._home([PEER], relay=[PEER], relay_id="relay-b")
        self._file([PEER])
        self.assertNotIn("route_double_carried", _codes(self._diagnose()))  # default name "relay" is absent
        report = self._diagnose(remote_channel="relay-b")
        self.assertEqual(report["relay"]["remote_channel"], "relay-b")
        self.assertIn("route_double_carried", _codes(report, "error"))

    def test_own_identity_route_is_ignored(self):
        self._home([PEER, "SELF"], relay=[REMOTE, "SELF"])
        self._file([PEER, self.me])
        report = self._diagnose()
        self.assertFalse(_codes(report) & {c for c, _ in NEW}, report["findings"])

    def test_cli_passes_remote_channel(self):
        self._home([PEER], relay=[PEER], relay_id="relay-b")
        self._file([PEER])
        write_host_humans(self.home)
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        env.pop("SYNTHETICS_SESSION_RUN", None)
        run = subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.home), "doctor",
                              "--relay-routes", str(self.routes), "--remote-channel", "relay-b", "--json"],
                             capture_output=True, text=True, env=env, cwd=str(ROOT))
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("route_double_carried", {f["code"] for f in json.loads(run.stdout)["findings"]})


if __name__ == "__main__":
    unittest.main()
