"""Storage P5b: back to a single box. `project pull P --from FILE` and `roster company pull --from FILE` load a bundle
into an empty local log on a root where no home is in company mode; the relay's `project export` / `company export`
(projectservice.export_project_bundle / export_company_bundle, owner login) write the server's log as such a bundle
(plan r0, ruling e1 A of Codex 12-11: needed for a rollback after real writes, before any live push).

Without Postgres: a host's own push bundle pulled into a fresh root gives the same log (entries, source bytes, grants
with their original by, keys, grants on) and a byte-equal log.jsonl; the pull refuses while any home on the root has
company.json, into a log that has entries, another project's bundle and a fold mismatch, and writes nothing then; it
works beside a pushed-* file (the rollback). The same for the company log.
With Postgres: push -> import -> server export -> pull of a fresh root gives a byte-equal log.jsonl (P0's PA2), a
redaction made on the server travels redacted, and the company log comes back with the same fold.
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

from synthetics import authority, capture, companypush, projectpush, projectservice, remoteproject, roster
from synthetics.cli import main
from synthetics.projects import ProjectError, ProjectStore
from synthetics.store import Store

from tests import test_company_project as tcp
from tests import test_project_push as tpp
from tests.pgcluster import PgDatabase

MARKER = tpp.MARKER


class Pull(tpp.Host):
    """Host A (self.home, with project p) pushes; host B (a fresh root) pulls."""

    def setUp(self):
        super().setUp()
        self.push_out()
        self.broot = Path(self.temp.name) / "broot"
        self.bhome = self.broot / "h"
        with Store(self.bhome) as s:
            self.b_id = s.initialize("Quill", "manager")["id"]
        os.chmod(self.bhome, 0o700)
        self.blocal = self.broot / "projects" / "p" / "memory.sqlite3"

    def pull(self, home=None, project="p", bundle=None):
        return projectpush.pull(home or self.bhome, project, bundle or self.out)

    def log_jsonl(self, path):
        with ProjectStore(path, "p") as ps:
            ps.export(rebuild=True)
            return ps.export_path.read_bytes()

    def nothing_made(self):
        self.assertFalse(self.blocal.exists())

    def test_a_pulled_log_equals_the_pushed_one(self):
        old = os.umask(0o022)
        try:
            res = json.loads(self.ok(self.cli("project", "pull", "p", "--from", str(self.out), home=self.bhome)))
        finally:
            os.umask(old)
        self.assertEqual(Path(res["path"]).resolve(), self.blocal.resolve())
        self.assertEqual(os.stat(self.blocal).st_mode & 0o777, 0o600)
        pulled_log = (self.blocal.parent / "log.jsonl").read_bytes()  # the pull itself rebuilt the exports
        self.assertTrue((self.blocal.parent / "view.md").is_file())
        with ProjectStore(self.local, "p") as a, ProjectStore(self.blocal, "p") as b:
            self.assertEqual(b.entries(), a.entries())
            self.assertEqual(b.state(), a.state())
            self.assertEqual(b.grants(), a.grants())
            self.assertTrue(b.grants_enforced())
            self.assertEqual(b.source_bytes(self.src), b"a kept source")
            self.assertEqual(b.source_bytes(self.gone_src), b"")
            self.assertEqual(b.backend.key_get("post-key-1"), a.backend.key_get("post-key-1"))
            rows = b.db.execute("SELECT action, detail FROM audit WHERE action='pull'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0][1])["bundle_sha256"],
                         hashlib.sha256(self.out.read_bytes()).hexdigest())
        self.assertEqual(pulled_log, self.log_jsonl(self.local))
        self.assertNotIn(MARKER.encode(), pulled_log)
        with Store(self.bhome) as s:
            self.assertEqual(capture.project_names(s), ["p"])

    def test_any_home_in_company_mode_refuses(self):
        other = self.broot / "other"
        with Store(other) as s:
            oid = s.initialize("Rowan", "maintainer")["id"]
        os.chmod(other, 0o700)
        tcp.make_company(other)
        with self.assertRaises(ProjectError) as cm:
            self.pull()
        self.assertEqual(cm.exception.code, "company_mode_on")
        self.assertIn(oid, str(cm.exception))
        self.nothing_made()

    def test_this_home_in_company_mode_refuses(self):
        tcp.make_company(self.bhome)
        with self.assertRaises(ProjectError) as cm:
            self.pull()
        self.assertEqual(cm.exception.code, "company_mode_on")
        self.nothing_made()

    def test_a_log_with_entries_refuses(self):
        with ProjectStore(self.blocal, "p") as ps:
            ps.append([{"kind": "post", "body": {"topic": "mine", "body": "mine"}}], author=self.b_id)
        before = tpp.sha(self.blocal)
        with self.assertRaises(ProjectError) as cm:
            self.pull()
        self.assertEqual(cm.exception.code, "not_empty")
        self.assertEqual(tpp.sha(self.blocal), before)

    def test_an_unreadable_log_file_refuses(self):
        self.blocal.parent.mkdir(parents=True)
        self.blocal.write_bytes(b"not a database " * 100)
        with self.assertRaises(ProjectError) as cm:
            self.pull()
        self.assertEqual(cm.exception.code, "local_unreadable")
        self.assertEqual(self.blocal.read_bytes(), b"not a database " * 100)

    def test_an_empty_log_file_is_filled(self):
        ProjectStore(self.blocal, "p").close()
        self.pull()
        with ProjectStore(self.blocal, "p") as b:
            self.assertEqual(b.head_seq(), projectpush.read_bundle(self.out)["header"]["head"])

    def test_another_projects_bundle_refuses(self):
        with self.assertRaises(ProjectError) as cm:
            self.pull(project="q")
        self.assertEqual(cm.exception.code, "bad_bundle")
        self.assertFalse((self.broot / "projects" / "q").exists())

    def test_a_fold_mismatch_writes_nothing(self):
        with mock.patch.object(companypush, "_fold_sha", side_effect=lambda st, e: "0" * 64):
            with self.assertRaises(ProjectError) as cm:
                self.pull()
        self.assertEqual(cm.exception.code, "fold_mismatch")
        with ProjectStore(self.blocal, "p") as b:  # the transaction rolled back: an empty file at most
            self.assertEqual(b.head_seq(), 0)
            self.assertEqual(b.grants(), [])

    def test_the_rollback_beside_a_pushed_file(self):
        """The late rollback on host A itself: the log was pushed (renamed aside); pulling it back makes it open."""
        aside = self.local.with_name("memory.sqlite3.pushed-9-20261211T000000Z")
        self.local.rename(aside)
        for side in ("-wal", "-shm"):
            p = self.local.with_name(self.local.name + side)
            if p.exists():
                p.rename(aside.with_name(aside.name + side))
        with Store(self.home) as s:
            with self.assertRaises(ProjectError):
                capture.open_project(s, "p")
        self.pull(home=self.home)
        with Store(self.home) as s:
            with capture.open_project(s, "p", must_exist=True) as ps:
                self.assertEqual(ps.head_seq(), projectpush.read_bundle(self.out)["header"]["head"])
        self.assertTrue(aside.exists())

    def test_owner_only(self):
        self.assertIn("project pull", authority.OWNER_ONLY)
        with mock.patch.object(authority, "owner_only", side_effect=authority.AuthorityError("owner_only", "x")):
            code, out, err = self.cli("project", "pull", "p", "--from", str(self.out), home=self.bhome)
        self.assertNotEqual(code, 0)
        self.nothing_made()


class CompanyPull(tpp.Host):
    def setUp(self):
        super().setUp()
        self.clocal = roster.company_path(self.root)
        with roster.CompanyStore(self.clocal) as cs:
            cs.append([{"kind": "person", "body": {"id": "david", "name": "David", "kind": "human",
                                                   "source": "test", "certainty": "stated"}},
                       {"kind": "person", "body": {"id": self.me, "name": "Vesper", "kind": "employee",
                                                   "source": "test", "certainty": "stated"}}],
                      author="operator:test", operator=True)
            cs.grant(self.me, "write", by="david")
        self.cout = Path(self.temp.name) / "out" / "company.bundle"
        companypush.export_bundle(self.root, self.cout)
        self.broot = Path(self.temp.name) / "broot"
        self.bhome = self.broot / "h"
        with Store(self.bhome) as s:
            s.initialize("Quill", "manager")
        os.chmod(self.bhome, 0o700)

    def test_a_pulled_company_log_equals_the_pushed_one(self):
        old = os.umask(0o022)
        try:
            res = json.loads(self.ok(self.cli("roster", "company", "pull", "--from", str(self.cout),
                                              home=self.bhome)))
        finally:
            os.umask(old)
        path = roster.company_path(self.broot)
        self.assertEqual(Path(res["path"]).resolve(), path.resolve())
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(roster.company_state_for_home(self.bhome), roster.company_state_for_home(self.home))
        with roster.CompanyStore(path) as b, roster.CompanyStore(self.clocal) as a:
            self.assertEqual(b.entries(), a.entries())
            self.assertEqual(b.grants(), a.grants())
        self.assertTrue((path.parent / "people" / "david.md").exists())

    def test_company_mode_refuses(self):
        tcp.make_company(self.bhome)
        with self.assertRaises(ProjectError) as cm:
            companypush.pull(self.bhome, self.cout)
        self.assertEqual(cm.exception.code, "company_mode_on")
        self.assertFalse(roster.company_path(self.broot).exists())

    def test_a_log_with_entries_refuses(self):
        with self.assertRaises(ProjectError) as cm:
            companypush.pull(self.home, self.cout)
        self.assertEqual(cm.exception.code, "not_empty")

    def test_the_rollback_beside_a_pushed_file(self):
        before = roster.company_state_for_home(self.home)
        aside = self.clocal.with_name("memory.sqlite3.pushed-2-20261211T000000Z")
        self.clocal.rename(aside)
        for side in ("-wal", "-shm"):
            p = self.clocal.with_name(self.clocal.name + side)
            if p.exists():
                p.rename(aside.with_name(aside.name + side))
        with self.assertRaises(ProjectError):
            roster.company_state_for_home(self.home)
        code, out, err = self.cli("roster", "company", "pull", "--from", str(self.cout))
        self.assertEqual(code, 0, err + out)
        self.assertEqual(roster.company_state_for_home(self.home), before)
        self.assertTrue(aside.exists())

    def test_owner_only(self):
        self.assertIn("company pull", authority.OWNER_ONLY)
        with mock.patch.object(authority, "owner_only", side_effect=authority.AuthorityError("owner_only", "x")):
            code, out, err = self.cli("roster", "company", "pull", "--from", str(self.cout), home=self.bhome)
        self.assertNotEqual(code, 0)
        self.assertFalse(roster.company_path(self.broot).exists())


# ---- with Postgres ----------------------------------------------------------------------------------------------
class ServerExport(tpp.OnServer):
    def setUp(self):
        super().setUp()
        self.broot = Path(self.temp.name) / "broot"
        self.bhome = self.broot / "h"
        with Store(self.bhome) as s:
            s.initialize("Quill", "manager")
        os.chmod(self.bhome, 0o700)
        self.sout = Path(self.temp.name) / "out" / "server.bundle"

    def test_push_import_export_pull_gives_the_same_log(self):
        """P0 PA2: the log that comes back is the log that went."""
        self.push_out()
        self.imp()
        res = projectservice.export_project_bundle(self.sp, self.sout)
        self.assertEqual(os.stat(self.sout).st_mode & 0o777, 0o600)
        pushed, back = projectpush.read_bundle(self.out), projectpush.read_bundle(self.sout)
        self.assertEqual(back["header"]["fold_sha256"], pushed["header"]["fold_sha256"])
        self.assertEqual(back["entries"], pushed["entries"])
        self.assertEqual(back["grants"], pushed["grants"])
        self.assertEqual(back["keys"], pushed["keys"])
        self.assertTrue(back["header"]["grants_enforced"])
        self.assertEqual(res["bundle_sha256"], back["sha256"])
        projectpush.pull(self.bhome, "p", self.sout)
        blocal = self.broot / "projects" / "p" / "memory.sqlite3"
        self.assertEqual(self.log_jsonl(blocal), self.log_jsonl(self.local))
        self.assertEqual(self.sp.head_seq(), back["header"]["head"])  # the export wrote nothing on the server

    def log_jsonl(self, path):
        with ProjectStore(path, "p") as ps:
            ps.export(rebuild=True)
            return ps.export_path.read_bytes()

    def test_a_server_redaction_travels_redacted(self):
        with self.ps() as ps:
            sid = ps.append([{"kind": "source", "body": {"origin": {"role": "human"}}, "bytes": "late " + MARKER}],
                            author="operator:op", operator=True)["ids"][0]
        self.push_out()
        self.assertIn(MARKER.encode(), self.local.read_bytes())  # redacted on the server only: the local file keeps it
        self.imp()
        self.sp.redact(sid, reason="test", by="david")
        projectservice.export_project_bundle(self.sp, self.sout)
        self.assertNotIn(MARKER.encode(), self.sout.read_bytes())
        back = projectpush.read_bundle(self.sout)
        self.assertEqual([e for e in back["entries"] if e["id"] == sid][0]["bytes"], b"")

    def test_an_empty_project_has_nothing_to_export(self):
        empty = projectservice._ServerProject(self.owner(project="q"), "q")
        with self.assertRaises(ProjectError) as cm:
            projectservice.export_project_bundle(empty, self.sout)
        self.assertEqual(cm.exception.code, "nothing_to_export")
        self.assertFalse(self.sout.exists())

    def test_never_over_a_file(self):
        self.push_out()
        self.imp()
        self.sout.write_text("keep")
        with self.assertRaises(ProjectError) as cm:
            projectservice.export_project_bundle(self.sp, self.sout)
        self.assertEqual(cm.exception.code, "bundle_exists")
        self.assertEqual(self.sout.read_text(), "keep")


class CompanyServerExport(PgDatabase, CompanyPull):
    def setUp(self):
        CompanyPull.setUp(self)
        self.pg_setup()
        self.co = projectservice.open_company(self.owner_dsn, "tenant-a", create=True)
        self.addCleanup(self.co.close)

    def test_import_export_pull_gives_the_same_company_log(self):
        projectservice.import_bundle(self.co, self.cout, by="david")
        sout = Path(self.temp.name) / "out" / "server-company.bundle"
        projectservice.export_company_bundle(self.co, sout)
        back = companypush.read_bundle(sout)
        pushed = companypush.read_bundle(self.cout)
        self.assertEqual(back["header"]["fold_sha256"], pushed["header"]["fold_sha256"])
        self.assertEqual(back["entries"], pushed["entries"])
        self.assertEqual(back["grants"], pushed["grants"])
        companypush.pull(self.bhome, sout)
        self.assertEqual(roster.company_state_for_home(self.bhome), roster.company_state_for_home(self.home))

    def test_an_empty_company_log_has_nothing_to_export(self):
        sout = Path(self.temp.name) / "out" / "server-company.bundle"
        with self.assertRaises(ProjectError) as cm:
            projectservice.export_company_bundle(self.co, sout)
        self.assertEqual(cm.exception.code, "nothing_to_export")


if __name__ == "__main__":
    unittest.main()
