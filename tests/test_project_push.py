"""Storage P5a: `project push P` carries a host's project log to the company server (plan r0, rulings e1-e5 and
conditions 1-3 of Codex 12-11).

Without Postgres: step 1 (--out) reads the project file read-only and writes a 0600 bundle (never over a file, never
in a git work tree): entries (source bytes as base64), grants with their original by, keys, and a header; the
bundle never carries the text of a redacted source, post or key payload, even from a file whose rows were left
unredacted (condition 1: checked on the bundle FILE's bytes); a WAL-mode file is read without writing it (condition
2); --all writes one bundle per project. read_bundle refuses any header/body mismatch and any carried redacted text.
Step 3 (--confirm) refuses outside company mode, for another project's bundle, while another home lacks company.json,
when the local log moved, when the server's head differs and when the mirror's fold differs, and renames nothing
then. Company mode is refused while any project log holds entries (b7 widened, condition 3: each project and its
exact commands named), and `roster company push --confirm` refuses while a project is unpushed. After the rename a
home without company.json refuses the project rather than reading it empty or starting a second log (g2).
With Postgres: step 2 (projectservice.import_project_bundle) loads the bundle in one transaction with one audit row,
and the three steps end with the host in company mode reading the same project state from the server.
"""

import base64
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import unittest
from pathlib import Path
from unittest import mock
from urllib import parse as urlparse

from synthetics import authority, capture, companypush, projectpush, projectservice, remoteproject, roster
from synthetics.cli import main
from synthetics.projects import ProjectError, ProjectStore, _canon
from synthetics.store import Store

from tests import test_company_project as tcp, test_company_push as tcpush
from tests.pgcluster import PgDatabase

TOKEN = tcp.TOKEN
MARKER = "P5A-SECRET-MARKER-91c4"


def sha(path):
    p = Path(path)
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


class Host(tcp.Home):
    """A single-box host with project p: a post, a source, a redacted source, a redacted post whose idempotency key
    holds its text, and a write grant (grants on)."""

    def setUp(self):
        super().setUp()
        self.root = self.home.parent
        self.local = self.root / "projects" / "p" / "memory.sqlite3"
        with self.ps() as ps:
            ps.grant(self.me, "write", by="david")
            ps.append([{"kind": "post", "body": {"topic": "hello", "body": "kept text"}}], author=self.me)
            self.src = ps.append([{"kind": "source", "body": {"origin": {"role": "human"}},
                                   "bytes": "a kept source"}], author="operator:op", operator=True)["ids"][0]
            self.gone_src = ps.append([{"kind": "source", "body": {"origin": {"role": "human"}},
                                        "bytes": "source " + MARKER}], author="operator:op", operator=True)["ids"][0]
            self.gone_post = ps.append([{"kind": "post", "body": {"topic": "t " + MARKER, "body": "b " + MARKER}}],
                                       author=self.me, key="post-key-1")["ids"][0]
            ps.redact(self.gone_src, reason="test", by="david")
            ps.redact(self.gone_post, reason="test", by="david")
        self.out = Path(self.temp.name) / "out" / "p.bundle"
        self.out.parent.mkdir()

    def ps(self, name="p"):
        return ProjectStore(self.root / "projects" / name / "memory.sqlite3", name)

    def cli(self, *argv, home=None):
        environ = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(["--home", str(home or self.home), *argv])
        return code, out.getvalue(), err.getvalue()

    def ok(self, result):
        code, out, err = result
        self.assertEqual(code, 0, err + out)
        return out

    def push_out(self, out=None, project="p"):
        return projectpush.export_bundle(self.root, project, out or self.out)

    def local_entries(self):
        with self.ps() as ps:
            return ps.entries()

    def rows_with_bytes(self):
        with self.ps() as ps:
            out = []
            for e in ps.entries():
                if e["kind"] == "source":
                    e = dict(e, bytes=ps.source_bytes(e["id"]).decode("utf-8"))
                out.append(e)
            return out

    def files(self):
        """sha of the main file and of the -wal. An empty -wal reads as absent: any WAL reader (sqlro.connect_ro's
        fallback included) may create the empty side files; one with data is never written by the export."""
        out = {n: sha(self.local.with_name(self.local.name + n)) for n in ("", "-wal")}
        if out["-wal"] == hashlib.sha256(b"").hexdigest():
            out["-wal"] = None
        return out


