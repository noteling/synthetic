"""Storage P2: project memory on Postgres (synthetics/projectstore/postgres.py).

The P1 contract suite runs unchanged on Postgres; then what only Postgres has: the two roles (relay_app may add to a
log but never rewrite or erase it), Row Level Security per tenant, the per-project lock row, the run fence over
runs_live, versioned migrations, and ProjectStore's rules running on top of the Postgres rows.

Needs SYNTHETICS_TEST_PG_BIN and psycopg (tests/pgcluster.py); skips without them.
"""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synthetics import projectservice
from synthetics.projects import ProjectError, ProjectStore
from synthetics.projectstore import ProjectBackend
from synthetics.projectstore import postgres as pg

from tests.pgcluster import PgDatabase
from tests.test_projectstore_backend import BackendContract


def post(topic="t", body="b"):
    return {"kind": "post", "body": {"topic": topic, "body": body}}


class Interface(unittest.TestCase):
    def test_every_backend_method_is_implemented(self):
        for name, obj in vars(ProjectBackend).items():
            if callable(obj) and not name.startswith("_"):
                self.assertIsNot(getattr(pg.PostgresProjectBackend, name), obj, name)
        self.assertIsNot(pg.PostgresProjectBackend.in_transaction, ProjectBackend.in_transaction)

    def test_without_the_driver_opening_says_what_to_install(self):
        with mock.patch.object(pg, "psycopg", None), self.assertRaises(RuntimeError) as cm:
            pg.PostgresProjectBackend("host=/nonexistent dbname=x", "t", "p")
        self.assertIn("psycopg", str(cm.exception))

    def test_repr_never_shows_the_connection_string(self):
        be = pg.PostgresProjectBackend.__new__(pg.PostgresProjectBackend)
        be.tenant, be.project = "t", "p"
        self.assertEqual(repr(be), "<PostgresProjectBackend t/p>")

    def test_body_enc_default_is_json_v1(self):
        self.assertEqual(pg.BODY_ENC, "json-v1")
        self.assertIn("body_enc text NOT NULL DEFAULT 'json-v1'", "\n".join(pg.MIGRATIONS[0][2]))

    def test_app_role_has_no_delete_and_no_log_rewrite(self):
        grants = [s for s in pg.MIGRATIONS[0][2] if s.startswith("GRANT ")]
        text = "\n".join(grants)
        self.assertNotIn("DELETE", text)
        self.assertNotIn("ALL", text)
        for stmt in grants:
            if "UPDATE" in stmt:
                for table in ("entries", "source_bytes", "keys", "audit", "grants"):
                    self.assertNotRegex(stmt, r"\b%s\b" % table, stmt)

    def test_every_table_has_row_level_security(self):
        stmts = pg.MIGRATIONS[0][2]
        for table in pg.TABLES:
            self.assertIn("ALTER TABLE %s ENABLE ROW LEVEL SECURITY" % table, stmts)
            # relay_owner owns the tables: without FORCE, RLS would not bind the operator actions it runs.
            self.assertIn("ALTER TABLE %s FORCE ROW LEVEL SECURITY" % table, stmts)
            self.assertIn(pg._policy(table), stmts)


class PostgresBackendContract(PgDatabase, BackendContract, unittest.TestCase):
    """The P1 contract, as the owner role (grants and redaction are operator actions)."""

    def setUp(self):
        self.pg_setup()
        BackendContract.setUp(self)

    def make(self):
        return pg.PostgresProjectBackend(self.owner_dsn, "tenant-a", "p", create=True)

    def test_body_enc_stored(self):
        self.add(1, "e1")
        row = self.admin().execute("SELECT body_enc FROM projects.entries WHERE id = 'e1'").fetchone()
        self.assertEqual(row[0], "json-v1")

    def test_head_seq_lives_on_the_lock_row(self):
        self.add(1, "e1")
        self.add(2, "e2")
        row = self.admin().execute("SELECT head_seq FROM projects.projects WHERE tenant_id = 'tenant-a' "
                                   "AND name = 'p'").fetchone()
        self.assertEqual(row[0], 2)

    def test_redaction_bumps_redact_gen(self):
        self.add(1, "e1")
        self.be.source_put("s1", b"x")
        gen = lambda: self.admin().execute("SELECT redact_gen FROM projects.projects WHERE name = 'p'").fetchone()[0]
        self.assertEqual(gen(), 0)
        self.be.entry_set_body("e1", "{}")
        self.be.source_clear("s1")
        self.assertEqual(gen(), 2)

    def test_begin_on_an_unknown_project_refuses(self):
        be = pg.PostgresProjectBackend(self.owner_dsn, "tenant-a", "ghost")
        self.addCleanup(be.close)
        with self.assertRaises(LookupError):
            be.begin()
        self.assertFalse(be.in_transaction)
        self.assertEqual(be.projects(), ["p"])

    def test_projects_lists_this_tenant_only(self):
        self.owner(project="q")
        self.owner(tenant="tenant-b", project="z")
        self.assertEqual(self.be.projects(), ["p", "q"])


