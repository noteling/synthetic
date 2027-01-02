"""M25 test 11: the three-failure stop alert is one outbox message to limit_notify; the core makes no network call.

Replaces the pre-M25 tests of the direct Telegram POST (cli._send_stop_notification, removed in M25 S6)."""
import io
import subprocess
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from synthetics import cli
from synthetics.engine import Engine, WorkerStopped, owner_command, read_limit_override
from synthetics.store import Store


class Boom:
    def run(self, context):
        raise RuntimeError("model unavailable")


def no_network(*args, **kwargs):
    raise AssertionError("the stop alert must not touch the network")


class StopAlertTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        with Store(self.home) as store:
            store.initialize("Rowan", "Maintainer")
            store.feed("codex-manager", "work", source="test")

    def outbox(self):
        with Store(self.home) as store:
            return [m for m in store.outbox_list() if m["to"] == "codex-manager" and "stopped" in m["body"]]

    def test_three_failures_queue_one_alert_and_no_network(self):
        engine = Engine(self.home, Boom(), limit_notify="codex-manager")
        with mock.patch.object(urllib.request, "urlopen", no_network):
            with self.assertRaises(WorkerStopped):
                engine.serve(poll_seconds=0.01, retry_seconds=0.01,
                             on_stop=lambda reason, failures: cli._queue_stop_alert(
                                 self.home, reason, failures, engine.limit_notify))
        sent = self.outbox()
        self.assertEqual(len(sent), 1)
        self.assertIn("Rowan stopped after 3 failed sessions", sent[0]["body"])
        self.assertIn("model unavailable", sent[0]["body"])

    def test_idempotent_per_last_run(self):
        first = cli._queue_stop_alert(self.home, "x", 3, "codex-manager")
        again = cli._queue_stop_alert(self.home, "x", 3, "codex-manager")
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(len(self.outbox()), 1)

    def test_the_alert_says_what_to_press_before_the_details(self):
        reason = "Claude CLI exited with status 1.\n See /Users/x/runs/run-1.stderr.txt."
        said = cli._queue_stop_alert(self.home, reason, 3, "codex-manager")["body"]
        plain, details = said.split("\n\n")
        self.assertTrue(plain.startswith("Rowan stopped after 3 failed sessions. To let it try again, "), said)
        # After a Mac restart the worker runs but is paused, and Desk shows the other button.
        self.assertIn("in Synthetics Desk and press Restart. If you see Resume instead, ", plain)
        self.assertTrue(plain.endswith("If the cause is still there, it will stop again."), said)
        for late in ("Claude CLI", "stderr.txt", "limit resume", "worker restart", str(self.home)):
            self.assertNotIn(late, plain)
        self.assertIn("Last error: Claude CLI exited with status 1. See /Users/x/runs/run-1.stderr.txt.\n", details)

    def test_the_command_in_the_alert_clears_the_stop_and_then_restarts(self):
        for _ in range(3):
            with Store(self.home) as store:
                run = store.run_begin()
                store.run_fail(run["id"], "boom")
        said = cli._queue_stop_alert(self.home, "boom", 3, "codex-manager")["body"]
        command = owner_command(self.home.resolve())
        pasted = said.split(" on the Mac: ")[1]
        self.assertEqual(pasted, "%s limit resume && %s worker restart" % (command, command))
        # As pasted into a new Terminal window. The made-up home has no launch agent, so nothing is really restarted.
        ran = subprocess.run(["/bin/sh", "-c", pasted], cwd="/", capture_output=True, text=True, timeout=60,
                             env={"PATH": "/usr/bin:/bin", "HOME": str(self.home)})
        self.assertEqual(read_limit_override(self.home).get("resume_after_run"), run["id"], ran.stderr)
        self.assertNotEqual(ran.returncode, 0)
        self.assertNotIn("usage:", ran.stderr)  # both commands exist as written

    def test_no_notify_logs_and_queues_nothing(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertIsNone(cli._queue_stop_alert(self.home, "x", 3, None))
        self.assertIn("no limit_notify", err.getvalue())
        self.assertEqual(self.outbox(), [])

    def test_outbox_failure_logs_to_stderr_without_fallback(self):  # C6
        err = io.StringIO()
        with mock.patch.object(Store, "message_send", side_effect=OSError("disk full")), \
                mock.patch.object(urllib.request, "urlopen", no_network), redirect_stderr(err):
            self.assertIsNone(cli._queue_stop_alert(self.home, "x", 3, "codex-manager"))
        self.assertIn("not queued", err.getvalue())

    def test_no_telegram_in_core_cli(self):
        self.assertFalse(hasattr(cli, "_send_stop_notification"))
        self.assertFalse(hasattr(cli, "_TELEGRAM_API_BASE"))


if __name__ == "__main__":
    unittest.main()