# ---- without Postgres -------------------------------------------------------------------------------------------
class Export(Host):
    def test_the_bundle(self):
        before = self.files()
        entries = self.local_entries()
        old = os.umask(0o022)
        try:
            res = json.loads(self.ok(self.cli("project", "push", "p", "--out", str(self.out))))
        finally:
            os.umask(old)
        self.assertEqual(os.stat(self.out).st_mode & 0o777, 0o600)
        data = self.out.read_bytes()
        self.assertEqual(res["bundle_sha256"], hashlib.sha256(data).hexdigest())
        b = projectpush.read_bundle(self.out)
        h = b["header"]
        self.assertEqual((h["format"], h["project"]), ("synthetics-project-bundle/1", "p"))
        self.assertEqual(h["head"], entries[-1]["seq"])
        self.assertEqual(h["counts"], {"entries": len(entries), "grants": 1, "keys": len(b["keys"])})
        self.assertIn("post-key-1", [k["key"] for k in b["keys"]])
        self.assertEqual(h["fold_sha256"], projectpush.fold_sha256(entries))
        self.assertTrue(h["grants_enforced"])
        self.assertEqual(h["reapplied_redactions"], [])
        self.assertEqual(b["grants"], [{"employee": self.me, "mode": "write", "by": "david",
                                        "at": b["grants"][0]["at"]}])  # e3: the original by travels
        self.assertEqual([e["seq"] for e in b["entries"]], list(range(1, h["head"] + 1)))
        src = [e for e in b["entries"] if e["id"] == self.src][0]
        self.assertEqual(src["bytes"], b"a kept source")
        with self.ps() as ps:
            self.assertEqual(h["local_audit"]["count"], ps.db.execute("SELECT count(*) FROM audit").fetchone()[0])
        self.assertEqual(self.files(), before)  # nothing local changed
        self.assertIn("relay project import TENANT p", res["next"])
        self.assertIn("project push p --confirm", res["next"])

    def test_redacted_text_is_absent_from_the_bundle_file(self):
        self.push_out()
        data = self.out.read_bytes()
        for needle in (MARKER, base64.b64encode(("source " + MARKER).encode()).decode(), "b " + MARKER):
            self.assertNotIn(needle.encode(), data)
        b = projectpush.read_bundle(self.out)
        gone = [e for e in b["entries"] if e["id"] == self.gone_src][0]
        self.assertEqual(gone["bytes"], b"")
        post = [e for e in b["entries"] if e["id"] == self.gone_post][0]
        self.assertTrue(post["body"]["redacted"])
        key = [k for k in b["keys"] if k["key"] == "post-key-1"][0]
        self.assertTrue(key["payload"].startswith("sha256:"))

    def test_an_old_unredacted_file_is_still_carried_redacted(self):
        """A file whose redaction predates B2/B5 (rows left with their text): the bundle applies the tombstones
        itself, in memory, and lists them; the live file is not written."""
        conn = sqlite3.connect(str(self.local))
        with self.ps() as ps:
            post_body = _canon({"topic": "t " + MARKER, "body": "b " + MARKER})
            key_payload = json.dumps([{"kind": "post", "body": {"topic": "t " + MARKER}}])
        conn.execute("UPDATE source_bytes SET bytes=? WHERE id=?", (("source " + MARKER).encode(), self.gone_src))
        conn.execute("UPDATE entries SET body=? WHERE id=?", (post_body, self.gone_post))
        conn.execute("UPDATE keys SET payload=? WHERE key='post-key-1'", (key_payload,))
        conn.commit()
        conn.close()
        before = self.files()
        res = self.push_out()
        self.assertNotIn(MARKER.encode(), self.out.read_bytes())
        self.assertEqual(sorted(res["reapplied_redactions"]), sorted([self.gone_src, self.gone_post]))
        self.assertEqual(projectpush.read_bundle(self.out)["header"]["reapplied_redactions"],
                         res["reapplied_redactions"])
        self.assertEqual(self.files(), before)  # the live file keeps its (old) rows: export never writes it
        self.assertIn(MARKER.encode(), self.local.read_bytes())

    def test_a_wal_mode_file_is_read_without_writing(self):
        """Condition 2: a WAL-mode project with entries only in its -wal (a writer holding it open, no
        checkpoint). The bundle sees them; the main file and the -wal are byte-identical afterwards."""
        holder = self.ps()
        self.addCleanup(holder.close)
        holder.db.execute("PRAGMA wal_autocheckpoint=0")
        holder.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        holder.append([{"kind": "post", "body": {"topic": "wal only", "body": "in the wal"}}], author=self.me)
        wal = self.local.with_name(self.local.name + "-wal")
        if not (wal.exists() and wal.stat().st_size):
            self.skipTest("this SQLite build left no WAL")
        self.assertEqual(holder.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        before = self.files()
        head = holder.head_seq()
        self.push_out()
        b = projectpush.read_bundle(self.out)
        self.assertEqual(b["header"]["head"], head)
        self.assertEqual(b["entries"][-1]["body"]["topic"], "wal only")
        self.assertEqual(self.files(), before)

    def test_source_bytes_round_trip_exactly(self):
        with self.ps() as ps:
            ps.db.execute("UPDATE source_bytes SET bytes=? WHERE id=?", (b"\x00\xff\xfe raw", self.src))
        self.push_out()
        src = [e for e in projectpush.read_bundle(self.out)["entries"] if e["id"] == self.src][0]
        self.assertEqual(src["bytes"], b"\x00\xff\xfe raw")

    def test_never_in_a_git_work_tree(self):
        repo = Path(self.temp.name) / "repo"
        (repo / ".git").mkdir(parents=True)
        with self.assertRaises(ProjectError) as cm:
            self.push_out(repo / "sub" / "p.bundle")
        self.assertEqual(cm.exception.code, "bundle_in_git")

    def test_never_over_a_file(self):
        self.out.write_text("keep me")
        with self.assertRaises(ProjectError) as cm:
            self.push_out()
        self.assertEqual(cm.exception.code, "bundle_exists")
        self.assertEqual(self.out.read_text(), "keep me")

    def test_nothing_to_push(self):
        for name in ("q", "empty"):
            if name == "empty":
                self.ps("empty").close()  # a file with no entries
            with self.assertRaises(ProjectError) as cm:
                self.push_out(project=name)
            self.assertEqual(cm.exception.code, "nothing_to_push")
            self.assertFalse(self.out.exists())
        self.assertFalse((self.root / "projects" / "q").exists())

    def test_not_a_project_name(self):
        for name in ("company", "../p", "P"):
            with self.assertRaises(ProjectError) as cm:
                self.push_out(project=name)
            self.assertEqual(cm.exception.code, "bad_project")

    def test_owner_only(self):
        self.assertIn("project push", authority.OWNER_ONLY)
        code, out, err = self.cli("project", "push", "p", "--out", str(self.out))
        self.assertEqual(code, 0, err)
        with mock.patch.object(authority, "owner_only", side_effect=authority.AuthorityError("owner_only", "x")):
            code, out, err = self.cli("project", "push", "p", "--out", str(self.out.with_name("2.bundle")))
        self.assertNotEqual(code, 0)
        self.assertFalse(self.out.with_name("2.bundle").exists())

    def test_exactly_one_step(self):
        for argv in (["p"], ["p", "--out", "a", "--confirm", "b"], ["--out", "x"], ["--all", "p", "--out", "d"],
                     ["--all", "--confirm", "x"]):
            code, out, err = self.cli("project", "push", *argv)
            self.assertNotEqual(code, 0, argv)

    def test_all_writes_one_bundle_per_project(self):
        with self.ps("q") as ps:
            ps.append([{"kind": "post", "body": {"topic": "q", "body": "q"}}], author=self.me)
        self.ps("empty").close()
        d = Path(self.temp.name) / "bundles"
        res = json.loads(self.ok(self.cli("project", "push", "--all", "--out", str(d))))
        self.assertEqual(os.stat(d).st_mode & 0o777, 0o700)
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["p.bundle", "q.bundle"])
        self.assertEqual([x["project"] for x in res["bundles"]], ["p", "q"])
        for x in res["bundles"]:
            self.assertEqual(projectpush.read_bundle(x["bundle"])["header"]["project"], x["project"])
        code, out, err = self.cli("project", "push", "--all", "--out", str(d))  # never over an existing dir
        self.assertNotEqual(code, 0)


