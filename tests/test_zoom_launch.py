"""Offline dispatch checks. Never invoke a real URL handler."""
import contextlib
import io
import subprocess
import types
import unittest
from unittest.mock import Mock, patch

from synthetics import zoom_launch as zoom


class ZoomLaunchTests(unittest.TestCase):
    def setUp(self):
        platform = patch.object(zoom.sys, "platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)
        run = patch.object(zoom.subprocess, "run")
        self.run_helper = run.start()
        self.addCleanup(run.stop)
        self.run_helper.return_value.returncode = 0

    def test_private_stdin_only(self):
        command = None
        for number, password in (("0" * 9, None), ("1" * 10, "b"),
                                 ("3" * 10, "AbCd1234EfGh.1"),
                                 ("2" * 11, "Az0_" + "-" * 124)):
            self.run_helper.reset_mock()
            self.assertEqual(zoom.launch_zoom(number, password), "dispatched")
            self.assertEqual(self.run_helper.call_count, 1)
            args, options = self.run_helper.call_args
            expected = "zoommtg://zoom.us/join?confno=" + number
            if password is not None:
                expected += "&pwd=" + password
            self.assertTrue(options.pop("input") == expected.encode("ascii"))
            self.assertTrue(args == ([zoom.sys.executable, "-I", "-S", "-c", zoom._HELPER],))
            self.assertTrue(command is None or command == args)
            command = args
            self.assertTrue(0 < options.pop("timeout") <= 10)
            self.assertTrue(options == dict(stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, check=False))

    def test_refusal_before_dispatch(self):
        class Tricky(str):
            def __str__(self):
                raise AssertionError

        number = "1" * 10
        for bad in (False, 1, b"abc", {}, [], "", "&x=y", "\n", "\0", ";", "%20", " ", "é"):
            self.assertEqual(zoom.launch_zoom(bad, None), "refused")
            self.assertEqual(zoom.launch_zoom(number, bad), "refused")
        for bad in (None, Tricky(number), "1" * 8, "1" * 12, "２" * 10,
                    number + "\n", number + "&pwd=x", "a" + number, number + ";"):
            self.assertEqual(zoom.launch_zoom(bad, None), "refused")
        for bad in (Tricky("a"), "a" * 129, "a&x=y", "a\n", "a?b", "a+b", "a/b",
                    "a=b", "a&b", "a b"):
            self.assertEqual(zoom.launch_zoom(number, bad), "refused")
        for platform in ("linux", "win32", "darwin2"):
            with patch.object(zoom.sys, "platform", platform):
                self.assertEqual(zoom.launch_zoom(number, None), "refused")
        self.assertEqual(self.run_helper.call_count, 0)

    def test_failure_is_silent_and_never_retried(self):
        for error in (None, subprocess.TimeoutExpired("private", 1),
                      OSError("private"), ValueError("private")):
            self.run_helper.reset_mock()
            self.run_helper.side_effect = error
            self.run_helper.return_value.returncode = 1
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                result = zoom.launch_zoom("1" * 10, "private")
            self.assertEqual(result, "uncertain")
            self.assertEqual(self.run_helper.call_count, 1)
            self.assertFalse(output.getvalue())

    def test_helper_maps_native_acceptance_only(self):
        for url, status, success in ((None, 0, False), (42, -1, False), (42, 0, True)):
            framework = Mock()
            framework.CFURLCreateWithBytes.return_value = url
            opener = framework.LSOpenCFURLRef
            opener.return_value = status
            data = b"offline"
            stream = types.SimpleNamespace(buffer=io.BytesIO(data))
            with patch("sys.stdin", stream), patch("ctypes.CDLL", return_value=framework):
                with self.assertRaises(SystemExit) as exit_status:
                    exec(zoom._HELPER, {})
            self.assertEqual(exit_status.exception.code == 0, success)
            framework.CFURLCreateWithBytes.assert_called_once_with(
                None, data, len(data), 0x08000100, None)
            if url:
                opener.assert_called_once_with(url, None)
                framework.CFRelease.assert_called_once_with(url)
            else:
                opener.assert_not_called()
