"""Owner worker switch: disposable home, real Store, fake launchd even on old code."""
import argparse
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import install, service
from synthetics.store import Store


class FakeLaunchd:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "employee"
        with Store(self.home) as store:
            store.initialize("A", "test")
        parser = argparse.ArgumentParser()
        install.add_commands(parser.add_subparsers(dest="command"))
        self.args = parser.parse_args(["worker", "install", "--claude", sys.executable,
                                       "--launch-agents-dir", str(self.home / "agents"), "--runtime-config"])
        self.calls = []
        self.state = "absent"
        for mock in (patch.object(subprocess, "run", self.print_job),
                     patch.object(service, "_launchctl", self.control),
                     patch.object(install, "target_controller", return_value="current")):
            mock.start()
            self.addCleanup(mock.stop)
        self.path = Path(self.apply()["plist"])
        self.calls.clear()
        self.old = self.path.read_bytes()
        self.args.timeout = 1800.0

    def print_job(self, args, **kwargs):
        self.assertEqual(args[:2], ["/bin/launchctl", "print"])
        rc = {"absent": 113, "error": 1}.get(self.state, 0)
        output = "state = " + self.state
        if self.state == "running":
            output += "\npid = %s" % os.getpid()
        return subprocess.CompletedProcess(args, rc, output, "")

    def control(self, args):
        self.calls.append(args[0])
        if args[0] == "bootout":
            self.assertTrue(self.held())
            self.state = "absent"
        elif args[0] == "bootstrap":
            if "bootout" in self.calls:
                self.assertTrue(self.held())
            self.state = "running"
        else:
            self.fail(args)

    def held(self):
        with Store(self.home) as store:
            return store.worker_hold()

    def apply(self):
        return install.handle(self.args, self.home)


class OwnerReload(FakeLaunchd, unittest.TestCase):
    def check_reload(self):
        self.assertTrue(self.apply()["service"]["reloaded"])
        self.assertEqual(self.calls, ["bootout", "bootstrap"])
        self.assertIsNone(self.held())
        self.assertIn("1800.0", plistlib.loads(self.path.read_bytes())["ProgramArguments"])

    def test_running(self):
        self.check_reload()

    def test_stopped(self):
        self.state = "not running"
        self.check_reload()

    def test_missing(self):
        self.path.unlink()
        self.check_reload()

    def test_unchanged(self):
        self.args.timeout = 600.0
        self.assertTrue(self.apply()["service"]["already_loaded"])
        self.assertEqual(self.calls, [])

    def test_staged_then_apply(self):
        self.args.no_start = True
        self.assertEqual(self.apply()["status"], "staged, old definition still loaded")
        self.assertNotEqual(self.path.read_bytes(), self.old)
        self.assertEqual(self.calls, [])
        self.args.no_start = False
        self.check_reload()

    def refused(self):
        with self.assertRaisesRegex(RuntimeError, "idle.*rerun"):
            self.apply()
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assertFalse(self.calls)
        self.assertIsNone(self.held())

    def test_busy(self):
        with Store(self.home) as store:
            store.run_begin()
        self.refused()

    def test_unknown(self):
        self.state = "error"
        self.refused()

    def test_unverified(self):
        install.target_controller.return_value = "old_controller"
        self.refused()

    def test_failure_releases_and_retry_reloads(self):
        with patch.object(service, "stop_launch_agent", side_effect=RuntimeError("failed")):
            with self.assertRaisesRegex(RuntimeError, "failed"):
                self.apply()
        self.assertIsNone(self.held())
        self.check_reload()

    def test_pid_disappears_before_write(self):
        with patch.object(install, "_owner_job", side_effect=[("running", 23), ("stopped", None)]):
            self.refused()

    def test_hold_lost_before_bootout(self):
        with patch.object(Store, "worker_hold", side_effect=[{"token": "other"}]):
            with self.assertRaisesRegex(RuntimeError, "idle.*rerun"):
                self.apply()
        self.assertFalse(self.calls)
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assertIsNone(self.held())

    def test_controller_changed_after_write(self):
        install.target_controller.side_effect = ["current", "unknown"]
        with self.assertRaisesRegex(RuntimeError, "idle.*rerun"):
            self.apply()
        self.assertFalse(self.calls)
        self.assertIsNone(self.held())

    def test_environment_change(self):
        self.args.timeout = 600.0
        with patch.object(install, "service_environment", return_value={"PATH": "/bin"}):
            self.assertTrue(self.apply()["service"]["reloaded"])
        self.assertEqual(self.calls, ["bootout", "bootstrap"])

    def test_cannot_confirm_unload(self):
        with patch.object(install, "wait_unloaded", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "unload"):
                self.apply()
        self.assertEqual(self.calls, ["bootout"])
        self.assertIsNone(self.held())