class ReadBundle(Host):
    def setUp(self):
        super().setUp()
        self.push_out()
        self.lines = self.out.read_bytes().split(b"\n")

    def write(self, lines):
        bad = self.out.with_name("bad.bundle")
        bad.write_bytes(b"\n".join(lines))
        return bad

    def refused(self, path, text=None):
        with self.assertRaises(ProjectError) as cm:
            projectpush.read_bundle(path)
        self.assertEqual(cm.exception.code, "bad_bundle")
        if text:
            self.assertIn(text, str(cm.exception))
        return str(cm.exception)

    def header(self):
        return json.loads(self.lines[0])

    def rebuilt(self, change):
        """Body lines changed by ``change`` (on the parsed lines), with the header's body sha and fold recomputed."""
        body = [json.loads(x) for x in self.lines[1:] if x.strip()]
        change(body)
        h = self.header()
        entries = []
        for x in body:
            if x["t"] == "entry":
                entries.append({k: v for k, v in x.items() if k not in ("t", "bytes_b64")})
        h["fold_sha256"] = projectpush.fold_sha256(entries)
        raw = [_canon(x).encode() for x in body] + [b""]
        h["body_sha256"] = hashlib.sha256(b"\n".join(raw)).hexdigest()
        return self.write([_canon(h).encode()] + raw)

    def test_a_good_bundle_reads(self):
        b = projectpush.read_bundle(self.out)
        self.assertEqual(b["sha256"], hashlib.sha256(self.out.read_bytes()).hexdigest())
        self.assertEqual(projectpush.read_bundle(self.rebuilt(lambda body: None))["header"]["head"],
                         b["header"]["head"])

    def test_body_changed(self):
        lines = list(self.lines)
        lines[1] = lines[1].replace(b"hello", b"hellp")
        self.refused(self.write(lines), "body_sha256")

    def test_counts_differ(self):
        h = self.header()
        h["counts"]["keys"] += 1
        self.refused(self.write([_canon(h).encode()] + self.lines[1:]), "counts")

    def test_fold_differs(self):
        h = self.header()
        h["fold_sha256"] = "0" * 64
        self.refused(self.write([_canon(h).encode()] + self.lines[1:]), "fold")

    def test_head_differs(self):
        h = self.header()
        h["head"] += 1
        self.refused(self.write([_canon(h).encode()] + self.lines[1:]), "seq")

    def test_seqs_out_of_order(self):
        def swap(body):
            body[0], body[1] = body[1], body[0]
        self.refused(self.rebuilt(swap), "seq")

    def test_unknown_line(self):
        self.refused(self.rebuilt(lambda body: body.append({"t": "other"})), "unknown line")

    def test_a_company_bundle_is_not_a_project_bundle(self):
        h = self.header()
        h["format"] = companypush.FORMAT
        self.refused(self.write([_canon(h).encode()] + self.lines[1:]), "not a synthetics-project-bundle/1")

    def test_bad_base64(self):
        def bad(body):
            [x for x in body if x.get("id") == self.src][0]["bytes_b64"] = "not base64!"
        self.refused(self.rebuilt(bad), "bytes_b64")

    def test_carried_bytes_of_a_redacted_source_are_refused(self):
        def carry(body):
            [x for x in body if x.get("id") == self.gone_src][0]["bytes_b64"] = base64.b64encode(b"x").decode()
        self.refused(self.rebuilt(carry), self.gone_src)

    def test_carried_text_of_a_redacted_post_is_refused(self):
        def carry(body):
            x = [x for x in body if x.get("id") == self.gone_post][0]
            x["body"] = {"topic": "t", "body": "b"}
        self.refused(self.rebuilt(carry), self.gone_post)

    def test_a_carried_key_payload_naming_a_redacted_entry_is_refused(self):
        def carry(body):
            [x for x in body if x.get("key") == "post-key-1"][0]["payload"] = "[\"text\"]"
        self.refused(self.rebuilt(carry), "post-key-1")


def listing(heads):
    return {"projects": sorted(heads), "heads": {n: {"head_seq": h, "redact_gen": 0, "last_at": None}
                                                 for n, h in heads.items()}}


class Server:
    """A fake company server for project p: the list route and a paged entries route (after=)."""

    def __init__(self, head, rows):
        self.head, self.rows, self.calls = head, rows, []

    def __call__(self, method, url, headers, data, timeout):
        parts = urlparse.urlsplit(url)
        q = dict(urlparse.parse_qsl(parts.query))
        self.calls.append((method, parts.path))
        if parts.path == "/v1/project":
            return 200, json.dumps(listing({"p": self.head})).encode()
        if parts.path == "/v1/project/p/entries":
            after = int(q.get("after") or 0)
            return 200, json.dumps({"entries": [r for r in self.rows if r["seq"] > after],
                                    "head_seq": self.head}).encode()
        return 404, json.dumps({"error": "unknown_route"}).encode()


