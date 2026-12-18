"""One pinned file, different generations. No worker or LaunchAgent."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from synthetics import authority, doctor
from synthetics.configuredbrain import ConfiguredBrain
from synthetics.store import Store
from tests import test_hire


class NewBox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "employee"
        self.cfg = self.root / "brain.json"
        self.config()

    def config(self, adapter="claude-cli", **extra):
        protocol = "claude-login" if adapter == "claude-cli" else "chatgpt-login"
        self.cfg.write_text(json.dumps(dict(version=1, executor=dict(adapter=adapter, executable=sys.executable,
                                                                     **extra), connection=dict(protocol=protocol))))

    def init(self, *args):
        env = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        done = subprocess.run([sys.executable, "-B", "-m", "synthetics", "--home", str(self.home), "init",
                               "--name", "Taylor", "--role", "Analyst", "--human", "owner", *args],
                              capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def brain(self):
        return ConfiguredBrain(self.home, self.cfg)

    def test_default_only_on_fresh_init(self):
        pin = self.cfg.read_bytes()
        with Store(self.home) as old:
            identity = old.initialize("Legacy", "Analyst")
        before = self.brain()
        self.assertIsNone(before.delegate.sandbox)
        with Store(self.home) as old:
            self.assertEqual(old.identity(), identity)
        self.home = self.root / "fresh"
        shown = self.init()
        self.assertIn("boxed-shell", shown["configured_claude"])
        fresh = self.brain()
        self.assertEqual(before.configuration.fingerprint, fresh.configuration.fingerprint)
        self.assertEqual(self.cfg.read_bytes(), pin)
        self.assertEqual(fresh.delegate.sandbox, "boxed-shell")
        self.assertTrue(fresh.capabilities["shell_default"])
        report = doctor.diagnose(self.home, brain_config=self.cfg)
        self.assertTrue(report["executor"]["shell_default"])
        self.assertIn("default", report["access"]["mode"])
        self.assertIn("Boxed", doctor.render(report))
        self.config(sandbox="full")
        self.assertIsNone(self.brain().delegate.sandbox)
        self.assertFalse(self.brain().capabilities["shell_default"])
        self.assertIn("Full access", doctor.diagnose(self.home, brain_config=self.cfg)["access"]["mode"])
        self.config("codex-cli")
        self.assertEqual(self.brain().capabilities["shell_sandbox"], "workspace-write")

    def test_needs(self):
        for need in ("screen", "app", "meeting", "developer"):
            with self.subTest(need=need):
                self.home = self.root / need
                self.config()
                shown = self.init("--profile" if need == "developer" else "--needs", need)
                self.assertIn(need, shown["configured_claude"])
                self.assertIn("full", shown["configured_claude"])
                with self.assertRaisesRegex(ValueError, "full"):
                    self.brain()
                self.config(sandbox="full")
                self.assertIsNone(self.brain().delegate.sandbox)

    def test_incompatible_grant(self):
        self.init()
        with Store(self.home) as s:
            path = self.root / "Library" / "fixture"
            path.mkdir(parents=True)
            s.access_grant(path, "read", "fixture", "owner")
        with patch.object(Path, "home", return_value=self.root):
            report = doctor.diagnose(self.home, brain_config=self.cfg)
            self.assertIn("~/Library", report["access"]["box_refusal"])
            self.assertIn("full", report["access"]["box_refusal"])
            self.assertEqual(self.brain().delegate.sandbox, "boxed-shell")


class HireBox(test_hire.HireCase):
    def test_hire_declares_needs_without_granting_full(self):
        self.grant()
        out = self.hire({"needs": ["app"]})
        self.assertIn("app", out["configured_claude"])
        self.assertIn("full", out["configured_claude"])
        self.assertNotIn("--full", out["owner_command"])
