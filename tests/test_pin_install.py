"""Owner switch with existing runtime settings. Never contact launchd."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import brainconfig, runtime, service
from tests.test_owner_reload import FakeLaunchd


class PinInstall(FakeLaunchd, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.config = self.home / "brain.json"
        self.config.write_text(json.dumps(dict(version=1, executor=dict(adapter="codex-cli",
                                    executable=sys.executable), connection=dict(protocol="chatgpt-login"))))
        self.args.claude = None
        self.args.brain_config = str(self.config)
        self.current = self.home / runtime.CONFIG_FILE
        self.good = self.home / runtime.LAST_GOOD_FILE
        self.saved = dict(claude=sys.executable, model="claude-opus-5-5", budget=42, retry=20,
                          timeout=333, poll=4, daily_limit=0, limit_allow=[], limit_notify="manager",
                          context_budget={"mode": "enforce"})
        for path in (self.current, self.good):
            runtime.write_atomic(path, self.saved, request_id="prior")
        self.original = self.current.read_bytes()

    def read(self, path):
        value = json.loads(path.read_text())
        runtime.validate(value)
        self.assertEqual(value["budget"], 42)
        self.assertEqual(value["context_budget"], {"mode": "enforce"})
        self.assertNotIn("request_id", value)
        return value

    def test_switch_and_rollback(self):
        result = self.apply()
        backup = Path(result["runtime_backup"])
        self.assertEqual(backup.parent, self.home)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
        for path in (self.current, self.good):
            prior = backup / path.name
            self.assertEqual(prior.read_bytes(), self.original)
            self.assertEqual(prior.stat().st_mode & 0o777, 0o600)
            value = self.read(path)
            self.assertEqual(value["brain"], "configured")
            self.assertEqual(value["claude"], "")
        self.args.brain_config = None
        self.args.claude = sys.executable
        self.assertNotEqual(self.apply()["runtime_backup"], str(backup))
        for path in (self.current, self.good):
            value = self.read(path)
            self.assertNotIn("brain_config", value)
            self.assertEqual(value["claude"], sys.executable)

    def test_hash_only_forces_reload(self):
        self.apply()
        self.calls.clear()
        value = json.loads(self.config.read_text())
        value["connection"]["model"] = "gpt-5"
        self.config.write_text(json.dumps(value))
        self.apply()
        self.assertEqual(self.calls, ["bootout", "bootstrap"])
        self.assertEqual(self.read(self.current)["brain_config_sha256"], brainconfig.load(self.config).fingerprint)

    def test_mixed_and_matching(self):
        self.apply()
        self.current.write_bytes(self.current.read_bytes() + b" ")
        before = self.current.read_bytes()
        self.good.write_bytes(self.original)
        self.assertIn("runtime_backup", self.apply())
        self.assertEqual(self.current.read_bytes(), before)
        self.assertEqual(self.read(self.good)["brain"], "configured")
        self.assertNotIn("runtime_backup", self.apply())

    def test_missing_pair_is_left_for_first_start(self):
        self.current.unlink()
        self.good.unlink()
        self.assertNotIn("runtime_backup", self.apply())
        self.assertFalse(self.current.exists())

    def test_loaded_stage_refused(self):
        self.args.no_start = True
        with self.assertRaisesRegex(RuntimeError, "no-start"):
            self.apply()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.path.read_bytes(), self.old)

    def test_offline_stage(self):
        self.args.no_start = True
        self.state = "absent"
        self.good.unlink()
        self.assertIn("runtime_backup", self.apply())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.read(self.good)["brain"], "configured")

    def test_invalid_baseline(self):
        self.args.limit_notify = "invalid id"
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.calls, [])

    def test_bad_saved_setting(self):
        self.good.write_text(json.dumps(dict(self.saved, budget=-2)))
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.calls, [])

    def test_write_failure(self):
        real = runtime.write_atomic

        def write(path, *args, **kwargs):
            self.assertEqual(self.state, "absent")
            self.assertTrue(self.held())
            if path == self.good:
                raise OSError("disk")
            return real(path, *args, **kwargs)
        with patch.object(runtime, "write_atomic", write), self.assertRaisesRegex(RuntimeError, "restored"):
            self.apply()
        self.assertEqual(self.calls, ["bootout"])
        self.assertEqual(self.current.read_bytes(), self.original)
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assertIsNone(self.held())

    def test_uncertain_bootstrap(self):
        with patch.object(service, "bootstrap_launch_agent", side_effect=OSError("lost")), \
                self.assertRaisesRegex(RuntimeError, "runtime-backup-"):
            self.apply()
        self.assertEqual(self.read(self.current)["brain"], "configured")
        self.assertNotEqual(self.path.read_bytes(), self.old)
        self.assertIsNone(self.held())

    def test_unconfirmed_unload(self):
        with patch("synthetics.install.wait_unloaded", return_value=False), \
                self.assertRaisesRegex(RuntimeError, "old files retained"):
            self.apply()
        self.assertEqual(self.calls, ["bootout"])
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assertEqual(self.current.read_bytes(), self.original)

    def test_bad_symlink(self):
        self.good.unlink()
        self.good.symlink_to(self.current)
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.calls, [])

    def test_busy(self):
        with patch("synthetics.store.Store.worker_hold_acquire", return_value=None), \
                self.assertRaisesRegex(RuntimeError, "busy"):
            self.apply()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.current.read_bytes(), self.original)

    def test_plist_failure_restores_pair(self):
        self.good.unlink()
        with patch.object(service, "write_prepared_agent", side_effect=OSError("disk")), \
                self.assertRaisesRegex(RuntimeError, "restored"):
            self.apply()
        self.assertEqual(self.current.read_bytes(), self.original)
        self.assertFalse(self.good.exists())
        self.assertEqual(self.path.read_bytes(), self.old)

    def test_backup_unavailable(self):
        with patch("tempfile.mkdtemp", side_effect=OSError("disk")), \
                self.assertRaisesRegex(RuntimeError, "unloaded.*unchanged"):
            self.apply()
        self.assertEqual(self.calls, ["bootout"])
        self.assertEqual(self.current.read_bytes(), self.original)
        self.assertIsNone(self.held())

    def test_lost_hold_after_bootout(self):
        def stop(label):
            self.state = "absent"
            from synthetics.store import Store
            with Store(self.home) as store:
                store.worker_hold_release(self.held()["token"])
        with patch.object(service, "stop_launch_agent", stop), \
                self.assertRaisesRegex(RuntimeError, "hold"):
            self.apply()
        self.assertEqual(self.current.read_bytes(), self.original)

    def test_concurrent_change_after_bootout(self):
        def stop(label):
            self.state = "absent"
            self.good.write_bytes(self.original + b" ")
        with patch.object(service, "stop_launch_agent", stop), \
                self.assertRaisesRegex(RuntimeError, "changed"):
            self.apply()
        self.assertEqual(self.good.read_bytes(), self.original + b" ")
        self.assertEqual(self.current.read_bytes(), self.original)

    def test_stale_plan_before_unload(self):
        from synthetics.store import Store
        acquire = Store.worker_hold_acquire

        def change(store, *args):
            hold = acquire(store, *args)
            self.good.write_bytes(self.original + b" ")
            return hold

        with patch.object(Store, "worker_hold_acquire", change), self.assertRaisesRegex(RuntimeError, "changed"):
            self.apply()
        self.assertEqual(self.calls, [])