class Confirm(Host):
    """Step 3's guards: nothing is renamed unless every check holds."""

    def setUp(self):
        super().setUp()
        self.push_out()
        self.rows = self.rows_with_bytes()
        self.head = self.rows[-1]["seq"]

    def confirm(self, server, project="p", bundle=None):
        return projectpush.confirm(self.home, project, bundle or self.out, transport=server)

    def kept(self):
        self.assertTrue(self.local.is_file())
        self.assertEqual(list(self.local.parent.glob("memory.sqlite3.pushed-*")), [])

    def refused(self, code, server=None, **kw):
        server = server or Server(self.head, self.rows)
        with self.assertRaises(ProjectError) as cm:
            self.confirm(server, **kw)
        self.assertEqual(cm.exception.code, code)
        self.kept()
        return server, str(cm.exception)

    def test_needs_company_mode(self):
        server, _ = self.refused("not_company_mode")
        self.assertEqual(server.calls, [])

    def test_another_projects_bundle(self):
        tcp.make_company(self.home)
        with self.ps("q") as ps:
            ps.append([{"kind": "post", "body": {"topic": "q", "body": "q"}}], author=self.me)
        self.refused("bad_bundle", project="q")

    def test_another_home_without_company_json(self):
        tcp.make_company(self.home)
        with Store(self.root / "b") as s:
            b_id = s.initialize("Rowan", "maintainer")["id"]
        server, text = self.refused("homes_not_ready")
        self.assertIn(b_id, text)
        self.assertEqual(server.calls, [])

    def test_local_moved(self):
        tcp.make_company(self.home)
        with self.ps() as ps:
            ps.append([{"kind": "post", "body": {"topic": "late", "body": "late"}}], author=self.me)
        server, _ = self.refused("local_moved", Server(self.head + 1, self.rows))
        self.assertEqual(server.calls, [])

    def test_local_changed_in_place(self):
        tcp.make_company(self.home)
        conn = sqlite3.connect(str(self.local))
        conn.execute("UPDATE entries SET body=? WHERE seq=1", (_canon({"topic": "other", "body": "other"}),))
        conn.commit()
        conn.close()
        server, _ = self.refused("local_moved")
        self.assertEqual(server.calls, [])

    def test_server_head_differs(self):
        tcp.make_company(self.home)
        for head in (0, self.head - 1, self.head + 1):
            self.refused("server_head_mismatch", Server(head, self.rows))

    def test_mirror_fold_differs(self):
        tcp.make_company(self.home)
        rows = json.loads(json.dumps(self.rows))
        rows[0]["body"]["topic"] = "someone else's"
        self.refused("fold_mismatch", Server(self.head, rows))

    def test_a_busy_wal_refuses(self):
        tcp.make_company(self.home)
        holder = sqlite3.connect(str(self.local))
        self.addCleanup(holder.close)
        holder.execute("BEGIN")
        holder.execute("SELECT count(*) FROM entries").fetchone()  # a reader pins the WAL
        with self.ps() as ps:
            ps.db.execute("INSERT INTO meta(k, v) VALUES ('p5a-test', '1')")
        wal = self.local.with_name(self.local.name + "-wal")
        if not (wal.exists() and wal.stat().st_size):
            self.skipTest("this SQLite build left no WAL to pin")
        with tcpush.impatient():
            self.refused("local_busy")

    def test_the_happy_path(self):
        tcp.make_company(self.home)
        with self.ps("q") as ps:
            ps.append([{"kind": "post", "body": {"topic": "q", "body": "q"}}], author=self.me)
        res = self.confirm(Server(self.head, self.rows))
        self.assertFalse(self.local.exists())
        self.assertRegex(Path(res["renamed_to"]).name, r"^memory\.sqlite3\.pushed-%d-\d{8}T\d{6}Z$" % self.head)
        with ProjectStore(res["renamed_to"], "p") as kept:
            self.assertEqual(kept.head_seq(), self.head)
        self.assertEqual(res["still_unpushed"], ["q"])
        self.assertIn(str(self.out.resolve()), res["note"])
        self.assertIn("safe to delete", res["note"])
        self.assertIn("project export p --rebuild", res["rollback"])
        with self.assertRaises(remoteproject.CompanyConfigError) as cm:  # q still holds entries
            remoteproject.load_config(self.home)
        self.assertEqual(cm.exception.code, "projects_unmigrated")
        self.assertNotIn("project push p ", str(cm.exception))
        self.assertIn("project push q --out", str(cm.exception))


class MetaServer(Server):
    """x1: the list route leaves p out of heads for each of ``lists`` (None: p is listed at ``head``), and the meta
    route answers ``meta`` (a dict, or a (status, body) pair, or an exception to raise as the transport)."""

    def __init__(self, head, rows, lists=(None,), meta=None):
        super().__init__(head, rows)
        self.lists, self.meta = list(lists), meta

    def __call__(self, method, url, headers, data, timeout):
        path = urlparse.urlsplit(url).path
        if path == "/v1/project":
            self.calls.append((method, path))
            shown = self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]
            heads = {} if shown is False else {"p": self.head}
            return 200, json.dumps(listing(heads)).encode()
        if path == "/v1/project/p":
            self.calls.append((method, path))
            if isinstance(self.meta, Exception):
                raise self.meta
            if isinstance(self.meta, tuple):
                return self.meta[0], json.dumps(self.meta[1]).encode()
            return 200, json.dumps(self.meta).encode()
        return super().__call__(method, url, headers, data, timeout)