class AppRole(PgDatabase, unittest.TestCase):
    """relay_app, the login relay copies hold: it appends, and that is all it can do to a log."""

    def setUp(self):
        self.pg_setup()
        self.be = self.app()

    def test_append_path_works(self):
        be = self.be
        be.begin()
        be.insert_entry(1, "e1", "b", "post", "emp", None, "t", json.dumps({"x": 1}))
        be.source_put("e1", b"data")
        be.key_put("k", "payload", json.dumps({"ids": ["e1"]}))
        be.audit("t", "append", "{}")
        be.replace_state([("a", "1")])
        self.assertIsNone(be.meta_get("grants"))  # it reads meta; only the owner writes it (migration 3, #255)
        be.commit()
        self.assertEqual(be.head_seq(), 1)
        self.assertEqual(be.state_rows(), [("a", "1")])
        self.assertEqual(be.grants(), [])

    def refused(self, fn, *args):
        with self.assertRaises(pg.psycopg.errors.InsufficientPrivilege):
            fn(*args)

    def test_cannot_rewrite_or_erase(self):
        be = self.be
        be.insert_entry(1, "e1", "b", "post", "emp", None, "t", "{}")
        be.source_put("e1", b"data")
        be.key_put("k", "payload", "{}")
        self.refused(be.entry_set_body, "e1", '{"gone":true}')
        self.refused(be.source_clear, "e1")
        self.refused(be.key_set_payload, "k", "sha256:x")
        self.refused(be.grant_put, "emp", "write", "op", "t")
        self.refused(be.grant_del, "emp")
        self.refused(be._q, "DELETE FROM entries WHERE tenant_id = %s", ("tenant-a",))
        self.refused(be._q, "DELETE FROM projects WHERE tenant_id = %s", ("tenant-a",))
        self.refused(be._q, "UPDATE audit SET detail = 'x'")
        self.assertEqual(be.entry_raw("e1"), ("post", "{}"))
        self.assertEqual(be.source_get("e1"), b"data")

    def test_cannot_migrate(self):
        with self.assertRaises(pg.SchemaError):
            self.be.migrate()


class RowLevelSecurity(PgDatabase, unittest.TestCase):
    def setUp(self):
        self.pg_setup()
        a = self.app(tenant="tenant-a", project="p")
        a.insert_entry(1, "e1", "b", "post", "emp", None, "t", "{}")
        a.key_put("k", "pa", "{}")

    def test_other_tenant_sees_nothing_even_without_the_filter(self):
        b = self.app(tenant="tenant-b", project="p")
        self.assertEqual(b.entries(), [])
        self.assertEqual(b.head_seq(), 0)
        self.assertIsNone(b.key_get("k"))
        for table in pg.TABLES:
            n = b._one("SELECT count(*) FROM %s WHERE tenant_id = 'tenant-a'" % table)[0]
            self.assertEqual(n, 0, table)
        self.assertEqual(b._one("SELECT count(*) FROM projects")[0], 1)  # its own lock row only

    def test_no_tenant_set_sees_nothing(self):
        conn = pg.psycopg.connect(self.app_dsn, autocommit=True)
        self.addCleanup(conn.close)
        for table in pg.TABLES:
            self.assertEqual(conn.execute("SELECT count(*) FROM projects.%s" % table).fetchone()[0], 0, table)

    def test_cannot_write_into_another_tenant(self):
        b = self.app(tenant="tenant-b", project="p")
        with self.assertRaises(pg.psycopg.errors.InsufficientPrivilege):  # RLS WITH CHECK
            b._q("INSERT INTO audit (tenant_id, project, at, action, detail) VALUES ('tenant-a', 'p', 't', 'x', '')")


