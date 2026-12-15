"""V2: the owner's single-root usage summary."""
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import cli
from synthetics.store import Store
from tests.test_cost_why import msg, owner_env, write_host_humans


class UsageAll(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "first home"
        with Store(self.home) as store:
            store.initialize("One", "developer")
            write_host_humans(self.home)
            task = store.work_put(title="PRIVATE TITLE")
            for age, cost in [(13, 2), (0, 3), (1, None)]:
                record = store.run_begin(event_ids=[])
                store.run_finish(record["id"], "PRIVATE SUMMARY", cost=cost)
                record = store.run_get(record["id"])
                stamp = datetime.now(timezone.utc) - timedelta(days=age)
                record.update(started_at=stamp.isoformat(), tokens={"input": age + 1},
                              events=[msg("david", body="PRIVATE BODY", work_id=task["id"])])
                store._save("runs", record, "test.v2")
        with Store(self.root / "second") as store:
            store.initialize("Two", "developer")
        (self.root / "alias").symlink_to(self.home)

    def call(self, **extra):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, dict(owner_env(), **extra), clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), mock.patch.object(cli, "Store", side_effect=AssertionError):
            code = cli.main(["--home", str(self.home), "usage", "--all-homes"])
        return code, out.getvalue(), err.getvalue()

    def test_owner_rows(self):
        code, out, err = self.call()
        self.assertEqual(code, 0, err)
        self.assertNotIn("PRIVATE", out)
        self.assertNotIn("work-", out)
        self.assertNotIn(str(self.root), out)
        first, second = json.loads(out)["employees"]
        self.assertNotEqual(first["employee"], second["employee"])
        week = first["week"]
        self.assertEqual((week["runs"], week["cost_usd"], week["unknown_cost_runs"]), (2, 3, 1))
        self.assertEqual(week["change_pct"], 50)
        self.assertEqual(week["tokens"], {"input": 3})
        self.assertEqual(week.get("token_runs"), {"input": 2})
        self.assertEqual(week["last_week"]["tokens"], {"input": 14})
        self.assertEqual(first["top_waker"]["waker"], "person")
        self.assertEqual(first["suggestion"]["id"], "cost_defaults")
        self.assertIn("'./first home'", first["suggestion"]["command"])
        self.assertTrue(second["week"]["partial_week"])
        self.assertIsNone(second["week"]["change_pct"])
        self.assertIsNone(second["top_waker"])
        self.assertIsNone(second["suggestion"])

    def test_session_refused_before_discovery(self):
        with mock.patch("synthetics.companyjoin.homes_of", side_effect=AssertionError):
            code, out, err = self.call(SYNTHETICS_SESSION_RUN="bogus")
        self.assertNotEqual(code, 0)
        self.assertFalse(out)
        self.assertIn("owner-only", err)

    def test_bad_home_not_silently_omitted(self):
        (self.root / "second" / "humans.json").write_text("PRIVATE invalid")
        code, out, err = self.call()
        self.assertNotEqual(code, 0)
        self.assertFalse(out)
        self.assertIn("second", err)
        self.assertNotIn("PRIVATE", err)

    def test_running_session_cannot_discover(self):
        with Store(self.home) as store:
            run = store.run_begin(event_ids=[])
        with mock.patch("synthetics.companyjoin.homes_of", side_effect=AssertionError):
            code, out, err = self.call(SYNTHETICS_SESSION_RUN=run["id"], SYNTHETICS_HOME=str(self.home))
        self.assertNotEqual(code, 0)
        self.assertFalse(out)
        self.assertIn("owner-only", err)
        self.assertIn("employee usage", err)

    def test_linked_inputs_rejected(self):
        for name in ("state.sqlite3", "humans.json"):
            with self.subTest(name=name):
                link = self.home / name
                target = link.rename(self.root / name)
                link.symlink_to(target)
                code, out, err = self.call()
                self.assertNotEqual(code, 0)
                self.assertFalse(out)
                self.assertIn("first home", err)
                link.unlink()
                target.rename(link)

    def test_suggested_home_is_one_relative_argument(self):
        import shlex
        self.home = self.home.rename(self.root / "-owner's home")
        code, out, err = self.call()
        self.assertEqual(code, 0, err)
        command = json.loads(out)["employees"][0]["suggestion"]["command"]
        self.assertEqual(shlex.split(command), ["synthetics", "--home", "./-owner's home",
                                                "upgrade", "cost-defaults"])

    def test_only_read_only_handles(self):
        from synthetics import sqlro
        connections = []
        connect = sqlro.connect_ro

        def checked(db):
            conn = connect(db)
            connections.append(db)
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                conn.execute("CREATE TABLE forbidden (x)")
            return conn

        with mock.patch.object(sqlro, "connect_ro", checked):
            code, _, err = self.call()
        self.assertEqual(code, 0, err)
        self.assertEqual(connections, [d / "state.sqlite3" for d in (self.home, self.root / "second")])