class ConfirmUnlisted(Host):
    """x1 (Codex GO event-bcfd4b16, x1a-x1e): p missing from the list's heads asks the meta route once; a token
    without a read grant is told so, with the relay's exact grant line; a missing p keeps today's text."""

    confirm, kept, refused = Confirm.confirm, Confirm.kept, Confirm.refused

    def setUp(self):
        super().setUp()
        self.push_out()
        self.rows = self.rows_with_bytes()
        self.head = self.rows[-1]["seq"]
        tcp.make_company(self.home)

    def meta_calls(self, server):
        return [c for c in server.calls if c == ("GET", "/v1/project/p")]

    def list_calls(self, server):
        return [c for c in server.calls if c == ("GET", "/v1/project")]

    def test_a_listed_head_that_differs_keeps_todays_text_and_never_asks_meta(self):  # x1a
        for head in (self.head - 1, self.head + 1):
            server, text = self.refused("server_head_mismatch", MetaServer(head, self.rows, meta={"may_read": False}))
            self.assertEqual(text, "server_head_mismatch: the company server's head of p is %d, the bundle's %d: run the owner's `relay "
                                   "project import` first (or with --resume)" % (head, self.head))
            self.assertEqual(self.meta_calls(server), [])

    def test_no_read_grant_names_the_relay_grant_line(self):  # x1e
        meta = {"project": "p", "grants_enforced": True, "employee": self.me, "grant_mode": None, "may_read": False}
        server, text = self.refused("no_read_grant", MetaServer(self.head, self.rows, lists=[False], meta=meta))
        self.assertIn("`python -m relay --pg-conninfo-file owner.conninfo project grant tenant-a p %s write`" % self.me,
                      text)
        self.assertTrue(text.startswith("no_read_grant: %s has no read grant on project p" % self.me), text)
        self.assertNotIn("head of p is 0", text)
        self.assertEqual(len(self.meta_calls(server)), 1)
        self.assertEqual(len(self.list_calls(server)), 1)
        self.assertNotIn(("GET", "/v1/project/p/entries"), server.calls)

    def test_the_grant_line_is_the_owner_command_companys_refusals_print(self):  # x1d (the relay pins its parse)
        self.assertEqual(projectpush.grant_hint("tenant-a", "p", "employee-1"),
                         authority.RELAY_OWNER + authority.COMPANY_OWNER_COMMANDS["project grant"].format(
                             tenant="tenant-a", project="p", employee="employee-1", mode="write"))
        self.assertEqual(projectpush.grant_hint("tenant-a", "p", "employee-1"),
                         "python -m relay --pg-conninfo-file owner.conninfo project grant tenant-a p employee-1 write")
        self.assertEqual(projectpush.grant_hint("t x", "p", "e"),
                         "python -m relay --pg-conninfo-file owner.conninfo project grant 't x' p e write")

    def test_a_missing_project_keeps_todays_text(self):  # x1e
        server, text = self.refused("server_head_mismatch", MetaServer(
            self.head, self.rows, lists=[False], meta=(404, {"error": "unknown_project", "message": "no p"})))
        self.assertEqual(text, "server_head_mismatch: the company server's head of p is 0, the bundle's %d: run the owner's `relay "
                               "project import` first (or with --resume)" % self.head)
        self.assertEqual(len(self.meta_calls(server)), 1)

    def test_meta_unreachable_is_never_no_read_grant(self):  # x1c
        for meta in ((500, {"error": "internal"}), (503, None), remoteproject.Unreachable("ConnectionRefusedError")):
            server, _ = self.refused("project_unreachable", MetaServer(self.head, self.rows, lists=[False], meta=meta))
            self.assertEqual(len(self.meta_calls(server)), 1)

    def test_a_grant_landing_between_the_calls_refetches_once(self):  # x1b
        server = MetaServer(self.head, self.rows, lists=[False, None], meta={"may_read": True, "head_seq": self.head})
        res = self.confirm(server)
        self.assertFalse(self.local.exists())
        self.assertEqual(res["head"], self.head)
        self.assertEqual(len(self.list_calls(server)), 2)
        self.assertEqual(len(self.meta_calls(server)), 1)

    def test_still_unlisted_after_one_refetch_refuses_without_a_loop(self):  # x1b
        server, text = self.refused("server_head_mismatch", MetaServer(
            self.head, self.rows, lists=[False, False, None], meta={"may_read": True}))
        self.assertIn("head of p is 0", text)
        self.assertEqual(len(self.list_calls(server)), 2)
        self.assertEqual(len(self.meta_calls(server)), 1)

    def test_companypush_is_untouched(self):  # x1e: the company log is read by every token; no meta step there
        src = Path(companypush.__file__).read_text()
        self.assertNotIn("no_read_grant", src)
        self.assertNotIn("grant_hint", src)