class OwnerHeldByRowLevelSecurity(PgDatabase, unittest.TestCase):
    """relay_owner owns the tables and runs redaction, grant and revoke. With FORCE ROW LEVEL SECURITY the tenant
    policy binds it too: an operator action in one tenant never reaches another tenant's rows."""

    def setUp(self):
        self.pg_setup()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.stores = {}
        for tenant in ("tenant-a", "tenant-b"):
            ps = ProjectStore(Path(self.temp.name) / tenant / "p" / "memory.sqlite3", "p",
                              backend=self.owner(tenant=tenant))
            self.addCleanup(ps.close)
            ps.grant("emp-x", "post", by="op")
            self.stores[tenant] = (ps, ps.append([post("same", "body")], author="emp-x"))

    def snapshot(self, ps):
        return ps.head_seq(), ps.entries(), [(g["employee"], g["mode"]) for g in ps.grants()]

    def test_owner_redact_grant_revoke_in_a_leave_b_untouched(self):
        a, a_out = self.stores["tenant-a"]
        b = self.stores["tenant-b"][0]
        before = self.snapshot(b)
        a.redact(a_out["ids"][0], reason="test", by="op")
        a.revoke("emp-x", by="op")
        a.grant("emp-y", "post", by="op")
        self.assertEqual(self.snapshot(b), before)
        self.assertEqual([g["employee"] for g in a.grants()], ["emp-y"])  # the actions did run in tenant-a

    def test_owner_statement_without_a_tenant_filter_reaches_its_tenant_only(self):
        own = self.owner(tenant="tenant-a")
        b = self.stores["tenant-b"][0]
        before = self.snapshot(b)
        own._q("UPDATE entries SET body = '{\"gone\": true}'")
        own._q("UPDATE grants SET mode = 'read'")
        self.assertEqual(self.snapshot(b), before)
        a = self.stores["tenant-a"][0]
        self.assertTrue(all(e["body"] == {"gone": True} for e in a.entries()))
        self.assertEqual({g["mode"] for g in a.grants()}, {"read"})

    def test_owner_with_no_tenant_set_sees_nothing(self):
        conn = pg.psycopg.connect(self.owner_dsn, autocommit=True)
        self.addCleanup(conn.close)
        for table in pg.TABLES:
            self.assertEqual(conn.execute("SELECT count(*) FROM projects.%s" % table).fetchone()[0], 0, table)


class ProjectLock(PgDatabase, unittest.TestCase):
    def setUp(self):
        self.pg_setup()

    def _second_begin(self, be):
        done = threading.Event()

        def run():
            be.begin()
            done.set()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t, done

    def test_writers_on_one_project_take_turns(self):
        first, second = self.app(), self.app()
        first.begin()
        first.insert_entry(1, "e1", "b", "post", "emp", None, "t", "{}")
        t, done = self._second_begin(second)
        self.assertFalse(done.wait(0.5), "the second writer did not wait for the project lock")
        first.commit()
        self.assertTrue(done.wait(10))
        t.join(10)
        self.assertEqual(second.head_seq(), 1)  # sees the first writer's head under the lock
        second.rollback()

    def test_other_projects_do_not_wait(self):
        first, other = self.app(project="p"), self.app(project="q")
        first.begin()
        t, done = self._second_begin(other)
        self.assertTrue(done.wait(5), "a different project waited for p's lock")
        t.join(5)
        other.rollback()
        first.rollback()


