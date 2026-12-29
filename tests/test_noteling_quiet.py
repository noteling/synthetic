"""Exercise real plist, argv, lock and JSON parsing without invoking open."""
from datetime import timedelta
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import click, deskhand, glance
from tests.test_click import ClickBase, FIRED


class Launch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = Path(tmp.name)
        (self.app / "Contents").mkdir()
        self.launch = click.LaunchReader(app=str(self.app), processes=lambda: [],
                                         lock=str(self.app / "lock"))
        self.calls = []
        self.report = '{"exit":10,"reason":"user_active","pressed":false}'
        fake = patch.object(glance.subprocess, "run", self.open_app)
        fake.start()
        self.addCleanup(fake.stop)

    def open_app(self, cmd, **kwargs):
        self.calls.append(cmd[cmd.index("--args") + 1:])
        Path(cmd[cmd.index("-o") + 1]).write_text(self.report)

    def version(self, version):
        (self.app / "Contents/Info.plist").write_bytes(
            plistlib.dumps({"CFBundleShortVersionString": version}))

    def test_no_legacy_launch(self):
        for version in ("0.10.37", "0.10.6", "invalid"):
            self.version(version)
            for mode in ("--prepare", "--fire"):
                with self.subTest(version=version, mode=mode):
                    with self.assertRaises(glance.GlanceError) as error:
                        self.launch(["--click", "Next", mode, "--json"])
                    self.assertEqual(error.exception.reason, "noteling_too_old")
        self.assertEqual(self.calls, [])

    def test_release_boundary_fire_only(self):
        for version, extra in [("0.10.38", ["--quiet-for", "0.125"]),
                               ("0.11.0", ["--quiet-for", "0.125"])]:
            with self.subTest(version=version), patch.object(deskhand, "MIN_IDLE", .125):
                self.version(version)
                prepare = ["--click", "Next", "--prepare", "--json"]
                fire = ["--click", "Next", "--fire", "--json"]
                self.launch(prepare)
                self.assertEqual(self.launch(fire), dict(exit=10, reason="user_active", pressed=False))
                self.assertEqual(self.calls[-2:], [prepare, fire + extra])
                self.assertNotIn("--quiet-for", fire)

    def test_invalid_threshold_never_launches(self):
        self.version("0.10.38")
        for bad in (-1, float("nan"), float("inf"), True, "1", None):
            with self.subTest(bad=bad), patch.object(deskhand, "MIN_IDLE", bad):
                with self.assertRaises(glance.GlanceError):
                    self.launch(["--fire"])
        self.assertEqual(self.calls, [])



ACTIVE = dict(exit=10, ok=False, reason="user_active", pressed=False)
BEHIND = dict(exit=9, ok=False, reason="not_front", host="shop.example")