class WidenedB7(Host):
    """Condition 3: company mode is refused while any project log holds entries, naming each and its commands."""

    def test_an_unpushed_project_refuses_company_mode(self):
        with self.ps("q") as ps:
            ps.append([{"kind": "post", "body": {"topic": "q", "body": "q"}}], author=self.me)
        tcp.make_company(self.home)
        with self.assertRaises(remoteproject.CompanyConfigError) as cm:
            remoteproject.load_config(self.home)
        self.assertEqual(cm.exception.code, "projects_unmigrated")
        text = str(cm.exception)
        n = len(self.local_entries())
        self.assertIn("p (%d entries)" % n, text)
        self.assertIn("q (1 entry)", text)
        for name in ("p", "q"):
            self.assertIn("`synthetics project push %s --out FILE`, then `relay project import TENANT %s FILE "
                          "--by NAME`, then `synthetics project push %s --confirm FILE`" % (name, name, name), text)

    def test_an_empty_project_file_is_fine(self):
        self.local.rename(self.local.with_name("memory.sqlite3.pushed-9-20261211T000000Z"))
        for side in ("-wal", "-shm"):
            p = self.local.with_name(self.local.name + side)
            if p.exists():
                p.unlink()
        self.ps("empty").close()
        tcp.make_company(self.home)
        self.assertIsNotNone(remoteproject.load_config(self.home))

    def test_an_unreadable_project_file_refuses(self):
        bad = self.root / "projects" / "bad" / "memory.sqlite3"
        bad.parent.mkdir()
        bad.write_bytes(b"not a database " * 100)
        tcp.make_company(self.home)
        with self.assertRaises(remoteproject.CompanyConfigError) as cm:
            remoteproject.load_config(self.home)
        self.assertEqual(cm.exception.code, "projects_unmigrated")
        self.assertIn("bad", str(cm.exception))

    def test_projects_are_named_before_the_company_log(self):
        with roster.CompanyStore(roster.company_path(self.root)) as cs:
            cs.append([{"kind": "person", "body": {"id": "david", "name": "David", "kind": "human",
                                                   "source": "test", "certainty": "stated"}}],
                      author="operator:test", operator=True)
        tcp.make_company(self.home)
        with self.assertRaises(remoteproject.CompanyConfigError) as cm:
            remoteproject.load_config(self.home)
        self.assertEqual(cm.exception.code, "projects_unmigrated")

    def test_the_company_log_goes_last(self):
        with roster.CompanyStore(roster.company_path(self.root)) as cs:
            cs.append([{"kind": "person", "body": {"id": "david", "name": "David", "kind": "human",
                                                   "source": "test", "certainty": "stated"}}],
                      author="operator:test", operator=True)
        cout = Path(self.temp.name) / "out" / "company.bundle"
        companypush.export_bundle(self.root, cout)
        tcp.make_company(self.home)
        script = tcp.Scripted()
        with self.assertRaises(ProjectError) as cm:
            companypush.confirm(self.home, cout, transport=script)
        self.assertEqual(cm.exception.code, "projects_unmigrated")
        self.assertIn("project push p --out", str(cm.exception))
        self.assertEqual(script.calls, [])
        self.assertTrue(roster.company_path(self.root).is_file())


class SplitProject(Host):
    """g2 per project: after the rename, a home without company.json refuses the project; nothing is created."""

    def setUp(self):
        super().setUp()
        self.b = self.root / "b"
        with Store(self.b) as s:
            self.b_id = s.initialize("Rowan", "maintainer")["id"]
        os.chmod(self.b, 0o700)

    def aside(self):
        p = self.local.with_name("memory.sqlite3.pushed-9-20261211T000000Z")
        self.local.rename(p)
        for extra in ("-wal", "-shm"):
            side = self.local.with_name(self.local.name + extra)
            if side.exists():
                side.rename(p.with_name(p.name + extra))
        return p

    def test_every_opener_refuses(self):
        self.aside()
        with Store(self.b) as s:
            for read in (lambda: capture.open_project(s, "p"), lambda: capture.project_exists(s, "p"),
                         lambda: capture.project_names(s), lambda: capture.sender_may_write(s, "p", self.me),
                         lambda: capture.open_project(s, "p", must_exist=True)):
                with self.assertRaises(ProjectError) as cm:
                    read()
                self.assertEqual(cm.exception.code, "project_pushed")
                self.assertIn("company.json", str(cm.exception))
                self.assertIn("memory.sqlite3.pushed-9-", str(cm.exception))
                self.assertFalse(self.local.exists())
                self.assertFalse(self.local.with_name("memory.sqlite3-wal").exists())

    def test_the_cli_refuses_and_makes_nothing(self):
        self.aside()
        for argv in (["project", "grants", "p"], ["project", "export", "p"],
                     ["project", "grant", "p", self.b_id, "--mode", "read", "--by", "david"]):
            code, out, err = self.cli(*argv, home=self.b)
            self.assertNotEqual(code, 0, argv)
            self.assertIn("project_pushed", err + out)
            self.assertFalse(self.local.exists())

    def test_other_projects_still_open_when_none_is_pushed(self):
        with Store(self.b) as s:
            self.assertEqual(capture.project_names(s), ["p"])
            self.assertTrue(capture.project_exists(s, "p"))

    def test_a_company_mode_home_is_unaffected(self):
        self.aside()
        tcp.make_company(self.home)
        with Store(self.home) as s:
            self.assertIsInstance(capture.open_project(s, "p"), remoteproject.RemoteProject)

    def test_a_log_in_place_opens_beside_an_old_pushed_copy(self):
        before = self.local_entries()
        p = self.aside()
        import shutil
        shutil.copy2(p, self.local)  # rolled back by copying: the pushed file stays beside the restored log
        with Store(self.b) as s:
            self.assertEqual(capture.project_names(s), ["p"])
            with capture.open_project(s, "p", must_exist=True) as ps:
                self.assertEqual(ps.entries(), before)

    def test_rollback_makes_the_opener_work_again(self):
        before = self.local_entries()
        p = self.aside()
        p.rename(self.local)
        with Store(self.b) as s:
            with capture.open_project(s, "p", must_exist=True) as ps:
                self.assertEqual(ps.entries(), before)


# ---- with Postgres ----------------------------------------------------------------------------------------------
class OnServer(PgDatabase, Host):
    def setUp(self):
        Host.setUp(self)
        self.pg_setup()
        self.sp = projectservice._ServerProject(self.owner(project="p"), "p")
        self.svc = tcp.Service(self.app_dsn, {TOKEN: ("tenant-a", self.me)})
        patch = mock.patch.object(remoteproject, "urllib_transport", self.svc)
        patch.start()
        self.addCleanup(patch.stop)

    def imp(self, path=None, **kw):
        return projectservice.import_project_bundle(self.sp, path or self.out, by="david", **kw)

    def audit_rows(self):
        return [(a, json.loads(d)) for a, d in self.sp.backend._q(
            "SELECT action, detail FROM audit WHERE tenant_id = %s AND project = 'p' ORDER BY seq", ("tenant-a",))]