class RunFence(PgDatabase, unittest.TestCase):
    def setUp(self):
        self.pg_setup()
        admin = self.admin()
        for tenant, run, lease, ended in (("tenant-a", "run-live", "now() + interval '2 minutes'", "NULL"),
                                          ("tenant-a", "run-ended", "now() + interval '2 minutes'", "now()"),
                                          ("tenant-a", "run-stale", "now() - interval '1 second'", "NULL"),
                                          # tenant-b: the same run id ended, and a live run tenant-a lacks
                                          ("tenant-b", "run-live", "now() + interval '2 minutes'", "now()"),
                                          ("tenant-b", "run-b-only", "now() + interval '2 minutes'", "NULL")):
            admin.execute("INSERT INTO projects.runs_live (tenant_id, employee, run, host, started_at, lease_until, "
                          "ended_at) VALUES (%%s, 'emp', %%s, 'h', now(), %s, %s)" % (lease, ended), (tenant, run))
        self.be = self.app()

    def test_statuses(self):
        self.be.fence_open({"employee": "emp"})
        self.be.begin()
        self.assertEqual(self.be.fence_run_status("run-live"), "running")
        self.assertEqual(self.be.fence_run_status("run-ended"), "ended")
        self.assertEqual(self.be.fence_run_status("run-stale"), "expired")
        self.assertIsNone(self.be.fence_run_status("run-unknown"))
        self.be.rollback()
        self.be.fence_close()
        other = self.app(tenant="tenant-c")
        other.begin()
        self.assertIsNone(other.fence_run_status("run-live"))  # another tenant's run register is invisible
        other.rollback()

    def test_same_run_id_in_another_tenant_never_counts_as_running(self):
        a, b = self.be, self.app(tenant="tenant-b")
        a.begin()
        self.assertIsNone(a.fence_run_status("run-b-only"))  # live in tenant-b only: unknown here
        a.rollback()
        b.begin()
        self.assertEqual(b.fence_run_status("run-live"), "ended")  # tenant-a's live run of that id does not count
        self.assertEqual(b.fence_run_status("run-b-only"), "running")
        b.rollback()
        psa = projectservice._ServerProject(a, "p")
        psb = projectservice._ServerProject(b, "p")
        for ps, run in ((psa, "run-b-only"), (psb, "run-live")):
            with self.assertRaises(ProjectError) as cm:
                ps.append([post()], author="emp", run=run, fence={"employee": "emp"})
            self.assertEqual(cm.exception.code, "run_inactive")
            self.assertEqual(ps.head_seq(), 0)

    def test_fenced_append_refused_once_the_lease_is_gone(self):
        ps = projectservice._ServerProject(self.be, "p")  # the relay's store: no local export
        out = ps.append([post()], author="emp", run="run-live", fence={"employee": "emp"})
        self.assertEqual(out["seq_to"], 1)
        for run in ("run-ended", "run-stale", "run-unknown"):
            with self.assertRaises(ProjectError) as cm:
                ps.append([post()], author="emp", run=run, fence={"employee": "emp"})
            self.assertEqual(cm.exception.code, "run_inactive")
        self.assertEqual(ps.head_seq(), 1)


class AppRightsNarrowed(PgDatabase, unittest.TestCase):
    """Migration 3 (#255, P5c plan r0 GO): relay_app keeps exactly what the token routes write. On projects: SELECT,
    the FOR UPDATE lock, UPDATE of head_seq and state. On meta: SELECT. On audit: INSERT of an `append` row only.
    It may not make a project, write meta, bump redact_gen or write any other audit action."""

    def setUp(self):
        self.pg_setup()
        self.own = self.owner()          # the owner makes p (as the relay CLI does)
        self.be = self.app(create=False)

    def refused(self, fn, *args):
        with self.assertRaises(pg.psycopg.errors.InsufficientPrivilege):
            fn(*args)

    def rows(self, sql, args=()):
        return self.admin().execute(sql, args).fetchall()  # the cluster's superuser: not bound by RLS

    def test_cannot_make_a_project(self):
        with self.assertRaises(pg.psycopg.errors.InsufficientPrivilege):
            pg.PostgresProjectBackend(self.app_dsn, "tenant-a", "new", create=True)
        self.assertEqual(self.rows("SELECT name FROM projects.projects WHERE tenant_id = 'tenant-a' ORDER BY name"),
                         [("p",)])

    def test_cannot_write_meta(self):
        self.own.meta_put("grants", "on")
        self.refused(self.be.meta_put, "grants", "off")      # the #255 attack: turn grant checks off
        self.refused(self.be.meta_put, "export_through", "9")  # a new key too
        self.refused(self.be._q, "INSERT INTO meta (tenant_id, project, k, v) VALUES ('tenant-a', 'p', 'x', 'y')")
        self.assertEqual(self.be.meta_get("grants"), "on")
        self.assertEqual(self.rows("SELECT k, v FROM projects.meta ORDER BY k"), [("grants", "on")])

    def test_cannot_bump_redact_gen_or_other_columns(self):
        self.refused(self.be._bump_redact_gen)
        self.refused(self.be._q, "UPDATE projects SET created_at = now() WHERE tenant_id = %s", ("tenant-a",))
        self.refused(self.be._q, "UPDATE projects SET name = 'q' WHERE tenant_id = %s", ("tenant-a",))
        self.assertEqual(self.rows("SELECT name, redact_gen FROM projects.projects"), [("p", 0)])

    def test_audit_append_only(self):
        for action in ("grant", "revoke", "grants_on", "import", "warrant", "Append", ""):
            self.refused(self.be.audit, "t", action, "{}")
        self.be.audit("t", "append", "{}")
        self.assertEqual(self.rows("SELECT action FROM projects.audit"), [("append",)])

    def test_owner_keeps_its_rights(self):
        self.own.meta_put("grants", "on")
        self.own._bump_redact_gen()
        self.own.audit("t", "grant", "{}")
        self.assertEqual(self.rows("SELECT redact_gen FROM projects.projects"), [(1,)])

    def test_append_and_fold_end_to_end_as_relay_app(self):
        """Codex condition (a2): every write the token-route append path makes passes under the narrowed rights.
        A keyed append, a source, a fenced append, a replay and the fold: if that path ever writes another column
        or table, this test fails."""
        admin = self.admin()
        admin.execute("INSERT INTO projects.runs_live (tenant_id, employee, run, host, started_at, lease_until) "
                      "VALUES ('tenant-a', 'emp-a', 'run-1', 'h', now(), now() + interval '2 minutes')")
        ps = projectservice._ServerProject(self.be, "p")
        a = ps.append([post("one", "first")], author="emp-a", key="k1")
        again = ps.append([post("one", "first")], author="emp-a", key="k1")
        self.assertTrue(again.get("replayed"))
        src = ps.append([{"kind": "source", "body": {"title": "s", "medium": "note"}, "bytes": b"hello"}],
                        author="emp-a")
        fenced = ps.append([post("two", "second")], author="emp-a", run="run-1", fence={"employee": "emp-a"})
        self.assertEqual((a["seq_to"], src["seq_to"], fenced["seq_to"]), (1, 2, 3))
        self.assertEqual(ps.head_seq(), 3)
        self.assertEqual(ps.source_bytes(src["ids"][0]), b"hello")
        self.assertEqual(ps.state(), ps._fold(ps.entries()))
        stored = self.rows("SELECT head_seq, redact_gen, state IS NOT NULL FROM projects.projects")
        self.assertEqual(stored, [(3, 0, True)])
        self.assertEqual([r[0] for r in self.rows("SELECT action FROM projects.audit ORDER BY seq")],
                         ["append"] * 3)
        self.assertEqual(self.rows("SELECT count(*) FROM projects.meta"), [(0,)])


