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
            return getattr(self, "failure", dict(exit=-1, reason="Cedar", pixels="raw screen"))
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

    def test_fixture_refusal_site(self):
        for action in ("click", "fill"):
            self.bad = "--fixture-" + action
            points = ("initial", "before_press", "after_press") if action == "click" else (
                "initial", "before_focus", "after_focus", "after_cmd_a", "before_key", "readback")
            for point in points:
                for cause in ("url", "window", "web_area", "prior_target", "hardware_idle", "missing_web_area"):
                    with self.subTest(action=action, point=point, cause=cause):
                        self.failure = dict(exit=5, reason="fixture_changed", fixture_input=cause,
                                            fixture_point=point, key_index=2 if point == "before_key" else 0)
                        self.lock.reset_mock()
                        row = self.trial()[-1]
                        self.assertEqual(row.get("fixture_input"), cause)
                        self.assertEqual(row.get("fixture_point"), point)
                        self.assertEqual(row.get("key_index"), 2 if point == "before_key" else None)
                        self.assertEqual(self.calls[-1], self.bad)

    def test_fixture_site_closed(self):
        self.bad = "--fixture-fill"
        for reason, cause, point, index in (
            ("fixture_changed", ["Cedar"], "before_key", 2),
            ("fixture_changed", "window", "private-url", 2),
            ("fixture_changed", "url", "before_press", 2),
            ("focus_moved", "url", "before_key", 2),
            ("fixture_changed", "url", "before_key", True),
            ("fixture_changed", "url", "before_key", 5),
        ):
            self.failure = dict(exit=5, reason=reason, fixture_input=cause,
                                fixture_point=point, key_index=index)
            self.lock.reset_mock()
            row = self.trial()[-1]
            self.assertNotIn("key_index", row)
            if type(index) is int and index == 2:
                self.assertNotIn("fixture_input", row)
                self.assertNotIn("fixture_point", row)

    def test_steps(self):
        rows = self.trial(True)
        self.assertEqual([r["action"] for r in rows], ["preflight", "open", "click", "fill", "capture"])
        self.assertTrue(all(set(r) == {"action", "target", "result", "ms", "capture_path"} for r in rows))
        self.assertTrue(Path(rows[-1]["capture_path"]).is_file())
        self.assertEqual(self.calls, ["--preflight", "--fixture-click", "--fixture-fill", "--capture-display"])

    def test_post_fill_stop(self):
        self.idle.side_effect = [600]*7 + [0]
        with patch.object(t.time, "sleep") as sleep:
            row = self.trial()[-1]
        sleep.assert_not_called()
        self.assertEqual(self.calls, ["--preflight", "--fixture-click", "--fixture-fill"])
        self.assertEqual(row.get("stage"), "idle_after")
        self.assertEqual(row.get("exit"), 0)

    def test_helper_stop(self):
        for code, reason in ((5, "fixture_changed"), (6, "value_mismatch"), (-1, "timeout"),
                             (5, "private"), (5, ["Cedar"])):
            with self.subTest(reason=reason):
                self.lock.reset_mock()
                self.bad = "--fixture-fill"
                self.failure = dict(exit=code, reason=reason, fields=["Cedar"], url="private-url")
                row = self.trial()[-1]
                self.assertEqual(row.get("stage"), "perform")
                self.assertEqual(row.get("exit"), code)
                self.assertEqual(row.get("reason"), reason if reason in ("fixture_changed", "value_mismatch", "timeout") else None)
                self.assertEqual(self.calls[-1], self.bad)

    def test_fixture_stop_observations(self):
        self.bad = "--fixture-fill"
        for sample, state, timing, expected in (
            (0.2, "below", dict(sleep_ms=171, typing_ms=7, extra="Cedar"), {"sleep_ms": 171, "typing_ms": 7}),
            (600, "ready", dict(sleep_ms=0, typing_ms=0), {"sleep_ms": 0, "typing_ms": 0}),
            (None, "unknown", dict(sleep_ms=True, typing_ms="Cedar"), {}),
            (RuntimeError("Cedar"), "unknown", ["Cedar"], {}),
        ):
            with self.subTest(state=state):
                self.lock.reset_mock()
                self.calls.clear()
                self.idle.side_effect = [600]*7 + [sample]
                self.failure = dict(exit=5, reason="fixture_changed", timing=timing)
                row = self.trial()[-1]
                self.assertEqual(row.get("idle_on_stop"), state)
                self.assertEqual({k: row[k] for k in ("sleep_ms", "typing_ms") if k in row}, expected)
                self.assertEqual(row.get("reason"), "fixture_changed")
                self.assertEqual(self.calls, ["--preflight", "--fixture-click", "--fixture-fill"])

    def test_stop_stages(self):
        for reason in ("helper_check", "idle_before", "perform", "idle_after"):
            with self.subTest(reason=reason):
                self.lock.reset_mock()
                self.pin.return_value = "Cedar" if reason == "helper_check" else None
                self.idle.side_effect = [599] if reason == "idle_before" else [600, 599] if reason == "idle_after" else None
                self.open.side_effect = RuntimeError("private-url") if reason == "perform" else None
                row = self.trial()[-1]
                self.assertEqual(row.get("stage"), reason)
                self.assertEqual(row.get("exit"), 0 if reason == "idle_after" else None)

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
