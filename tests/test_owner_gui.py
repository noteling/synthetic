"""No actual LaunchServices calls, including on regression."""
import contextlib
import io
import json
import os
import subprocess
import unittest
from unittest.mock import patch

from synthetics import cli


class OwnerGui(unittest.TestCase):
    def setUp(self):
        self.fixture = {"SYNTHETICS_HOME": "/fixture/manager", "SYNTHETICS_SESSION_RUN": "run-test",
                        "SYNTHETICS_FUTURE": "marker", "HOME": "/fixture/home", "PATH": "/fixture/bin",
                        "DYLD_INSERT_LIBRARIES": "fixture", "TOKEN": "private"}
        for p in (patch.dict(os.environ, self.fixture, clear=True),
                  patch("sys.platform", "darwin"), patch("subprocess.run")):
            self.run = p.start()
            self.addCleanup(p.stop)
        self.run.return_value.returncode = 0

    def invoke(self, *extra):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return cli.main(["open-chatgpt", *extra])

    def test_only_clean_child(self):
        self.assertEqual(self.invoke(), 0)
        self.run.assert_called_once()
        args, kw = self.run.call_args
        self.assertEqual(args, (["/usr/bin/open", "-a", "/Applications/ChatGPT.app"],))
        self.assertEqual(kw["env"], {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"})
        self.assertEqual(kw["cwd"], "/")
        self.assertFalse(kw.get("shell"))
        for name in ("stdin", "stdout", "stderr"):
            self.assertEqual(kw[name], subprocess.DEVNULL)
        self.assertEqual(dict(os.environ), self.fixture)
        with self.assertRaisesRegex(ValueError, "refused"):
            cli._refuse_in_session("setup")
        self.assertEqual(json.loads(self.out.getvalue())["status"], "requested")

    def test_no_passthrough(self):
        for extra in ("Terminal", "--args", "https://example.invalid", "--env=HOME=/tmp"):
            with self.assertRaises(SystemExit):
                self.invoke(extra)
            self.assertIn("unrecognized arguments", self.err.getvalue())
        self.run.assert_not_called()

    def test_macos_only(self):
        with patch("sys.platform", "linux"):
            self.assertEqual(self.invoke(), 1)
        self.run.assert_not_called()

    def test_failure_and_timeout_no_replay(self):
        self.run.return_value.returncode = 1
        self.assertEqual(self.invoke(), 1)
        self.run.side_effect = subprocess.TimeoutExpired("open", 10)
        self.assertEqual(self.invoke(), 1)
        self.assertIn("unknown", self.err.getvalue())
        self.assertEqual(self.run.call_count, 2)