class Migration3Upgrade(PgDatabase, unittest.TestCase):
    """A database at version 2 (made by an engine before P5c) is refused until the owner migrates; then its rows
    are kept and relay_app is narrowed."""
    migrate = False

    def setUp(self):
        self.pg_setup()
        with mock.patch.object(pg, "MIGRATIONS", pg.MIGRATIONS[:2]):
            own = pg.PostgresProjectBackend(self.owner_dsn, "t-admin", "boot", migrating=True)
            try:
                self.assertEqual(own.migrate(), [1, 2])
            finally:
                own.close()
            v2app = pg.PostgresProjectBackend(self.app_dsn, "tenant-a", "p", create=True)  # v2 let the app make p
            try:
                projectservice._ServerProject(v2app, "p").append([post()], author="emp-a")
                v2app.meta_put("grants", "off")
            finally:
                v2app.close()

    def test_v2_refused_until_the_owner_migrates(self):
        for dsn in (self.app_dsn, self.owner_dsn):
            with self.assertRaises(pg.SchemaError) as cm:
                pg.PostgresProjectBackend(dsn, "tenant-a", "p")
            self.assertIn("version 2", str(cm.exception))
            self.assertIn("run `migrate` with the owner login", str(cm.exception))
        with self.assertRaises(pg.SchemaError):
            pg.PostgresRunRegister(self.app_dsn, "tenant-a")
        self.assertEqual(self.owner(create=False, migrating=True).migrate(), [3])
        app = self.app(create=False)
        ps = projectservice._ServerProject(app, "p")
        self.assertEqual(ps.head_seq(), 1)  # the v2 rows are kept
        self.assertEqual(ps.append([post("x", "y")], author="emp-a")["seq_to"], 2)
        with self.assertRaises(pg.psycopg.errors.InsufficientPrivilege):
            app.meta_put("grants", "off")


