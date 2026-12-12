"""Corp deploy CD5: `synthetics upgrade check` (read-only, no network) and docs/corp-upgrade.md (plan-cd5 r0).

A stale corp root is built here the way a 12-08/09 engine left it: homes, local project logs (one with grants on,
one open), a local company log, no company.json. No live root, no relay, no network: a socket guard fails any test
that tries to connect. Every call that could block (the worker lock probe) runs in a thread with a bounded join.
"""

import contextlib
import fcntl
import io
import json
import os
import re
import shlex
import socket
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import __version__, authority, companyjoin, roster
from synthetics.cli import main, parser as cli_parser
from synthetics.projects import ProjectStore
from synthetics.store import Store

from tests.test_company_project import make_company

REPO = Path(__file__).resolve().parent.parent
SHEET = REPO / "docs" / "corp-upgrade.md"
NOW = datetime(2026, 12, 12, 15, 0, 0, tzinfo=timezone.utc)


def bounded(fn, seconds=20):
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - handed back to the test
            box["error"] = exc
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise AssertionError("call did not return within %ss" % seconds)
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _no_network(*a, **k):
    raise AssertionError("upgrade check made a network call")


def stamp(dt):
    return dt.strftime("%Y%m%dT%H%M%SZ")


class StaleRoot(unittest.TestCase):
    """Root with homes ana and bo; project `open` (grants off, 2 entries), project `closed` (grants on, ana has a
    write grant, 1 entry), project `empty` (no entries); a company log with 2 entries; no company.json."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "root"
        self.root.mkdir(mode=0o700)
        self.ana_home, self.bo_home = self.root / "ana", self.root / "bo"
        # 0.2.1: both homes are on the cost defaults (dream + compact, no context_budget key), so these tests see
        # only the server-move steps; test_cost_defaults covers the cost_defaults step
        with Store(self.ana_home) as s:
            self.ana = s.initialize("Ana", "engineer")["id"]
            s.routine_seed(["dream", "compact"])
        with Store(self.bo_home) as s:
            self.bo = s.initialize("Bo", "engineer")["id"]
            s.routine_seed(["dream", "compact"])
        with self.ps("open") as ps:
            ps.append([{"kind": "post", "body": {"topic": "a", "body": "x"}}], author=self.ana)
            ps.append([{"kind": "post", "body": {"topic": "b", "body": "y"}}], author=self.bo)
        with self.ps("closed") as ps:
            ps.grant(self.ana, "write", by="david")
            ps.append([{"kind": "post", "body": {"topic": "c", "body": "z"}}], author=self.ana)
        with self.ps("empty"):
            pass
        with roster.CompanyStore(roster.company_path(self.root)) as cs:
            cs.append([{"kind": "person", "body": {"id": "david", "name": "David", "kind": "human",
                                                   "source": "test", "certainty": "stated"}},
                       {"kind": "person", "body": {"id": self.ana, "name": "Ana", "kind": "employee",
                                                   "source": "test", "certainty": "stated"}}],
                      author="operator:test", operator=True)
        self.backups = Path(self.temp.name) / "backups"
        self.backups.mkdir(mode=0o700)
        guard = mock.patch.object(socket.socket, "connect", _no_network)
        guard.start()
        self.addCleanup(guard.stop)

    def ps(self, name):
        return ProjectStore(self.root / "projects" / name / "memory.sqlite3", name)

    def check(self, **kw):
        from synthetics import upgradecheck
        kw.setdefault("now", NOW)
        return bounded(lambda: upgradecheck.check(self.ana_home, **kw))

    def cli(self, *argv, env=None):
        environ = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        environ.update(env or {})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = bounded(lambda: main(["--home", str(self.ana_home), "upgrade", "check", *argv]))
        return code, out.getvalue(), err.getvalue()

    def steps(self, report):
        return [s["step"] for s in report["remaining"]]

    def backup(self, employee, when):
        p = self.backups / ("satchel-%s-%s.tar" % (employee, stamp(when)))
        p.write_bytes(b"not checked here")
        return p

    def migrate_all(self):
        """What a finished upgrade leaves: local logs renamed aside (as push --confirm does), company.json in
        every home."""
        for p in ("open", "closed", "empty"):
            f = self.root / "projects" / p / "memory.sqlite3"
            f.rename(f.with_name("memory.sqlite3.pushed"))
        c = roster.company_path(self.root)
        c.rename(c.with_name("memory.sqlite3.pushed"))
        for h in (self.ana_home, self.bo_home):
            make_company(h)


class Report(StaleRoot):
    def test_engine_names_version_and_python(self):
        r = self.check()
        self.assertEqual(r["engine"]["version"], __version__)
        self.assertEqual(r["engine"]["python"], "%d.%d.%d" % sys.version_info[:3])
        self.assertEqual(r["engine"]["commit"], companyjoin.engine_commit())

    def test_every_home_on_the_root(self):
        r = self.check()
        self.assertEqual(r["root"], str(self.root))
        self.assertEqual([(h["employee"], h["home"]) for h in r["homes"]],
                         sorted([(self.ana, str(self.ana_home)), (self.bo, str(self.bo_home))],
                                key=lambda x: x[1]))
        for h in r["homes"]:
            self.assertFalse(h["company_json"])
            self.assertFalse(h["worker_running"])

    def test_projects_entries_grants_and_who_has_no_grant(self):
        r = self.check()
        by = {p["project"]: p for p in r["projects"]}
        self.assertEqual(sorted(by), ["closed", "open"])  # `empty` has no entries: nothing to carry
        self.assertEqual(by["open"]["entries"], 2)
        self.assertFalse(by["open"]["grants_on"])
        # rehearsal finding (memory-5133cea0): import closes a formerly open project, so every home needs a grant
        self.assertEqual(by["open"]["no_grant"], sorted([self.ana, self.bo]))
        self.assertEqual(by["closed"]["entries"], 1)
        self.assertTrue(by["closed"]["grants_on"])
        self.assertEqual(by["closed"]["no_grant"], [self.bo])
        self.assertIn("synthetics project push open --out FILE", by["open"]["push"])

    def test_grants_off_with_leftover_grant_rows_still_lists_every_home(self):
        # grants off is what decides it, not the rows: a project whose meta says off but still has a grant row
        # (hand-edited or half-provisioned) is closed with no grants by import, so ana needs one too
        import sqlite3
        f = self.root / "projects" / "open" / "memory.sqlite3"
        with self.ps("open") as ps:
            ps.grant(self.ana, "write", by="david")
        conn = sqlite3.connect(str(f))
        try:
            with conn:
                conn.execute("UPDATE meta SET v='off' WHERE k='grants'")
        finally:
            conn.close()
        by = {p["project"]: p for p in self.check()["projects"]}
        self.assertFalse(by["open"]["grants_on"])
        self.assertEqual(by["open"]["no_grant"], sorted([self.ana, self.bo]))

    def test_company_log_entries(self):
        r = self.check()
        self.assertEqual(r["company_log"]["entries"], 2)
        self.assertIn("synthetics roster company push --out FILE", r["company_log"]["push"])

    def test_remaining_steps_in_sheet_order(self):
        r = self.check()
        # the order the rehearsal kit proved (sheet-r1): every project exported and imported, grants for the
        # formerly open ones, company.json in every home (step 3 needs it), each --confirm, then the company log
        self.assertEqual(self.steps(r), ["project_export", "grant", "company_join", "project_confirm",
                                         "company_push"])
        self.assertFalse(r["done"])
        by = {s["step"]: s["detail"] for s in r["remaining"]}
        self.assertIn("project push --all --out D/projects", by["project_export"])
        self.assertIn("python -m relay --pg-conninfo-file owner.conninfo project import TENANT open "
                      "D/projects/open.bundle --by NAME", by["project_export"])
        self.assertIn("project push closed --confirm D/projects/closed.bundle", by["project_confirm"])
        self.assertIn("project push open --confirm D/projects/open.bundle", by["project_confirm"])
        grant = by["grant"]
        self.assertIn("owner.conninfo project grant TENANT open %s write" % self.bo, grant)
        self.assertIn("owner.conninfo project grant TENANT closed %s" % self.bo, grant)
        self.assertNotIn("project grant TENANT closed %s" % self.ana, grant)
        self.assertIn("company join --server URL --tenant TENANT --token-dir D --all-homes",
                      by["company_join"])

    def test_join_comes_before_every_push_confirm(self):
        # Codex 06:43Z 12-12 (rehearsed order, authority.md: company.json in every home before any push --confirm):
        # pinned in the report, the rendered list and STEPS, so the sheet and the check cannot drift apart
        from synthetics import upgradecheck
        r = self.check()
        steps = self.steps(r)
        confirms = [i for i, s in enumerate(r["remaining"]) if " push " in s["detail"] and "--confirm" in s["detail"]]
        self.assertEqual([steps[i] for i in confirms], ["project_confirm", "company_push"])
        self.assertLess(steps.index("company_join"), min(confirms))
        text = upgradecheck.render(r)
        self.assertLess(text.index("company_join:"), text.index("project_confirm:"))
        self.assertLess(text.index("company_join:"), text.index("company_push:"))
        s = upgradecheck.STEPS
        self.assertLess(s.index("company_join"), s.index("project_confirm"))
        self.assertLess(s.index("company_join"), s.index("company_push"))

    def test_nothing_remains_on_a_migrated_root(self):
        self.migrate_all()
        r = self.check(backup_dir=self.backups)
        self.assertEqual(r["remaining"], [])
        self.assertTrue(r["done"])
        self.assertEqual(r["projects"], [])
        self.assertEqual(r["company_log"]["entries"], 0)
        self.assertTrue(all(h["company_json"] for h in r["homes"]))

    def test_one_home_without_company_json_still_needs_join(self):
        self.migrate_all()
        (self.bo_home / "company.json").unlink()
        r = self.check()
        self.assertEqual(self.steps(r), ["company_join"])
        missing = r["remaining"][0]["detail"].split("no company.json in: ", 1)[1]
        self.assertEqual(missing, str(self.bo_home))

    def test_company_log_alone_remaining(self):
        for p in ("open", "closed"):
            f = self.root / "projects" / p / "memory.sqlite3"
            f.rename(f.with_name("memory.sqlite3.pushed"))
        r = self.check()
        self.assertEqual(self.steps(r), ["company_join", "company_push"])


class Workers(StaleRoot):
    def test_a_running_worker_shows_and_stop_comes_first(self):
        lock = (self.bo_home / "worker.lock").open("a+")
        self.addCleanup(lock.close)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.write("4242")
        lock.flush()
        r = self.check()
        by = {h["employee"]: h for h in r["homes"]}
        self.assertTrue(by[self.bo]["worker_running"])
        self.assertEqual(by[self.bo]["worker_pid"], 4242)
        self.assertFalse(by[self.ana]["worker_running"])
        self.assertEqual(self.steps(r)[0], "stop_workers")
        self.assertIn(str(self.bo_home), r["remaining"][0]["detail"])
        self.assertNotIn(str(self.ana_home), r["remaining"][0]["detail"])

    def test_a_running_worker_on_a_migrated_root_still_counts_as_done(self):
        """Workers run after the upgrade: the last sheet step starts them again."""
        self.migrate_all()
        lock = (self.bo_home / "worker.lock").open("a+")
        self.addCleanup(lock.close)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertTrue(self.check()["done"])


class Backups(StaleRoot):
    def test_not_checked_without_backup_dir(self):
        r = self.check()
        self.assertTrue(all(h["backup"] == "not_checked" for h in r["homes"]))
        self.assertNotIn("backup", self.steps(r))

    def test_today_counts_yesterday_does_not(self):
        self.backup(self.ana, NOW - timedelta(hours=2))
        self.backup(self.bo, NOW - timedelta(days=1))
        r = self.check(backup_dir=self.backups)
        by = {h["employee"]: h for h in r["homes"]}
        self.assertTrue(by[self.ana]["backup"]["today"])
        self.assertFalse(by[self.bo]["backup"]["today"])
        self.assertEqual(self.steps(r)[0], "backup")
        self.assertIn(str(self.bo_home), r["remaining"][0]["detail"])
        self.assertNotIn(str(self.ana_home), r["remaining"][0]["detail"])

    def test_newest_archive_wins(self):
        self.backup(self.bo, NOW - timedelta(days=3))
        newest = self.backup(self.bo, NOW - timedelta(minutes=5))
        self.backup(self.ana, NOW)
        r = self.check(backup_dir=self.backups)
        by = {h["employee"]: h for h in r["homes"]}
        self.assertEqual(by[self.bo]["backup"]["file"], str(newest))
        self.assertNotIn("backup", self.steps(r))

    def test_none_found(self):
        r = self.check(backup_dir=self.backups)
        self.assertTrue(all(h["backup"] is None for h in r["homes"]))
        self.assertEqual(self.steps(r)[0], "backup")

    def test_another_employees_archive_does_not_count(self):
        self.backup(self.ana, NOW)
        self.backup("employee-" + "0" * 32, NOW)
        r = self.check(backup_dir=self.backups)
        by = {h["employee"]: h for h in r["homes"]}
        self.assertIsNone(by[self.bo]["backup"])

    def test_today_is_utc_today(self):
        late = datetime(2026, 12, 11, 23, 59, 0, tzinfo=timezone.utc)
        self.backup(self.ana, late)
        self.backup(self.bo, late)
        self.assertFalse(any(h["backup"]["today"] for h in
                             self.check(backup_dir=self.backups, now=NOW)["homes"]))
        self.assertTrue(all(h["backup"]["today"] for h in
                            self.check(backup_dir=self.backups,
                                       now=datetime(2026, 12, 11, 23, 59, 30, tzinfo=timezone.utc))["homes"]))
        # just after midnight UTC: still the morning of the 11th west of UTC, but today is the UTC date
        early = datetime(2026, 12, 12, 0, 0, 10, tzinfo=timezone.utc)
        self.backup(self.ana, early)
        self.backup(self.bo, early)
        self.assertTrue(all(h["backup"]["today"] for h in
                            self.check(backup_dir=self.backups,
                                       now=datetime(2026, 12, 12, 0, 0, 30, tzinfo=timezone.utc))["homes"]))

    def test_no_backup_step_once_nothing_else_remains(self):
        self.migrate_all()
        self.assertEqual(self.check(backup_dir=self.backups)["remaining"], [])


class ReadOnly(StaleRoot):
    def snapshot(self):
        out = {}
        for p in sorted(Path(self.temp.name).rglob("*")):
            if p.is_file():
                st = p.stat()
                out[str(p)] = (st.st_mtime_ns, st.st_size, p.read_bytes())
        return out

    def test_nothing_on_the_root_changes(self):
        self.backup(self.ana, NOW)
        before = self.snapshot()
        self.check(backup_dir=self.backups)
        code, out, err = self.cli("--backup-dir", str(self.backups), "--json")
        self.assertEqual(code, 0, err)
        after = self.snapshot()
        self.assertFalse(set(before) - set(after), "files vanished")
        for k in before:
            if k.endswith("-shm"):
                continue  # SQLite's shared-memory index: every reader updates it; it holds no data
            self.assertEqual(after[k], before[k], k)
        # sqlro.connect_ro's documented fallback (like any WAL reader) may leave an empty -wal and its -shm next to
        # an existing database; nothing else may appear, and no database byte changes.
        for k in set(after) - set(before):
            base, _, side = k.rpartition("-")
            self.assertIn(side, ("wal", "shm"), k)
            self.assertIn(base, before, k)
            if side == "wal":
                self.assertEqual(after[k][1], 0, k)

    def test_no_store_is_opened(self):
        """A stale home must not be migrated by the new engine: no Store() during the check."""
        with mock.patch("synthetics.store.Store.__init__", side_effect=AssertionError("Store opened")):
            self.check(backup_dir=self.backups)


class Unreadable(StaleRoot):
    def test_unreadable_project_log_is_named_never_empty(self):
        f = self.root / "projects" / "open" / "memory.sqlite3"
        f.write_bytes(b"this is not sqlite" * 64)
        code, out, err = self.cli()
        self.assertEqual(code, 1)
        self.assertIn(str(f), err)
        self.assertIn("project_unreadable", err)

    def test_unreadable_company_log_is_named(self):
        f = roster.company_path(self.root)
        f.write_bytes(b"this is not sqlite" * 64)
        code, out, err = self.cli()
        self.assertEqual(code, 1)
        self.assertIn(str(f), err)
        self.assertIn("company_unreadable", err)


class Cli(StaleRoot):
    def test_text_report_exits_zero_with_steps_remaining(self):
        code, out, err = self.cli("--backup-dir", str(self.backups))
        self.assertEqual(code, 0, err)
        self.assertIn("engine: %s" % __version__, out)
        self.assertIn("remaining:", out)
        for word in ("backup", "project_export", "grant", "company_join", "project_confirm", "company_push"):
            self.assertIn(word, out)
        self.assertIn(self.ana, out)

    def test_text_report_says_backups_not_checked(self):
        code, out, err = self.cli()
        self.assertIn("backups: not checked (pass --backup-dir)", out)

    def test_json_is_the_report(self):
        code, out, err = self.cli("--json")
        self.assertEqual(code, 0, err)
        r = json.loads(out)
        self.assertEqual(sorted(r), ["company_log", "done", "engine", "homes", "projects", "remaining", "root",
                                     "summary"])

    # Codex g1 (event-5afb04cd): exit 0 is a report, so the count comes first and is never read as done.
    def test_first_line_counts_the_steps_that_remain(self):
        n = len(self.check()["remaining"])
        self.assertGreater(n, 1)
        code, out, err = self.cli()
        self.assertEqual(code, 0, err)
        first = out.splitlines()[0]
        self.assertTrue(first.startswith("%d steps remain " % n), first)
        self.assertIn("not that the move is done", first)
        self.assertNotIn("nothing remains", out)

    def test_first_line_when_nothing_remains(self):
        self.migrate_all()
        code, out, err = self.cli()
        self.assertEqual(code, 0, err)
        self.assertTrue(out.splitlines()[0].startswith("nothing remains: "), out)

    def test_json_summary_is_top_level(self):
        r = json.loads(self.cli("--json")[1])
        self.assertEqual(r["summary"], "%d steps remain" % len(r["remaining"]))
        self.migrate_all()
        r = json.loads(self.cli("--json")[1])
        self.assertEqual((r["summary"], r["remaining"]), ("nothing remains", []))

    def test_one_step_is_said_in_the_singular(self):
        from synthetics import upgradecheck
        self.assertEqual(upgradecheck.summary([{"step": "grant"}]), "1 step remains")
        self.assertEqual(upgradecheck.summary([{"step": "grant"}, {"step": "company_push"}]), "2 steps remain")
        self.assertEqual(upgradecheck.summary([]), "nothing remains")

    # Codex g2 (event-5afb04cd): a name and a date are not proof; every backup line says so.
    def test_each_backup_line_says_it_is_not_verified(self):
        a = self.backup(self.ana, datetime.now(timezone.utc))
        b = self.backup(self.bo, datetime.now(timezone.utc) - timedelta(days=2))
        code, out, err = self.cli("--backup-dir", str(self.backups))
        self.assertEqual(code, 0, err)
        lines = [ln for ln in out.splitlines() if "; backup: satchel-" in ln]
        self.assertEqual(len(lines), 2, out)
        for f in (a, b):
            line = [ln for ln in lines if f.name in ln][0]
            self.assertTrue(line.endswith("; not verified: run synthetics home verify %s)" % f), line)

    def test_done_text(self):
        self.migrate_all()
        code, out, err = self.cli()
        self.assertEqual(code, 0, err)
        self.assertIn("nothing remains", out)

    def test_refused_inside_an_employee_session(self):
        code, out, err = self.cli(env={authority.SESSION_ENV: "run-x"})
        self.assertEqual(code, 1)
        self.assertIn("owner_only", err)

    def test_backup_dir_not_a_folder_is_a_usage_error(self):
        code, out, err = self.cli("--backup-dir", str(self.backups / "nope"))
        self.assertEqual(code, 2)
        self.assertIn("usage_error", err)

    def test_not_a_home(self):
        environ = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        err = io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            code = main(["--home", str(self.root / "nobody"), "upgrade", "check"])
        self.assertEqual(code, 1)
        self.assertIn("home_missing", err.getvalue())


# ---- the sheet ------------------------------------------------------------------------------------------------
DOCTOR_COMPANY_CODES = ("company_config", "company_unmigrated", "projects_unmigrated", "project_unreadable")


class Sheet(unittest.TestCase):
    def setUp(self):
        self.text = SHEET.read_text(encoding="utf-8")

    def code_lines(self):
        return {m.group(1) for m in re.finditer(r"^\| \*\*([a-z_]+)\*\* \|", self.text, re.M)}

    def test_says_exit_zero_is_a_report_and_backups_are_unverified(self):
        flat = " ".join(self.text.split())
        self.assertIn("it is a report, not a pass", flat)
        self.assertIn("`N steps remain` or `nothing remains`; read that, not the exit code", flat)
        self.assertIn("not verified: run synthetics home verify <file>", flat)

    def test_every_join_code_has_one_line(self):
        src = (REPO / "synthetics" / "companyjoin.py").read_text(encoding="utf-8")
        codes = set(re.findall(r'JoinError\("([a-z_]+)"', src))
        self.assertGreaterEqual(len(codes), 16)
        missing = codes - self.code_lines()
        self.assertFalse(missing, "codes with no line in docs/corp-upgrade.md: %s" % sorted(missing))

    def test_every_doctor_company_code_has_one_line(self):
        src = (REPO / "synthetics" / "doctor.py").read_text(encoding="utf-8")
        for code in DOCTOR_COMPANY_CODES[:1]:
            self.assertIn('"%s"' % code, src)
        missing = set(DOCTOR_COMPANY_CODES) - self.code_lines()
        self.assertFalse(missing, sorted(missing))

    def test_each_code_line_appears_once(self):
        rows = re.findall(r"^\| \*\*([a-z_]+)\*\* \|", self.text, re.M)
        self.assertEqual(len(rows), len(set(rows)))

    def test_every_quoted_engine_command_parses(self):
        cmds = re.findall(r"^\s+synthetics (.+)$", self.text, re.M)
        self.assertGreaterEqual(len(cmds), 8)
        p = cli_parser()
        for c in cmds:
            argv = shlex.split(c.split("  #")[0])
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    p.parse_args(argv)
                except SystemExit as exc:
                    self.fail("sheet command does not parse: synthetics %s (%s; %s)" % (c, exc, err.getvalue()))

    def test_the_order_of_the_laptop_steps(self):
        order = ["stop", "Satchel", "install", "upgrade check", "project push --all --out", "project import",
                 "project grant", "company join", "--confirm D/projects", "roster company push --out", "start",
                 "doctor", "cost defaults"]
        body = self.text.split("## Per laptop", 1)[1]
        at = [body.find(w) for w in order]
        self.assertTrue(all(i >= 0 for i in at), dict(zip(order, at)))
        self.assertEqual(at, sorted(at), dict(zip(order, at)))
        # the numbered step headings themselves, not the first mention (step 4 names later steps too)
        heads = re.findall(r"^(\d+)\. \*\*(.+?)\*\*", body.split("\n## ", 1)[0], re.M)
        self.assertEqual([int(n) for n, _ in heads], list(range(1, len(order) + 1)))
        self.assertEqual([h for _, h in heads],
                         ["stop", "Satchel", "install", "upgrade check", "project push --all --out", "project import",
                          "project grant", "company join", "project push --confirm D/projects",
                          "roster company push --out", "start", "doctor", "cost defaults"])  # 0.2.1 step 13

    def test_says_the_container_was_never_built_or_run_here(self):
        # Codex's wording (06:43Z 12-12), the same as the relay's operating.md
        self.assertIn("we have not built or run it", self.text)
        self.assertNotIn("built but", self.text)

    def test_known_and_assumed(self):
        self.assertIn("## Known and assumed", self.text)
        self.assertIn("upgrade check", self.text.split("## Known and assumed", 1)[1].split("##", 1)[0])

    def it_step_4(self):
        return " ".join(self.text.split("## IT, once", 1)[1].split("## Per laptop", 1)[0].split())

    def laptop_step(self, n):
        body = self.text.split("## Per laptop", 1)[1].split("\n## ", 1)[0]
        part = re.split(r"^%d\. \*\*" % n, body, flags=re.M)[1]
        return " ".join(re.split(r"^\d+\. \*\*", part, flags=re.M)[0].split())

    def test_grant_batches_follow_the_imports_in_order(self):
        # CD5c (Codex ruling B, 12-12): the project batch has no --company, so the company import is not refused
        # with grant_conflict; the company read batch comes after the company import and keeps the bundle's write
        it = self.it_step_4()
        project_batch = "grant-batch T --employees employees.csv --project P:write"
        company_batch = "grant-batch T --employees employees.csv --company read"
        self.assertIn(project_batch, it)
        self.assertIn(company_batch, it)
        self.assertLess(it.index(project_batch), it.index(company_batch))
        self.assertNotIn("--company read --project", it)
        self.assertIn("never lowers a grant", it)
        self.assertIn("kept write (asked read)", it)
        self.assertIn("`company grant T EMPLOYEE read`", it)
        self.assertIn("`project grant T P EMPLOYEE read`", it)
        self.assertIn("3 commands cover everyone", it)
        self.assertIn("project grants batch (IT step 4, `--project` only, no `--company`)", self.laptop_step(7))
        self.assertIn("IT runs the company read batch (IT step 4)", self.laptop_step(10))

    def test_it_batch_refusals_have_one_line_each(self):
        it = self.it_step_4()
        self.assertIn("neither `--company` nor `--project`: `usage_error`, nothing is granted", it)
        self.assertIn("`company import` says `grant_conflict`", it)
        self.assertIn("`company revoke T EMPLOYEE`", it)

    def test_step_7_names_no_read_grant_not_head_0(self):
        # x1 (#260): --confirm before the grant refuses no_read_grant with the grant line and renames nothing
        step = self.laptop_step(7)
        self.assertIn("refuses with `no_read_grant`", step)
        self.assertIn("renames nothing", step)
        self.assertIn("as a fallback", step)
        self.assertNotIn("server_head_mismatch", step)
        self.assertNotIn("head 0", step)

    def test_points_to_the_relay_health_reasons_not_a_copy(self):
        self.assertIn("operating.md", self.text)
        self.assertNotIn("**schema_behind**", self.text)


if __name__ == "__main__":
    unittest.main()
