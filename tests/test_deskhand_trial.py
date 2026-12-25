import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from synthetics import deskhand as d
from synthetics import deskhand_trial as t


class Trial(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.calls = []
        self.lock = Mock()
        self.idle = Mock(return_value=600)
        self.open = Mock()
        self.cfg = dict(helper="/fake", sha256="a"*64)
        self.pin = Mock(return_value=None)
        self.bad = None

    def launch(self, args):
        self.lock.close.assert_not_called()
        cmd = args[0]
        self.calls.append(cmd)
        if cmd == self.bad:
            return dict(exit=-1, reason="Cedar", pixels="raw screen")
        if cmd == "--capture-display":
            data = d.PNG + b"raw screen"
            Path(args[-1]).write_bytes(data)
            return dict(exit=0, path=args[-1], display="main", sha256=hashlib.sha256(data).hexdigest())
        return dict(exit=0, accessibility=True, screen_recording=True, post_event=True,
                    revealed=True, fields=[dict(read_back_ok=True)], ignored="Cedar")

    def trial(self, success=False):
        buf = io.StringIO()
        with patch.object(d, "_lock", return_value=self.lock), patch.object(d, "_idle", self.idle), \
                patch.object(d, "helper_check", self.pin), patch.object(d, "_launch", return_value=self.launch), \
                redirect_stdout(buf):
            self.assertEqual(t.run(self.cfg, self.root, "private-url", self.open), success)
        self.lock.close.assert_called_once()
        for secret in ("Cedar", "private-url", "raw screen"):
            self.assertNotIn(secret, buf.getvalue())
        return [json.loads(line) for line in buf.getvalue().splitlines()]

    def test_steps(self):
        rows = self.trial(True)
        self.assertEqual([r["action"] for r in rows], ["preflight", "open", "click", "fill", "capture"])
        self.assertTrue(all(set(r) == {"action", "target", "result", "ms", "capture_path"} for r in rows))
        self.assertTrue(Path(rows[-1]["capture_path"]).is_file())
        self.assertEqual(self.calls, ["--preflight", "--fixture-click", "--fixture-fill", "--capture-display"])

    def test_posted_keys(self):
        elapsed = 0

        def wait(seconds):
            nonlocal elapsed
            self.assertEqual(self.calls[-1], "--fixture-fill")
            self.lock.close.assert_not_called()
            elapsed += seconds
        self.idle.side_effect = [600]*7 + [0] + [10*i for i in range(1, 61)] + [600, 600]
        with patch.object(t.time, "sleep", wait):
            rows = self.trial(True)
        self.assertEqual(elapsed, 600)
        self.assertEqual(rows[-1]["action"], "capture")
        self.assertEqual(self.calls.count("--fixture-fill"), 1)

    def test_input_while_waiting(self):
        self.idle.side_effect = [600]*7 + [0, 10, 1]
        with patch.object(t.time, "sleep") as sleep:
            row = self.trial()[-1]
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(row.get("reason"), "idle_after")
        self.assertEqual(self.calls[-1], "--fixture-fill")

    def test_fill_refused(self):
        self.bad = "--fixture-fill"
        with patch.object(t.time, "sleep") as sleep:
            row = self.trial()[-1]
        sleep.assert_not_called()
        self.assertEqual(row.get("reason"), "perform")
        self.assertEqual(row.get("exception"), "ValueError")

    def test_stop_stages(self):
        for reason in ("helper_check", "idle_before", "perform", "idle_after"):
            with self.subTest(reason=reason):
                self.lock.reset_mock()
                self.pin.return_value = "Cedar" if reason == "helper_check" else None
                self.idle.side_effect = [599] if reason == "idle_before" else [600, 599] if reason == "idle_after" else None
                self.open.side_effect = RuntimeError("private-url") if reason == "perform" else None
                row = self.trial()[-1]
                self.assertEqual(row.get("reason"), reason)
                self.assertEqual(row.get("exception"), "RuntimeError" if reason == "perform" else None)

    def test_idle(self):
        for value in (599, None, float("nan")):
            self.lock.reset_mock()
            self.idle.return_value = value
            self.trial()
        self.assertFalse(self.calls)
        self.open.assert_not_called()

    def test_activity(self):
        self.open.side_effect = lambda url: setattr(self.idle, "return_value", 1)
        self.trial()
        self.assertEqual(self.calls, ["--preflight"])

    def test_pin(self):
        self.open.side_effect = lambda url: setattr(self.pin, "return_value", "changed")
        self.trial()
        self.assertEqual(self.calls, ["--preflight"])

    def test_uncertain(self):
        self.bad = "--fixture-click"
        self.assertEqual(self.trial()[-1]["result"], "stopped")
        self.assertEqual(self.calls, ["--preflight", "--fixture-click"])

    def test_build_identity(self):
        import plistlib
        src = Path(t.__file__).resolve().parents[1] / "helpers" / "deskhand"
        info = plistlib.loads((src / "Info.plist").read_bytes())
        for key, expected in (("CFBundleIdentifier", "local.synthetics.deskhand4"),
                              ("CFBundleDisplayName", "Deskhand 4"), ("CFBundleName", "Deskhand 4")):
            with self.subTest(key=key):
                self.assertEqual(info.get(key), expected)

    @unittest.skipUnless(hasattr(t.fcntl, "F_GETPATH"), "Darwin job log")
    def test_trial_placement(self):
        job = self.root / "jobs" / "job-test"
        job.mkdir(mode=0o700, parents=True)
        log = job / "log.txt"
        log.touch()
        with patch.object(t.fcntl, "fcntl", return_value=bytes(log)), \
                patch.object(t.os, "fstat", return_value=log.stat()), \
                patch.object(t, "ThreadingHTTPServer", side_effect=RuntimeError) as server:
            for folder in ("deskhand-v4", "deskhand-v4b"):
                with self.subTest(folder=folder):
                    app = str(self.root / folder / "Deskhand.app")
                    if folder == "deskhand-v4":
                        self.assertFalse(t.main(app, "a"*64))
                        server.assert_not_called()
                    else:
                        with self.assertRaises(RuntimeError):
                            t.main(app, "a"*64)