class Migrations(PgDatabase, unittest.TestCase):
    migrate = False

    def setUp(self):
        self.pg_setup()

    def test_unmigrated_database_refused_for_both_roles(self):
        for dsn in (self.app_dsn, self.owner_dsn):
            with self.assertRaises(pg.SchemaError) as cm:
                pg.PostgresProjectBackend(dsn, "tenant-a", "p")
            self.assertIn("run `migrate` with the owner login", str(cm.exception))  # Codex P5c condition 1

    def test_migrate_once_then_nothing(self):
        be = self.owner(create=False, migrating=True)
        self.assertEqual(be.schema_version(), 0)
        # 2: P4c, relay_app may not insert an operator:* entry; 3: #255, relay_app's rights narrowed (P5c)
        self.assertEqual(be.migrate(), [1, 2, 3])
        self.assertEqual(be.migrate(), [])
        self.assertEqual(be.schema_version(), 3)
        self.assertEqual(be.schema_version(), pg.MIGRATIONS[-1][0])
        self.app()  # opens

    def test_changed_or_newer_migration_refused(self):
        self.owner(create=False, migrating=True).migrate()
        admin = self.admin()
        admin.execute("UPDATE projects.schema_migrations SET sha256 = 'x' WHERE version = 1")
        with self.assertRaises(pg.SchemaError) as cm:
            pg.PostgresProjectBackend(self.app_dsn, "tenant-a", "p")
        self.assertIn("differs", str(cm.exception))
        admin.execute("UPDATE projects.schema_migrations SET sha256 = %s WHERE version = 1",
                      (pg.migration_sha(pg.MIGRATIONS[0][2]),))
        admin.execute("INSERT INTO projects.schema_migrations VALUES (99, 'future', 'y', now())")
        with self.assertRaises(pg.SchemaError) as cm:
            pg.PostgresProjectBackend(self.app_dsn, "tenant-a", "p")
        self.assertIn("does not know", str(cm.exception))


class ProjectStoreOnPostgres(PgDatabase, unittest.TestCase):
    """ProjectStore's rules on Postgres rows give what they give on SQLite."""

    def setUp(self):
        self.pg_setup()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def script(self, ps):
        out = []
        a = ps.append([post("one", "first")], author="emp-a", key="k1")
        out.append(("append", a["seq_from"], a["seq_to"]))
        again = ps.append([post("one", "first")], author="emp-a", key="k1")
        out.append(("replay", again.get("replayed"), again["ids"] == a["ids"]))
        with self.assertRaises(ProjectError) as cm:
            ps.append([post("one", "other")], author="emp-a", key="k1")
        out.append(("conflict", cm.exception.code))
        with self.assertRaises(ProjectError) as cm:
            ps.append([post()], author="emp-a", expected_seq=0)
        out.append(("stale", cm.exception.code))
        ps.grant("emp-b", "post", by="op")
        b = ps.append([post("two", "second"), post("three", "third")], author="emp-b")
        out.append(("append", b["seq_from"], b["seq_to"]))
        with self.assertRaises(ProjectError) as cm:
            ps.append([post()], author="emp-c")
        out.append(("no grant", cm.exception.code))
        ps.redact(b["ids"][0], reason="test", by="op")
        out.append(("grants", [(g["employee"], g["mode"]) for g in ps.grants()]))
        out.append(("head", ps.head_seq()))
        entries = ps.entries()
        out.append(("entries", [(e["seq"], e["kind"], e["author"]) for e in entries]))
        out.append(("redacted body", ps.entries()[2]["body"]))
        st = ps.state()
        out.append(("state matches fold", st == ps._fold(entries)))
        out.append(("stamp", ps.fold_stamp() == ps._fold_code))
        key_row = ps.backend.key_get("k1")
        out.append(("key kept", key_row[0].startswith("sha256:") or key_row[0].startswith("{")))
        return out

    def test_same_results_as_sqlite(self):
        lite = ProjectStore(Path(self.temp.name) / "lite" / "memory.sqlite3", "p")
        self.addCleanup(lite.close)
        pgs = ProjectStore(Path(self.temp.name) / "pg" / "memory.sqlite3", "p", backend=self.owner())
        self.addCleanup(pgs.close)
        self.assertEqual(self.script(pgs), self.script(lite))
        self.assertFalse((Path(self.temp.name) / "pg" / "memory.sqlite3").exists())  # no SQLite file made
        self.assertEqual((Path(self.temp.name) / "pg" / "log.jsonl").read_text(encoding="utf-8").count("\n"),
                         (Path(self.temp.name) / "lite" / "log.jsonl").read_text(encoding="utf-8").count("\n"))

    def test_app_role_appends_but_cannot_redact(self):
        pgs = projectservice._ServerProject(self.app(), "p")  # the relay's store (no local export, no meta write)
        a = pgs.append([post()], author="emp-a")
        with self.assertRaises(pg.psycopg.errors.InsufficientPrivilege):
            pgs.redact(a["ids"][0], reason="test", by="op")
        self.assertEqual(pgs.head_seq(), 1)  # the refused redaction left nothing behind
        self.assertFalse(pgs.backend.in_transaction)


if __name__ == "__main__":
    unittest.main()