class Yield(ClickBase):
    def test_same_request_same_deadline_fresh_idle(self):
        (self.home / "act-policy.json").unlink()
        req = self.ask()["request"]
        aid = self.record(req)["approval_id"]
        before = self.store._get("approvals", aid)
        self.fake.fire = ACTIVE
        with patch.object(click, "idle", side_effect=[120, 0, 120]):
            got = self.fire(req)
            self.assertEqual((got["state"], got["reason"]), ("asked", "user_active"))
            after = self.store._get("approvals", aid)
            after.pop("updated_at")
            before.pop("updated_at")
            self.assertEqual(before, after)
            self.fake.fire = FIRED
            self.assertEqual(self.fire(req)["reason"], "not_idle")
            self.assertEqual(len(self.fake.fires()), 1)
            self.assertEqual(self.fire(req)["state"], "done")
            self.assertEqual(self.fire(req)["reason"], "already_used")
        self.assertEqual(len(self.fake.fires()), 2)
        self.assertEqual(*self.fake.fires())

    def test_answer_expires_even_after_yield(self):
        ask = self.ask()
        self.answer(ask["question_id"])
        self.fake.fire = ACTIVE
        self.assertEqual(self.fire(ask["request"])["reason"], "user_active")
        with patch.object(click, "_now", return_value=click._now() + timedelta(minutes=11)):
            self.assertEqual(self.fire(ask["request"])["state"], "expired")
        self.assertEqual(len(self.fake.fires()), 1)

    def test_input_after_spend_is_distinct_and_terminal(self):
        ask = self.ask()
        self.answer(ask["question_id"])
        self.fake.fire = dict(ACTIVE, exit=6, reason="user_active_after_spend")
        got = self.fire(ask["request"])
        self.assertEqual((got["state"], got["reason"], got["pressed"]),
                         ("failed", "user_active_after_spend", False))
        self.assertEqual(self.fire(ask["request"])["reason"], "already_used")

    def test_only_explicit_unspent_is_retryable(self):
        for change in (dict(exit=7), dict(exit=10.0), dict(reason="other"), dict(pressed=0),
                       dict(pressed=True), dict(pressed=None), dict(ok=True), dict(changed=True)):
            with self.subTest(change=change):
                ask = self.ask()
                self.answer(ask["question_id"])
                self.fake.fire = dict(ACTIVE, **change)
                self.fire(ask["request"])
                self.assertEqual(self.fire(ask["request"])["reason"], "already_used")

    def test_browser_not_in_front_keeps_the_request(self):
        # As Noteling prints it: --fire stops before the token is spent, and leaves "pressed" out.
        ask = self.ask()
        self.answer(ask["question_id"])
        before = self.store._get("approvals", self.record(ask["request"])["approval_id"])
        self.fake.fire = BEHIND
        got = self.fire(ask["request"])
        self.assertEqual((got["state"], got["reason"], got["pressed"]), ("asked", "browser_behind", False))
        self.assertIn("same request", got["explanation"])
        after = self.store._get("approvals", before["id"])
        self.assertEqual(dict(before, updated_at=0), dict(after, updated_at=0))
        self.fake.fire = FIRED
        self.assertEqual(self.fire(ask["request"])["state"], "done")
        self.assertEqual(self.fire(ask["request"])["reason"], "already_used")
        self.assertEqual(len(self.fake.fires()), 2)

    def test_browser_not_in_front_until_the_deadline(self):
        ask = self.ask()
        self.answer(ask["question_id"])
        self.fake.fire = BEHIND
        self.assertEqual(self.fire(ask["request"])["reason"], "browser_behind")
        with patch.object(click, "_now", return_value=click._now() + timedelta(minutes=11)):
            self.assertEqual(self.fire(ask["request"])["state"], "expired")
        self.assertEqual(len(self.fake.fires()), 1)

    def test_only_a_clear_not_front_is_retryable(self):
        for change in (dict(exit=6), dict(exit=9.0), dict(reason="other"), dict(reason=None), dict(pressed=0),
                       dict(pressed=True), dict(ok=True), dict(ok=None), dict(changed=True), dict(changed=False),
                       dict(error="x")):
            with self.subTest(change=change):
                ask = self.ask()
                self.answer(ask["question_id"])
                self.fake.fire = dict(BEHIND, **change)
                self.fire(ask["request"])
                self.assertEqual(self.fire(ask["request"])["reason"], "already_used")

    def test_route_visible_without_private_arguments(self):
        ask = self.ask()
        self.answer(ask["question_id"])
        fired = self.fire(ask["request"])
        for receipt in (ask, fired, click.recent(self.store)[0]):
            self.assertEqual(receipt["backend"], "noteling")
            self.assertEqual(receipt["route"], "browser_control")
            for key in ("token", "hit_token", "page_token", "why"):
                self.assertNotIn(key, receipt)
        self.assertEqual(self.record(ask["request"])["backend"], "noteling")

    def test_contradictory_success_never_claims_press(self):
        for change in (dict(ok=False), dict(ok=None), dict(error="unexpected"),
                       dict(reason="user_active"), dict(exit=False)):
            with self.subTest(change=change):
                ask = self.ask()
                self.answer(ask["question_id"])
                self.fake.fire = dict(FIRED, **change)
                result = self.fire(ask["request"])
                self.assertEqual(result["state"], "unknown")
                self.assertIsNone(result["pressed"])
                self.assertEqual(self.fire(ask["request"])["reason"], "already_used")
