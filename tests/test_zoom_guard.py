"""Offline dispatch boundary: never run a real helper."""
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from synthetics import cli, zoom_launch as zoom
from synthetics.store import Store, SESSION_ENV
from tests.humans_fixture import write_host_humans


REF = "ab" * 16
NEW = "cd" * 16
START = "2026-12-17T15:00:00+00:00"
TARGET = ("98760123451", "NeverPersist_123")


class Guard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Store(tmp.name)
        self.addCleanup(self.db.close)
        self.db.initialize("Test", "engineer")
        write_host_humans(self.db.home)
        self.first = self.db.feed("david", "join")["id"]
        self.run = self.db.run_begin()["id"]
        fake = patch.object(zoom, "launch_zoom", return_value="dispatched")
        self.launch = fake.start()
        self.addCleanup(fake.stop)

    def join(self, ref=REF, start=START, number=TARGET[0], password=TARGET[1]):
        return zoom.guarded_join(self.db.home, self.run, ref, start, number, password)

    def check_private(self):
        dump = "\n".join(self.db.db.iterdump())
        for secret in TARGET + (REF, NEW, START):
            self.assertFalse(secret in dump, "private Zoom data persisted")

    def check_alert(self):
        notice, = self.db.outbox_list()
        self.assertEqual(notice["to"], "david")
        self.assertEqual(notice["level"], "urgent")
        self.assertIn("uncertain join", notice["body"])
        self.assertIn("Do not retry", notice["body"])
        attempt, = self.db._all("join_attempts")
        self.assertEqual(attempt["status"], "uncertain")
        self.assertIn(attempt["id"], notice["body"])
        self.check_private()
        return attempt["id"]

    def restart(self):
        self.assertEqual(self.db.recover_runs(), 1)
        run = self.db.run_begin()
        self.assertEqual(run["event_ids"], [self.first])
        self.run = run["id"]

    def test_dispatched_before_turn_commit(self):
        self.assertEqual(self.join(), "dispatched")
        self.restart()
        self.assertEqual(self.join(), "refused")
        self.assertEqual(self.join(NEW), "refused")
        self.launch.assert_called_once_with(*TARGET)
        self.assertFalse(self.db.outbox_list())
        self.assertEqual(self.join(NEW, start="2026-12-18T15:00:00Z"), "dispatched")
        self.assertEqual(self.join("ef" * 16, number="123456789"), "dispatched")
        self.check_private()

    def test_lookup_while_unresolved(self):
        def helper(*args):
            self.launch.side_effect = None
            self.assertEqual(self.join(NEW, start="2026-12-17T10:00:00-05:00"), "refused")
            self.assertEqual(self.join(password="different"), "refused")
            return "dispatched"

        self.launch.side_effect = helper
        self.assertEqual(self.join(), "dispatched")
        self.launch.assert_called_once_with(*TARGET)

    def test_turn_ends_during_helper(self):
        def helper(*args):
            self.db.run_finish(self.run, "done")
            return "uncertain"

        self.launch.side_effect = helper
        self.assertEqual(self.join(), "uncertain")
        self.check_alert()

    def test_timeout_alerts_before_restart(self):
        self.launch.return_value = "uncertain"
        self.assertEqual(self.join(), "uncertain")
        self.check_alert()
        self.restart()
        self.assertEqual(self.join(), "refused")
        self.launch.assert_called_once_with(*TARGET)
        self.check_alert()

    def test_crash_before_helper(self):
        original = Store.claim_join

        def crash(*args):
            original(*args)
            raise SystemExit

        with patch.object(Store, "claim_join", crash):
            with self.assertRaises(SystemExit):
                self.join()
        self.restart()
        self.assertEqual(self.join(NEW), "refused")
        self.launch.assert_not_called()
        self.check_alert()

    def test_crash_after_helper_and_later_event(self):
        self.launch.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            self.join()
        self.launch.side_effect = None
        self.restart()
        self.assertEqual(self.join(), "refused")
        self.db.run_finish(self.run, "done")
        later = self.db.feed("david", "join")
        self.assertNotEqual(later["id"], self.first)
        run = self.db.run_begin()
        self.run = run["id"]
        self.assertEqual(run["event_ids"], [later["id"]])
        self.assertEqual(self.join(NEW), "refused")
        self.launch.assert_called_once_with(*TARGET)
        self.check_alert()

    def test_atomic_recovery(self):
        self.launch.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            self.join()
        save = self.db._save

        def fail(table, *args):
            save(table, *args)
            if table == "messages":
                raise OSError()

        with patch.object(self.db, "_save", side_effect=fail), self.assertRaises(OSError):
            self.db.recover_runs()
        self.assertFalse(self.db.outbox_list())
        self.restart()
        self.db.recover_runs()
        self.check_alert()

    def test_absent_human(self):
        with patch("synthetics.capture.humans", return_value={"senders": []}):
            self.assertEqual(self.join(), "refused")
        self.launch.assert_not_called()

    def test_invalid_inputs(self):
        for args in [(TARGET[0],), (REF, ""), (REF, "2026-12-17T15:00:00")]:
            self.assertEqual(self.join(*args), "refused")
        self.launch.assert_not_called()
        self.check_private()

    def test_unexpected_helper_error(self):
        self.launch.side_effect = RuntimeError(str(TARGET))
        self.assertEqual(self.join(), "uncertain")
        self.check_alert()

    def clear(self, attempt, session=""):
        out = io.StringIO()
        env = {SESSION_ENV: session, "SYNTHETICS_HOME": str(self.db.home)}
        with patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(out):
            rc = cli.main(["--home", str(self.db.home), "zoom-clear", attempt])
        return rc, out.getvalue()

    def test_operator_only_once(self):
        self.launch.return_value = "uncertain"
        self.assertEqual(self.join(), "uncertain")
        attempt = self.check_alert()
        self.assertEqual(self.clear("unknown")[0], 1)
        rc, refusal = self.clear(attempt, self.run)
        self.assertEqual(rc, 1)
        self.assertIn("owner-only", refusal)
        self.assertEqual(self.join(NEW), "refused")
        rc, output = self.clear(attempt)
        self.assertEqual(rc, 0)
        self.assertIn(attempt, output)
        self.assertEqual(self.clear(attempt)[0], 1)
        self.assertEqual(self.join(NEW), "uncertain")
        self.assertEqual(len(self.db.outbox_list()), 2)
        self.check_private()

    def test_satchel_leaves_key_local_and_blocks_until_clear(self):
        import tarfile
        from pathlib import Path
        from synthetics import satchel

        self.assertEqual(self.join(), "dispatched")
        key, = self.db.db.execute("SELECT secret FROM join_key").fetchone()
        attempt, = self.db._all("join_attempts")
        with tempfile.TemporaryDirectory() as out:
            archive = satchel.extract(self.db.home, out)["archive"]
            self.assertFalse(key in Path(archive).read_bytes())
            with tarfile.open(archive) as tar:
                (Path(out) / "state.sqlite3").write_bytes(tar.extractfile("state.sqlite3").read())
            write_host_humans(Path(out))
            copy = Store(out)
            try:
                self.assertIsNone(copy.claim_join(self.run, NEW, START, TARGET[0]))
                copy.clear_join(attempt["id"])
                self.assertTrue(copy.claim_join(self.run, NEW, START, TARGET[0]))
            finally:
                copy.close()
        self.assertEqual(self.join(NEW), "refused")