class Import(OnServer):
    def test_import_loads_everything_in_one_transaction(self):
        self.push_out()
        b = projectpush.read_bundle(self.out)
        res = self.imp()
        self.assertEqual((res["imported"], res["head"], res["resumed_from"]), (b["header"]["head"],) * 2 + (0,))
        self.assertTrue(res["grants_enforced"])
        self.assertEqual(self.sp.head_seq(), b["header"]["head"])
        self.assertEqual(projectpush.fold_sha256(self.sp.entries()), b["header"]["fold_sha256"])
        self.assertEqual(self.sp.source_bytes(self.src), b"a kept source")
        self.assertEqual(self.sp.source_bytes(self.gone_src), b"")
        self.assertEqual(self.sp.grants()[0]["granted_by"] if "granted_by" in self.sp.grants()[0]
                         else self.sp.grants()[0]["by"], "david")
        self.assertTrue(self.sp.grants_enforced())
        self.assertTrue(self.sp.backend.key_get("post-key-1")[0].startswith("sha256:"))
        rows = [r for r in self.audit_rows() if r[0] == "import"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1]["bundle_sha256"], b["sha256"])
        self.assertEqual(rows[0][1]["by"], "operator:david")
        self.assertEqual(rows[0][1]["project"], "p")

    def test_a_non_empty_log_is_refused(self):
        self.push_out()
        self.imp()
        with self.assertRaises(ProjectError) as cm:
            self.imp()
        self.assertEqual(cm.exception.code, "not_empty")

    def test_resume_over_an_equal_prefix(self):
        self.push_out()
        self.imp()
        with self.ps() as ps:
            ps.append([{"kind": "post", "body": {"topic": "more", "body": "more"}}], author=self.me)
        again = self.out.with_name("again.bundle")
        self.push_out(again)
        res = self.imp(again, resume=True)
        self.assertEqual(res["imported"], 1)
        self.assertEqual(self.sp.head_seq(), res["head"])

    def test_resume_refuses_a_different_prefix(self):
        self.push_out()
        self.imp()
        conn = sqlite3.connect(str(self.local))
        conn.execute("UPDATE entries SET body=? WHERE seq=2", (_canon({"topic": "x", "body": "x"}),))
        conn.commit()
        conn.close()
        with self.ps() as ps:
            ps.append([{"kind": "post", "body": {"topic": "more", "body": "more"}}], author=self.me)
        again = self.out.with_name("again.bundle")
        self.push_out(again)
        head = self.sp.head_seq()
        with self.assertRaises(ProjectError) as cm:
            self.imp(again, resume=True)
        self.assertEqual(cm.exception.code, "resume_mismatch")
        self.assertEqual(self.sp.head_seq(), head)

    def test_a_grant_conflict_imports_nothing(self):
        self.push_out()
        self.sp.backend.grant_put(self.me, "read", "someone", "2026-12-11T00:00:00.000000Z")
        with self.assertRaises(ProjectError) as cm:
            self.imp()
        self.assertEqual(cm.exception.code, "grant_conflict")
        self.assertEqual(self.sp.head_seq(), 0)

    def test_a_key_conflict_imports_nothing(self):
        self.push_out()
        self.sp.backend.key_put("post-key-1", "other", "[]")
        with self.assertRaises(ProjectError) as cm:
            self.imp()
        self.assertEqual(cm.exception.code, "key_conflict")
        self.assertEqual(self.sp.head_seq(), 0)

    def test_another_projects_bundle_is_refused(self):
        self.push_out()
        other = projectservice._ServerProject(self.owner(project="q"), "q")
        with self.assertRaises(ProjectError) as cm:
            projectservice.import_project_bundle(other, self.out, by="david")
        self.assertEqual(cm.exception.code, "bad_bundle")
        self.assertEqual(other.head_seq(), 0)

    def test_a_source_that_is_not_utf8_is_refused(self):
        with self.ps() as ps:
            ps.db.execute("UPDATE source_bytes SET bytes=? WHERE id=?", (b"\xff\xfe", self.src))
        self.push_out()
        with self.assertRaises(ProjectError) as cm:
            self.imp()
        self.assertEqual(cm.exception.code, "bad_bundle")
        self.assertIn(self.src, str(cm.exception))
        self.assertEqual(self.sp.head_seq(), 0)

    def test_a_fold_mismatch_imports_nothing(self):
        self.push_out()
        real = projectpush.fold_sha256
        calls = []

        def fold(entries):  # read_bundle's check sees the real fold; the server's after the inserts does not
            calls.append(1)
            return real(entries) if len(calls) == 1 else "0" * 64
        with mock.patch.object(projectpush, "fold_sha256", side_effect=fold):
            with self.assertRaises(ProjectError) as cm:
                self.imp()
        self.assertEqual(cm.exception.code, "fold_mismatch")
        self.assertEqual(self.sp.head_seq(), 0)
        self.assertEqual([r for r in self.audit_rows() if r[0] == "import"], [])

    def test_by_is_required(self):
        self.push_out()
        with self.assertRaises(ProjectError):
            projectservice.import_project_bundle(self.sp, self.out, by=" ")
        self.assertEqual(self.sp.head_seq(), 0)

    def test_the_app_login_cannot_import(self):
        self.push_out()
        app = projectservice._ServerProject(self.app(project="p"), "p")
        with self.assertRaises(Exception):
            projectservice.import_project_bundle(app, self.out, by="david")
        self.assertEqual(self.sp.head_seq(), 0)



