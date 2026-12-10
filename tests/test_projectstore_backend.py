"""Storage P1: project memory's rows live behind ProjectBackend; the engine opens projects through one opener.

Contract tests run on the single-box SQLite backend here; storage P2 runs the same class on Postgres.
"""

import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

from synthetics import capture
from synthetics.projects import ProjectError, ProjectStore
from synthetics.projectstore import ProjectBackend, SqliteProjectBackend
from synthetics.store import Store

ROOT = Path(__file__).resolve().parents[1]


class BackendContract:
    """Mixin: ``self.make()`` returns a fresh, empty backend."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.be = self.make()
        self.addCleanup(self.be.close)

    def add(self, seq, eid, kind="post", body=None, at=None):
        self.be.insert_entry(seq, eid, "batch-1", kind, "emp-a", "run-1", at or "2026-12-10T00:00:0%dZ" % seq,
                             json.dumps(body if body is not None else {"n": seq}))

    def test_is_a_project_backend(self):
        self.assertIsInstance(self.be, ProjectBackend)

    def test_entries_head_and_as_of(self):
        self.assertEqual(self.be.head_seq(), 0)
        self.assertEqual(self.be.entries(), [])
        self.assertIsNone(self.be.last_at())
        self.add(1, "e1")
        self.add(2, "e2", kind="lesson", at="2026-12-10T00:00:09Z")
        self.assertEqual(self.be.head_seq(), 2)
        rows = self.be.entries()
        self.assertEqual([r["id"] for r in rows], ["e1", "e2"])
        self.assertEqual(rows[1], {"seq": 2, "id": "e2", "batch": "batch-1", "kind": "lesson", "author": "emp-a",
                                   "run": "run-1", "at": "2026-12-10T00:00:09Z", "body": {"n": 2}})
        self.assertEqual([r["seq"] for r in self.be.entries(as_of=1)], [1])
        self.assertEqual(self.be.last_at(), "2026-12-10T00:00:09Z")
        self.assertEqual(self.be.entry_raw("e2"), ("lesson", json.dumps({"n": 2})))
        self.assertIsNone(self.be.entry_raw("nope"))

    def test_entry_set_body_and_redact_targets_in_seq_order(self):
        self.add(1, "e1")
        self.add(2, "r2", kind="redact", body={"target": "zz"})
        self.add(3, "r3", kind="redact", body={"target": "aa"})
        self.assertEqual(self.be.redact_targets(), ["zz", "aa"])
        self.be.entry_set_body("e1", '{"gone":true}')
        self.assertEqual(self.be.entry_raw("e1"), ("post", '{"gone":true}'))

    def test_source_bytes(self):
        self.assertIsNone(self.be.source_get("s1"))
        self.be.source_put("s1", "héllo".encode("utf-8"))
        self.assertEqual(self.be.source_get("s1"), "héllo".encode("utf-8"))
        self.assertIsInstance(self.be.source_get("s1"), bytes)
        self.be.source_clear("s1")
        self.assertEqual(self.be.source_get("s1"), b"")

    def test_keys(self):
        self.assertIsNone(self.be.key_get("k1"))
        self.be.key_put("k1", "payload-1", json.dumps({"ids": ["e1", "e2"]}))
        self.be.key_put("k2", "payload-2", json.dumps({"ids": ["e3"]}))
        self.assertEqual(self.be.key_get("k1"), ("payload-1", json.dumps({"ids": ["e1", "e2"]})))
        self.assertEqual(self.be.keys_naming("e2"), [("k1", "payload-1")])
        self.assertEqual(self.be.keys_naming("e"), [])  # a whole quoted id, never a prefix
        self.be.key_set_payload("k1", "sha256:x")
        self.assertEqual(self.be.key_get("k1")[0], "sha256:x")

    def test_state_meta_audit(self):
        self.assertEqual(self.be.state_rows(), [])
        self.be.replace_state([("a", "1"), ("b", "2")])
        self.be.replace_state([("c", "3")])
        self.assertEqual(self.be.state_rows(), [("c", "3")])
        self.assertIsNone(self.be.meta_get("grants"))
        self.be.meta_put("grants", "on")
        self.be.meta_put("grants", "on")
        self.assertEqual(self.be.meta_get("grants"), "on")
        self.be.audit("2026-12-10T00:00:00Z", "append", "{}")  # no read API: audit is write-only by design

    def test_grants(self):
        self.assertEqual(self.be.grants(), [])
        self.assertIsNone(self.be.grant_mode("b"))
        self.be.grant_put("b", "read", "op", "t1")
        self.be.grant_put("a", "write", "op", "t2")
        self.be.grant_put("b", "post", "op", "t3")  # replace
        self.assertEqual(self.be.grants(), [("a", "write", "op", "t2"), ("b", "post", "op", "t3")])
        self.assertEqual(self.be.grant_mode("b"), "post")
        self.assertTrue(self.be.grant_del("a"))
        self.assertFalse(self.be.grant_del("a"))
        self.assertEqual([g[0] for g in self.be.grants()], ["b"])

    def test_transactions(self):
        self.assertFalse(self.be.in_transaction)
        self.be.begin()
        self.assertTrue(self.be.in_transaction)
        self.add(1, "e1")
        self.be.rollback()
        self.assertFalse(self.be.in_transaction)
        self.assertEqual(self.be.head_seq(), 0)
        self.be.begin()
        self.add(1, "e1")
        self.be.commit()
        self.assertEqual(self.be.head_seq(), 1)


class SqliteBackendContract(BackendContract, unittest.TestCase):
    def make(self):
        return SqliteProjectBackend(Path(self.temp.name) / "p" / "memory.sqlite3")

    def test_fence_reads_the_attached_run_register(self):
        home = Path(self.temp.name) / "home.sqlite3"
        conn = sqlite3.connect(str(home))
        conn.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        conn.execute("INSERT INTO runs VALUES ('run-1', ?)", (json.dumps({"status": "running"}),))
        conn.execute("INSERT INTO runs VALUES ('run-2', ?)", (json.dumps({"status": "finished"}),))
        conn.commit()
        conn.close()
        self.be.fence_open(home)
        try:
            self.be.begin()
            self.assertEqual(self.be.fence_run_status("run-1"), "running")
            self.assertEqual(self.be.fence_run_status("run-2"), "finished")
            self.assertIsNone(self.be.fence_run_status("run-3"))
            self.be.rollback()
        finally:
            self.be.fence_close()
        names = [r[1] for r in self.be.conn.execute("PRAGMA database_list")]
        self.assertNotIn("emp", names)

    def test_existing_file_opens_unchanged(self):
        """A memory.sqlite3 written before the split (same schema) opens and reads as before."""
        path = Path(self.temp.name) / "old" / "memory.sqlite3"
        path.parent.mkdir()
        from synthetics.projectstore.sqlite import SCHEMA
        conn = sqlite3.connect(str(path))
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO entries VALUES (1,'e1','b','post','a',NULL,'t','{\"x\":1}')")
        conn.commit()
        conn.close()
        be = SqliteProjectBackend(path)
        self.addCleanup(be.close)
        self.assertEqual(be.entries()[0]["body"], {"x": 1})


class ProjectStoreUsesBackend(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def test_store_rows_go_through_the_backend(self):
        calls = []

        class Spy(SqliteProjectBackend):
            def insert_entry(self, *a):
                calls.append(("insert_entry", a[1]))
                return super().insert_entry(*a)

            def key_put(self, *a):
                calls.append(("key_put", a[0]))
                return super().key_put(*a)

        ps = ProjectStore(Path(self.temp.name) / "p" / "memory.sqlite3", "p")
        self.addCleanup(ps.close)
        ps.backend.close()
        ps.backend = Spy(ps.path)
        out = ps.append([{"kind": "post", "body": {"topic": "t", "body": "b"}}], author="emp-a", key="k1")
        self.assertEqual(calls, [("insert_entry", out["ids"][0]), ("key_put", "k1")])
        self.assertIs(ps.db, ps.backend.conn)
        again = ps.append([{"kind": "post", "body": {"topic": "t", "body": "b"}}], author="emp-a", key="k1")
        self.assertTrue(again["replayed"])
        self.assertEqual(len(calls), 2)

    def test_grant_mode_and_last_at(self):
        ps = ProjectStore(Path(self.temp.name) / "p" / "memory.sqlite3", "p")
        self.addCleanup(ps.close)
        self.assertIsNone(ps.last_at())
        self.assertIsNone(ps.grant_mode("emp-a"))
        ps.grant("emp-a", "post", by="op")
        self.assertEqual(ps.grant_mode("emp-a"), "post")
        out = ps.append([{"kind": "post", "body": {"topic": "t", "body": "b"}}], author="emp-a")
        self.assertEqual(ps.last_at(), ps.entries()[-1]["at"])
        self.assertEqual(out["seq_to"], 1)


class Opener(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "home")
        self.addCleanup(self.store.close)
        self.root = capture.projects_root(self.store)

    def test_must_exist_refuses_without_creating(self):
        with self.assertRaises(LookupError) as cm:
            capture.open_project(self.store, "ghost", must_exist=True)
        self.assertIn("unknown_project", str(cm.exception))
        self.assertFalse((self.root / "ghost").exists())
        self.assertFalse(capture.project_exists(self.store, "ghost"))

    def test_open_creates_and_lists(self):
        with capture.open_project(self.store, "beta") as ps:
            self.assertIsInstance(ps, ProjectStore)
            self.assertEqual(ps.path, self.root / "beta" / "memory.sqlite3")
        with capture.open_project(self.store, "alpha"):
            pass
        (self.root / "empty-dir").mkdir()
        (self.root / "company").mkdir()
        (self.root / "company" / "memory.sqlite3").write_bytes(b"")
        (self.root / "stray-file").write_text("x")
        self.assertTrue(capture.project_exists(self.store, "beta"))
        self.assertEqual(capture.project_names(self.store), ["alpha", "beta"])
        with capture.open_project(self.store, "beta", must_exist=True) as ps:
            self.assertEqual(ps.project, "beta")

    def test_no_projects_root(self):
        self.assertFalse(self.root.exists())
        self.assertEqual(capture.project_names(self.store), [])

    def test_reserved_name_refused(self):
        with self.assertRaises(ValueError):
            capture.open_project(self.store, "company")

    def test_project_tools_not_found(self):
        from synthetics import projecttools
        with self.assertRaises(ProjectError) as cm:
            projecttools._open(self.store, "ghost")
        self.assertEqual(cm.exception.code, "not_found")
        self.assertFalse((self.root / "ghost").exists())


class NoSqlOutsideTheBackend(unittest.TestCase):
    """The split holds only if new code keeps using it: these lines are what P3's remote mode depends on."""

    def read(self, name):
        return (ROOT / "synthetics" / name).read_text(encoding="utf-8")

    def test_projects_py_runs_no_sql(self):
        src = self.read("projects.py")
        self.assertNotIn(".execute(", src)
        self.assertNotIn("import sqlite3", src)

    def test_engine_opens_projects_only_through_the_opener(self):
        allowed = {"capture.py", "projects.py", "roster.py"}
        offenders = []
        for path in sorted((ROOT / "synthetics").glob("*.py")):
            if path.name in allowed:
                continue
            src = path.read_text(encoding="utf-8")
            for n, line in enumerate(src.splitlines(), 1):
                if re.search(r"\bProjectStore\(|project_path\(", line):
                    offenders.append("%s:%d" % (path.name, n))
        self.assertEqual(offenders, [])

    def test_no_raw_sql_on_an_opened_project(self):
        offenders = []
        for path in sorted((ROOT / "synthetics").glob("*.py")):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"\bps\.db\b", line):
                    offenders.append("%s:%d" % (path.name, n))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
