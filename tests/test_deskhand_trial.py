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