class MakeClosed(OnServer):
    """projectservice.make_closed: the one public way to make a server project closed (Codex hook ruling 12-11);
    the relay's `project add` and `project import` and this module's import all go through it."""

    def closes(self):
        return [r for r in self.audit_rows() if r[0] == "grants_on"]

    def test_a_new_project_is_open_until_made_closed(self):
        self.assertFalse(self.sp.grants_enforced())
        self.assertTrue(projectservice.make_closed(self.sp, by="relay-owner"))
        self.assertTrue(self.sp.grants_enforced())
        self.assertEqual(self.closes(), [("grants_on", {"by": "relay-owner"})])

    def test_the_by_given_is_recorded(self):
        # Every other test closes as "relay-owner", so a make_closed that ignored by and wrote that fixed name
        # would pass them (gate p5a2 mutant c5 survived); a different, padded by proves the caller's name is kept.
        self.assertTrue(projectservice.make_closed(self.sp, by="  owner:ana  "))
        self.assertEqual(self.closes(), [("grants_on", {"by": "owner:ana"})])

    def test_it_is_idempotent(self):
        projectservice.make_closed(self.sp, by="relay-owner")
        self.assertFalse(projectservice.make_closed(self.sp, by="relay-owner"))
        self.assertEqual(len(self.closes()), 1)
        self.assertTrue(self.sp.grants_enforced())

    def test_by_is_required(self):
        for by in ("", " ", None):
            with self.assertRaises(ProjectError) as cm:
                projectservice.make_closed(self.sp, by=by)
            self.assertEqual(cm.exception.code, "bad_request")
        self.assertFalse(self.sp.grants_enforced())
        self.assertEqual(self.closes(), [])

    def test_an_import_of_a_closed_bundle_closes_through_it(self):
        self.push_out()
        self.imp()
        self.assertEqual(self.closes(), [("grants_on", {"by": "operator:david"})])
        actions = [r[0] for r in self.audit_rows()]
        self.assertLess(actions.index("grants_on"), actions.index("import"))

    def test_an_import_into_a_closed_project_adds_no_second_close(self):
        projectservice.make_closed(self.sp, by="relay-owner")
        self.push_out()
        self.imp()
        self.assertEqual(self.closes(), [("grants_on", {"by": "relay-owner"})])

    def test_a_failed_import_leaves_the_project_open(self):
        self.push_out()
        real, calls = projectpush.fold_sha256, []

        def fold(entries):  # read_bundle's own check passes; the server-side check after the writes fails
            calls.append(1)
            return real(entries) if len(calls) == 1 else "0" * 64
        with mock.patch.object(projectpush, "fold_sha256", side_effect=fold):
            with self.assertRaises(ProjectError) as cm:
                self.imp()
        self.assertEqual(cm.exception.code, "fold_mismatch")
        self.assertEqual(self.sp.head_seq(), 0)
        self.assertFalse(self.sp.grants_enforced())
        self.assertEqual(self.closes(), [])


class ThreeSteps(OnServer):
    def test_push_import_confirm(self):
        with self.ps() as ps:
            before = ps.state()
        self.ok(self.cli("project", "push", "p", "--out", str(self.out)))
        self.imp()
        tcp.make_company(self.home)
        with self.assertRaises(remoteproject.CompanyConfigError):  # not yet: the local file is still there
            remoteproject.load_config(self.home)
        res = json.loads(self.ok(self.cli("project", "push", "p", "--confirm", str(self.out))))
        self.assertFalse(self.local.exists())
        self.assertTrue(Path(res["renamed_to"]).is_file())
        self.assertEqual(res["still_unpushed"], [])
        self.assertIsNotNone(remoteproject.load_config(self.home))
        with Store(self.home) as s:
            with capture.open_project(s, "p") as rp:
                self.assertIsInstance(rp, remoteproject.RemoteProject)
                self.assertEqual(rp.state(), before)
        mirror = self.local.with_name("mirror.sqlite3")
        with ProjectStore(mirror, "p") as ms:
            self.assertEqual(ms.state(), before)

    def test_a_closed_import_without_grants_says_no_read_grant_then_confirms_after_the_grant(self):  # x1e
        self.push_out()
        self.imp()
        self.assertTrue(self.sp.revoke(self.me, by="david"))  # closed, 0 grants: what an import of an open log gives
        self.assertEqual(self.sp.grants(), [])
        tcp.make_company(self.home)
        with self.assertRaises(ProjectError) as cm:
            projectpush.confirm(self.home, "p", self.out, transport=self.svc)
        self.assertEqual(cm.exception.code, "no_read_grant")
        self.assertIn("`python -m relay --pg-conninfo-file owner.conninfo project grant tenant-a p %s write`"
                      % self.me, str(cm.exception))
        self.assertTrue(self.local.exists())
        self.sp.grant(self.me, "write", by="david")
        res = projectpush.confirm(self.home, "p", self.out, transport=self.svc)
        self.assertFalse(self.local.exists())
        self.assertEqual(res["head"], self.sp.head_seq())

    def test_a_project_the_server_lacks_keeps_todays_text(self):  # x1e, on the real routes
        other = Path(self.temp.name) / "out" / "q.bundle"
        with self.ps("q") as ps:
            ps.append([{"kind": "post", "body": {"topic": "q", "body": "q"}}], author=self.me)
        self.push_out(other, project="q")
        tcp.make_company(self.home)
        with self.assertRaises(ProjectError) as cm:
            projectpush.confirm(self.home, "q", other, transport=self.svc)
        self.assertEqual(cm.exception.code, "server_head_mismatch")
        self.assertIn("head of q is 0", str(cm.exception))

    def test_confirm_after_a_local_append_refuses(self):
        self.push_out()
        self.imp()
        with self.ps() as ps:
            ps.append([{"kind": "post", "body": {"topic": "late", "body": "late"}}], author=self.me)
        tcp.make_company(self.home)
        with self.assertRaises(ProjectError) as cm:
            projectpush.confirm(self.home, "p", self.out, transport=self.svc)
        self.assertEqual(cm.exception.code, "local_moved")
        self.assertTrue(self.local.exists())


if __name__ == "__main__":
    unittest.main()
