"""Storage P4d: `roster company push` carries a host's own company log to the company server (rulings d1-d6, Codex
12-11).

Without Postgres: step 1 (--out) re-verifies the sources of roots that have no verified_on on this host and writes a
0600 bundle (never over a file, never in a git work tree) with entries, grants (original by), keys and a header
listing those roots and the local audit rows that stay behind; the bundle's header and body must agree; step 3
(--confirm) refuses outside company mode, when the local log moved, when the server's head differs and when the
mirror's fold differs, and renames nothing then; the push is owner-only; rolling back (rename the file back, remove
company.json) gives the single box its log again.
With Postgres (tests/pgcluster.py): step 2 (projectservice.import_bundle, the relay CLI's `company import` on the
owner login) loads the bundle in one transaction with one `import` audit row; a non-empty log is refused unless
--resume over an equal prefix; a grant conflict or fold mismatch imports nothing; the app login cannot import; the
full three steps end with the host in company mode, its mirror fold equal to the old local fold, and the local log
renamed aside; an imported session-written worker.defaults is still bounded at use by this host's workers (d2).
"""

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

from synthetics import authority, capture, companypush, projectservice, remoteproject, roster
from synthetics.cli import main
from synthetics.projects import ProjectError, _canon
from synthetics.store import Store

from tests import test_company_project as tcp
from tests.pgcluster import PgDatabase

TOKEN = tcp.TOKEN
KEY = b"f" * 64
SCOPE = json.dumps({"runtime.request": {"homes": ["employees"]}})


class Host(tcp.Home):
    """A single-box host whose company log has people, a pre-P4b1 root citing an event in this home, a grant and an
    idempotency key, as this host's live log has (37 entries, 5 roots without verified_on, 2 grants, 18 keys)."""

    def setUp(self):
        super().setUp()
        capture.write_humans(self.home, {"default_human": "david", "senders": ["david"],
                                         "channel_prefixes": ["fieldpost"],
                                         "operators": {"senders": ["codex-desktop"], "source_prefixes": []}})
        with Store(self.home) as s:
            s.channel_register("fieldpost", Store.credential_hash(KEY), ["fieldpost"], "test", routes=["david"])
            self.ev = s.feed("david", "Sure: you may restart workers.", source="fieldpost", external_id="a",
                             credential=KEY)["id"]
        self.root = self.home.parent
        self.local = roster.company_path(self.root)
        with roster.CompanyStore(self.local) as cs:
            cs.append([{"kind": "person", "body": {"id": self.me, "name": "Vesper", "kind": "employee",
                                                   "source": "test", "certainty": "stated"}},
                       {"kind": "person", "body": {"id": "david", "name": "David", "kind": "human",
                                                   "source": "test", "certainty": "stated"}}],
                      author="operator:test", operator=True)
        self.ok(self.cli("authority", "delegate", "--grantee", self.me, "--action", "runtime.request",
                         "--scope", SCOPE, "--source", self.ev, "--excerpt", "you may restart workers",
                         "--by", "david", "--key", "root-key-1"))
        self.ok(self.cli("roster", "company", "grant", self.me, "--mode", "write", "--by", "david"))
        self.out = Path(self.temp.name) / "out" / "company.bundle"
        self.out.parent.mkdir()

    def cli(self, *argv, env=None):
        environ = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        environ.update(env or {})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(["--home", str(self.home), *argv])
        return code, out.getvalue(), err.getvalue()

    def ok(self, result):
        code, out, err = result
        self.assertEqual(code, 0, err + out)
        return out

    def local_rows(self):
        with roster.CompanyStore(self.local) as cs:
            return (cs.head_seq(), cs.db.execute("SELECT count(*) FROM audit").fetchone()[0],
                    companypush.fold_sha256(cs.entries()))

    def push_out(self, out=None):
        return companypush.export_bundle(self.root, out or self.out)

    def root_seq(self):
        with roster.CompanyStore(self.local) as cs:
            return [e for e in cs.entries() if e["kind"] == "delegation"][0]


# ---- without Postgres -------------------------------------------------------------------------------------------
class Export(Host):
    def test_the_bundle(self):
        before = self.local_rows()
        old = os.umask(0o022)
        try:
            res = json.loads(self.ok(self.cli("roster", "company", "push", "--out", str(self.out))))
        finally:
            os.umask(old)
        self.assertEqual(os.stat(self.out).st_mode & 0o777, 0o600)
        data = self.out.read_bytes()
        self.assertEqual(res["bundle_sha256"], hashlib.sha256(data).hexdigest())
        b = companypush.read_bundle(self.out)
        h = b["header"]
        root = self.root_seq()
        self.assertEqual(h["head"], before[0])
        self.assertEqual(h["counts"], {"entries": before[0], "grants": 1, "keys": len(b["keys"])})
        self.assertGreaterEqual(len(b["keys"]), 1)
        self.assertIn("root-key-1", [k["key"] for k in b["keys"]])
        self.assertEqual(h["fold_sha256"], before[2])
        self.assertEqual(h["local_audit"]["count"], before[1])
        self.assertEqual(len(h["unverified_roots"]), 1)
        u = h["unverified_roots"][0]
        self.assertEqual((u["seq"], u["id"]), (root["seq"], root["id"]))
        self.assertIn(str(self.home.resolve()), u["verified_on"])
        self.assertEqual(h["preset_roots"], [])
        self.assertEqual(b["grants"][0]["employee"], self.me)
        self.assertEqual(b["grants"][0]["by"], "david")  # d3: the original by travels
        self.assertEqual([e["seq"] for e in b["entries"]], list(range(1, before[0] + 1)))
        self.assertNotIn("verified_on", b["entries"][root["seq"] - 1]["body"])  # d1: the body is history, untouched
        self.assertEqual(self.local_rows(), before)  # nothing local changed
        self.assertIn("company import", res["next"])

    def test_a_root_that_no_longer_verifies_refuses(self):
        capture.write_humans(self.home, {"default_human": "david", "senders": [], "channel_prefixes": ["fieldpost"],
                                         "operators": {"senders": ["david"], "source_prefixes": []}})
        with self.assertRaises(authority.AuthorityError) as cm:
            self.push_out()
        self.assertEqual(cm.exception.code, "not_human_source")
        self.assertFalse(self.out.exists())

    def test_a_root_whose_home_is_gone_refuses(self):
        (self.home / "state.sqlite3").rename(self.home / "moved.sqlite3")
        with self.assertRaises(authority.AuthorityError) as cm:
            self.push_out()
        self.assertEqual(cm.exception.code, "unknown_source")
        self.assertFalse(self.out.exists())
        self.assertFalse((self.home / "state.sqlite3").exists())  # no home was made where the old one was

    def test_a_refusal_inside_verify_sources_names_the_root(self):
        # Codex condition 3 (12-11): every refusal the owner sees names the root's id and seq, including the ones
        # authority.verify_sources raises (which know only the event).
        e = self.root_seq()
        src = e["body"]["sources"][0]

        def cite(**change):
            with roster.CompanyStore(self.local) as cs:
                body = dict(e["body"], sources=[dict(src, **change)])
                cs.db.execute("UPDATE entries SET body = ? WHERE seq = ?", (_canon(body), e["seq"]))
                cs.db.commit()

        named = "root %s (seq %d)" % (e["id"], e["seq"])
        for code, change in (("unknown_source", {"event": "event-not-in-this-home"}),
                             ("excerpt_mismatch", {"excerpt": "you may stop workers"})):
            with self.subTest(code):
                cite(**change)
                with self.assertRaises(authority.AuthorityError) as cm:
                    self.push_out()
                self.assertEqual(cm.exception.code, code)
                self.assertIn(named, str(cm.exception))
                self.assertFalse(self.out.exists())
        cite()
        capture.write_humans(self.home, {"default_human": "david", "senders": [], "channel_prefixes": ["fieldpost"],
                                         "operators": {"senders": ["david"], "source_prefixes": []}})
        with self.assertRaises(authority.AuthorityError) as cm:
            self.push_out()
        self.assertEqual(cm.exception.code, "not_human_source")
        self.assertIn(named, str(cm.exception))

    def test_a_root_whose_event_auth_changed_refuses(self):
        e = self.root_seq()
        with roster.CompanyStore(self.local) as cs:
            body = dict(e["body"], sources=[dict(e["body"]["sources"][0], auth={"channel": "other", "at": "x"})])
            cs.db.execute("UPDATE entries SET body = ? WHERE seq = ?", (_canon(body), e["seq"]))
            cs.db.commit()
        with self.assertRaises(authority.AuthorityError) as cm:
            self.push_out()
        self.assertEqual(cm.exception.code, "source_changed")

    def test_a_root_with_verified_on_is_not_listed(self):
        e = self.root_seq()
        with roster.CompanyStore(self.local) as cs:
            cs.db.execute("UPDATE entries SET body = ? WHERE seq = ?",
                          (_canon(dict(e["body"], verified_on="h:/x")), e["seq"]))
            cs.db.commit()
        capture.write_humans(self.home, {"default_human": "david", "senders": [], "channel_prefixes": [],
                                         "operators": {"senders": [], "source_prefixes": []}})
        self.push_out()  # not re-verified: already verified on its host (P4b1)
        self.assertEqual(companypush.read_bundle(self.out)["header"]["unverified_roots"], [])

    def test_a_preset_root_is_listed_and_not_verified(self):
        src = {"kind": authority.OWNER_SETUP, "auth": {"owner_setup": True}, "argv": ["setup"], "user": "u",
               "home": "/nowhere", "owner": "david", "humans_sha256": "0" * 64, "at": "2026-12-10T00:00:00Z"}
        with roster.CompanyStore(self.local) as cs:
            head = cs.head_seq()
            cs.backend.begin()
            cs.backend.insert_entry(head + 1, "co-preset", "b-preset", "delegation", "operator:david", None,
                                    "2026-12-10T00:00:00Z", _canon({"grantee": self.me, "actions": ["home.read"],
                                                                    "scope": {}, "sources": [src]}))
            cs.backend.commit()
        self.push_out()
        h = companypush.read_bundle(self.out)["header"]
        self.assertEqual(h["preset_roots"], [{"seq": head + 1, "id": "co-preset"}])
        self.assertEqual(len(h["unverified_roots"]), 1)

    def test_never_in_a_git_work_tree(self):
        repo = Path(self.temp.name) / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "sub").mkdir()
        for out in (repo / "b", repo / "sub" / "b"):
            with self.assertRaises(ProjectError) as cm:
                self.push_out(out)
            self.assertEqual(cm.exception.code, "bundle_in_git")
            self.assertFalse(out.exists())

    def test_never_over_a_file(self):
        self.out.write_text("keep")
        with self.assertRaises(ProjectError) as cm:
            self.push_out()
        self.assertEqual(cm.exception.code, "bundle_exists")
        self.assertEqual(self.out.read_text(), "keep")

    def test_nothing_to_push(self):
        self.local.rename(self.local.with_name("aside"))
        with self.assertRaises(ProjectError) as cm:
            self.push_out()
        self.assertEqual(cm.exception.code, "nothing_to_push")
        roster.CompanyStore(self.local).close()  # a file with no entries
        with self.assertRaises(ProjectError) as cm:
            self.push_out()
        self.assertEqual(cm.exception.code, "nothing_to_push")

    def test_owner_only(self):
        with Store(self.home) as s:
            run = s.run_begin()["id"]
        env = {authority.SESSION_ENV: run, authority.HOME_ENV: str(self.home)}
        for argv in (("--out", str(self.out)), ("--confirm", str(self.out))):
            code, out, err = self.cli("roster", "company", "push", *argv, env=env)
            self.assertNotEqual(code, 0, out)
            self.assertIn("owner_only", err)
        self.assertFalse(self.out.exists())
        self.assertIn("company push", authority.OWNER_ONLY)

    def test_exactly_one_step(self):
        for argv in ((), ("--out", str(self.out), "--confirm", str(self.out))):
            code, out, err = self.cli("roster", "company", "push", *argv)
            self.assertNotEqual(code, 0, out)
            self.assertIn("exactly one", err)


class ReadBundle(Host):
    def setUp(self):
        super().setUp()
        self.push_out()
        self.lines = self.out.read_bytes().split(b"\n")

    def write(self, lines):
        bad = self.out.with_name("bad.bundle")
        bad.write_bytes(b"\n".join(lines))
        return bad

    def refused(self, path):
        with self.assertRaises(ProjectError) as cm:
            companypush.read_bundle(path)
        self.assertEqual(cm.exception.code, "bad_bundle")
        return str(cm.exception)

    def header(self):
        return json.loads(self.lines[0])

    def rehash(self, header, body_lines):
        header["body_sha256"] = hashlib.sha256(b"\n".join(body_lines)).hexdigest()
        return self.write([_canon(header).encode()] + body_lines)

    def test_a_good_bundle_reads(self):
        b = companypush.read_bundle(self.out)
        self.assertEqual(b["sha256"], hashlib.sha256(self.out.read_bytes()).hexdigest())

    def test_body_changed(self):
        lines = list(self.lines)
        lines[1] = lines[1].replace(b"Vesper", b"Vesperx")
        self.assertIn("body_sha256", self.refused(self.write(lines)))

    def test_counts_differ(self):
        h = self.header()
        h["counts"]["keys"] += 1
        self.assertIn("counts", self.refused(self.rehash(h, self.lines[1:])))

    def test_fold_differs(self):
        h = self.header()
        h["fold_sha256"] = "0" * 64
        self.assertIn("fold", self.refused(self.rehash(h, self.lines[1:])))

    def test_seqs_out_of_order(self):
        body = list(self.lines[1:])
        body[0], body[1] = body[1], body[0]
        self.assertIn("seq", self.refused(self.rehash(self.header(), body)))

    def test_head_differs(self):
        h = self.header()
        h["head"] += 1
        self.assertIn("seq", self.refused(self.rehash(h, self.lines[1:])))

    def test_unknown_line(self):
        body = list(self.lines[1:-1]) + [b'{"t":"other"}', b""]
        h = self.header()
        self.assertIn("line type", self.refused(self.rehash(h, body)))

    def test_not_a_bundle(self):
        self.refused(self.write([b'{"t":"header","format":"other"}', b""]))
        self.refused(self.write([b"not json", b""]))

    def test_wrong_format(self):
        # Only the format differs: a valid body sha, counts, seqs and fold, so the format check alone refuses.
        h = self.header()
        h["format"] = "synthetics-company-bundle/0"
        self.assertIn("not a synthetics-company-bundle/1 file", self.refused(self.rehash(h, self.lines[1:])))


def listing(head):
    return {("GET", "/v1/project"): (200, {"projects": [], "heads": {
        "company": {"head_seq": head, "redact_gen": 0, "last_at": None}}})}


def impatient():
    """Connections opened meanwhile give up on a busy database at once instead of after SQLite's usual 5 s."""
    connect = sqlite3.connect
    return mock.patch.object(sqlite3, "connect", lambda *args, **kwargs: connect(*args, **dict(kwargs, timeout=0.1)))


class ConfirmRefusals(Host):
    """Step 3's guards, with a scripted server: nothing is renamed unless every check holds."""

    def setUp(self):
        super().setUp()
        self.push_out()
        with roster.CompanyStore(self.local) as cs:
            self.entries = cs.entries()
        self.head = self.entries[-1]["seq"]

    def confirm(self, script):
        return companypush.confirm(self.home, self.out, transport=script)

    def kept(self):
        self.assertTrue(self.local.exists())
        self.assertEqual(list(self.local.parent.glob("memory.sqlite3.pushed-*")), [])

    def test_needs_company_mode(self):
        with self.assertRaises(ProjectError) as cm:
            self.confirm(tcp.Scripted())
        self.assertEqual(cm.exception.code, "not_company_mode")
        self.kept()

    def test_local_moved(self):
        tcp.make_company(self.home)
        with roster.CompanyStore(self.local) as cs:
            cs.append([{"kind": "person", "body": {"id": "emp-late", "name": "Late", "kind": "employee",
                                                   "source": "test", "certainty": "stated"}}],
                      author="operator:test", operator=True)
        script = tcp.Scripted(listing(self.head + 1))
        with self.assertRaises(ProjectError) as cm:
            self.confirm(script)
        self.assertEqual(cm.exception.code, "local_moved")
        self.assertEqual(script.calls, [])
        self.kept()

    def test_local_changed_in_place(self):
        tcp.make_company(self.home)
        with roster.CompanyStore(self.local) as cs:  # same head, different log (a restore from an older copy, say)
            cs.db.execute("UPDATE entries SET body = ? WHERE seq = 1",
                          (_canon(dict(self.entries[0]["body"], name="Changed")),))
            cs.db.commit()
        script = tcp.Scripted(listing(self.head))
        with self.assertRaises(ProjectError) as cm:
            self.confirm(script)
        self.assertEqual(cm.exception.code, "local_moved")
        self.assertEqual(script.calls, [])
        self.kept()

    def test_server_head_differs(self):
        tcp.make_company(self.home)
        for head in (0, self.head - 1, self.head + 1):
            with self.assertRaises(ProjectError) as cm:
                self.confirm(tcp.Scripted(listing(head)))
            self.assertEqual(cm.exception.code, "server_head_mismatch")
            self.kept()

    def test_mirror_fold_differs(self):
        tcp.make_company(self.home)
        rows = json.loads(json.dumps(self.entries))
        rows[0]["body"]["name"] = "Someone else"
        answers = dict(listing(self.head))
        answers[("GET", "/v1/company/entries")] = (200, {"entries": rows, "head_seq": self.head})
        with self.assertRaises(ProjectError) as cm:
            self.confirm(tcp.Scripted(answers))
        self.assertEqual(cm.exception.code, "fold_mismatch")
        self.kept()

    def test_a_busy_wal_refuses(self):
        tcp.make_company(self.home)
        answers = dict(listing(self.head))
        answers[("GET", "/v1/company/entries")] = (200, {"entries": self.entries, "head_seq": self.head})
        holder = sqlite3.connect(str(self.local))
        self.addCleanup(holder.close)
        holder.execute("PRAGMA journal_mode=WAL")
        holder.execute("BEGIN")
        holder.execute("SELECT count(*) FROM entries").fetchone()  # a reader pins the WAL: checkpoint can't empty it
        with roster.CompanyStore(self.local) as cs:
            cs.db.execute("INSERT INTO meta(k, v) VALUES ('p4d-test', '1')")
            cs.db.commit()
        wal = self.local.with_name(self.local.name + "-wal")
        if not (wal.exists() and wal.stat().st_size):
            self.skipTest("this SQLite build left no WAL to pin")
        with impatient(), self.assertRaises(ProjectError) as cm:
            self.confirm(tcp.Scripted(answers))
        self.assertEqual(cm.exception.code, "local_busy")
        self.kept()

    def test_the_happy_path_with_a_scripted_server(self):
        tcp.make_company(self.home)
        answers = dict(listing(self.head))
        answers[("GET", "/v1/company/entries")] = (200, {"entries": self.entries, "head_seq": self.head})
        res = self.confirm(tcp.Scripted(answers))
        self.assertFalse(self.local.exists())
        self.assertTrue(Path(res["renamed_to"]).is_file())
        self.assertRegex(Path(res["renamed_to"]).name, r"^memory\.sqlite3\.pushed-%d-\d{8}T\d{6}Z$" % self.head)
        self.assertIsNotNone(remoteproject.load_config(self.home))
        self.assertIn(str(self.out.resolve()), res["note"])
        self.assertIn("safe to delete", res["note"])


class Rollback(Host):
    def test_renaming_back_restores_the_single_box(self):
        before = roster.company_state_for_home(self.home)
        aside = self.local.with_name("memory.sqlite3.pushed-5-20261211T000000Z")
        self.local.rename(aside)
        tcp.make_company(self.home)
        aside.rename(self.local)  # the documented rollback: rename back ...
        with self.assertRaises(remoteproject.CompanyConfigError) as cm:  # (company.json still there: refused, b7)
            remoteproject.load_config(self.home)
        self.assertEqual(cm.exception.code, "company_unmigrated")
        self.assertIn("roster company push --out", str(cm.exception))
        (self.home / "company.json").unlink()  # ... and remove company.json
        after = roster.company_state_for_home(self.home)
        self.assertNotIn("mirror", after)
        self.assertEqual(after, before)


class SplitLog(Host):
    """Storage P4e (Codex d1, 12-11): the company log belongs to the root, company.json to each home. Step 3 refuses
    while another home on the root is not set for the same company (g1), and after the rename a home without
    company.json refuses rather than reading an empty roster or starting a second log beside the pushed file (g2)."""

    def setUp(self):
        super().setUp()
        self.push_out()
        with roster.CompanyStore(self.local) as cs:
            self.entries = cs.entries()
        self.head = self.entries[-1]["seq"]
        self.b = self.root / "b"
        with Store(self.b) as s:
            self.b_id = s.initialize("Rowan", "maintainer")["id"]
        os.chmod(self.b, 0o700)
        self.answers = dict(listing(self.head))
        self.answers[("GET", "/v1/company/entries")] = (200, {"entries": self.entries, "head_seq": self.head})

    def confirm(self):
        self.script = tcp.Scripted(self.answers)
        return companypush.confirm(self.home, self.out, transport=self.script)

    def refused(self, *names):
        with self.assertRaises(ProjectError) as cm:
            self.confirm()
        self.assertEqual(cm.exception.code, "homes_not_ready")
        for n in names:
            self.assertIn(n, str(cm.exception))
        self.assertEqual(self.script.calls, [])  # refused before the server is asked anything
        self.assertTrue(self.local.is_file())
        self.assertEqual(list(self.local.parent.glob("memory.sqlite3.pushed-*")), [])
        return str(cm.exception)

    def aside(self):
        p = self.local.with_name("memory.sqlite3.pushed-%d-20261211T000000Z" % self.head)
        self.local.rename(p)
        for extra in ("-wal", "-shm"):  # as confirm does: Apple's SQLite (python3.9 here) keeps them after close
            side = self.local.with_name(self.local.name + extra)
            if side.exists():
                side.rename(p.with_name(p.name + extra))
        return p

    def test_another_home_without_company_json_refuses_and_names_it(self):
        tcp.make_company(self.home)
        text = self.refused(self.b_id, str(self.b))
        self.assertNotIn(self.me, text)  # this home is ready: only the others are named

    def test_every_home_not_ready_is_named(self):
        tcp.make_company(self.home)
        with Store(self.root / "c") as s:
            c_id = s.initialize("Quill", "manager")["id"]
        self.refused(self.b_id, c_id, str(self.root / "c"))

    def test_another_tenant_refuses(self):
        tcp.make_company(self.home)
        tcp.make_company(self.b, tenant="tenant-b")
        self.assertIn("tenant", self.refused(self.b_id))

    def test_another_server_refuses(self):
        tcp.make_company(self.home)
        tcp.make_company(self.b, server="https://other.test")
        self.assertIn("server", self.refused(self.b_id))

    def test_a_broken_company_json_elsewhere_refuses(self):
        tcp.make_company(self.home)
        tcp.make_company(self.b, mode=0o644)
        self.refused(self.b_id)

    def test_a_folder_that_is_not_a_home_does_not_count(self):
        tcp.make_company(self.home)
        tcp.make_company(self.b)
        (self.root / "projects" / "x").mkdir(parents=True)
        res = self.confirm()
        self.assertFalse(self.local.exists())
        self.assertTrue(Path(res["renamed_to"]).is_file())

    def test_every_home_ready_renames(self):
        tcp.make_company(self.home)
        tcp.make_company(self.b, server="https://relay.test/")  # the same server, written with a trailing slash
        res = self.confirm()
        self.assertFalse(self.local.exists())
        self.assertTrue(Path(res["renamed_to"]).is_file())
        self.assertIsNotNone(remoteproject.load_config(self.b))

    def test_the_split_log_probe(self):
        """Vesper's probe of 12-11 (storage-p4d-owner/probe-splitlog.txt) on main 61ce4d76: home b read [] after
        the rename and open_company(b) made a new empty memory.sqlite3. Now both refuse and nothing is made."""
        self.assertIn("david", roster.company_state_for_home(self.b)["people"])
        self.aside()
        for read in (lambda: roster.company_state_for_home(self.b), lambda: roster.open_company(self.b),
                     lambda: roster.CompanyStore(self.local), lambda: roster.CompanyStore.at_root(self.root)):
            with self.assertRaises(ProjectError) as cm:
                read()
            self.assertEqual(cm.exception.code, "company_pushed")
            self.assertIn("company.json", str(cm.exception))
            self.assertIn("memory.sqlite3.pushed-%d-" % self.head, str(cm.exception))
            self.assertFalse(self.local.exists())
            self.assertFalse(self.local.with_name("memory.sqlite3-wal").exists())

    def test_the_cli_refuses_and_makes_nothing(self):
        self.aside()
        for argv in (["roster", "company", "state"], ["roster", "company", "grants"]):
            code, out, err = self.cli_b(*argv)
            self.assertNotEqual(code, 0)
            self.assertIn("company_pushed", err + out)
            self.assertFalse(self.local.exists())

    def cli_b(self, *argv):
        environ = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(["--home", str(self.b), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_a_company_mode_home_is_unaffected(self):
        tcp.make_company(self.home)
        self.aside()
        self.assertIsNotNone(remoteproject.load_config(self.home))
        self.assertIsInstance(roster.open_company(self.home), remoteproject.RemoteCompany)

    def test_rollback_makes_the_opener_work_again(self):
        before = roster.company_state_for_home(self.b)
        p = self.aside()
        with self.assertRaises(ProjectError):
            roster.open_company(self.b)
        p.rename(self.local)  # the documented rollback
        self.assertEqual(roster.company_state_for_home(self.b), before)
        with roster.open_company(self.b) as cs:
            self.assertEqual(cs.head_seq(), self.head)

    def test_a_log_in_place_opens_beside_an_old_pushed_copy(self):
        before = roster.company_state_for_home(self.b)
        p = self.aside()
        import shutil
        shutil.copy2(p, self.local)  # rolled back by copying: the pushed file stays beside the restored log
        self.assertEqual(roster.company_state_for_home(self.b), before)
        with roster.open_company(self.b) as cs:
            self.assertEqual(cs.head_seq(), self.head)

    def test_a_fresh_root_still_reads_empty_and_opens(self):
        fresh = Path(self.temp.name) / "fresh" / "h"
        fresh.mkdir(parents=True)
        self.assertEqual(roster.company_state_for_home(fresh), roster.company_fold([]))
        with roster.open_company(fresh) as cs:
            self.assertEqual(cs.head_seq(), 0)


# ---- with Postgres ----------------------------------------------------------------------------------------------
class Server(PgDatabase, Host):
    def setUp(self):
        Host.setUp(self)
        self.pg_setup()
        self.co = projectservice.open_company(self.owner_dsn, "tenant-a", create=True)
        self.addCleanup(self.co.close)
        self.svc = tcp.Service(self.app_dsn, {TOKEN: ("tenant-a", self.me)})
        patch = mock.patch.object(remoteproject, "urllib_transport", self.svc)
        patch.start()
        self.addCleanup(patch.stop)

    def audit_rows(self):
        return [(a, json.loads(d)) for a, d in self.co.backend._q(
            "SELECT action, detail FROM audit WHERE tenant_id = %s AND project = 'company' ORDER BY seq",
            ("tenant-a",))]

    def imp(self, path=None, **kw):
        return projectservice.import_bundle(self.co, path or self.out, by="david", **kw)


class Import(Server):
    def test_import_loads_everything_in_one_transaction(self):
        self.push_out()
        b = companypush.read_bundle(self.out)
        res = self.imp()
        self.assertEqual((res["imported"], res["head"], res["resumed_from"]), (b["header"]["head"],) * 2 + (0,))
        self.assertEqual(self.co.head_seq(), b["header"]["head"])
        self.assertEqual(companypush.fold_sha256(self.co.entries()), b["header"]["fold_sha256"])
        self.assertEqual([(e["seq"], e["id"], e["author"], e["at"]) for e in self.co.entries()],
                         [(e["seq"], e["id"], e["author"], e["at"]) for e in b["entries"]])
        self.assertEqual(self.co.backend.grants(), [(g["employee"], g["mode"], g["by"], g["at"]) for g in b["grants"]])
        for k in b["keys"]:
            self.assertEqual(tuple(self.co.backend.key_get(k["key"])), (k["payload"], k["ids"]))
        self.assertEqual(self.co.state(), roster.company_fold(b["entries"]))
        self.assertEqual(self.co.fold_stamp(), roster.FOLD_CODE)  # materialised in the import transaction
        self.assertEqual(self.co.materialised(), roster.company_fold(b["entries"]))
        rows = self.audit_rows()
        self.assertEqual([a for a, _ in rows], ["import"])
        d = rows[0][1]
        self.assertEqual(d["bundle_sha256"], b["sha256"])
        self.assertEqual(d["by"], "operator:david")
        self.assertEqual(d["local_audit"], b["header"]["local_audit"])
        self.assertEqual(d["grants"][0]["by"], "david")
        u = d["unverified_roots"][0]
        self.assertEqual(u["seq"], b["header"]["unverified_roots"][0]["seq"])
        self.assertTrue(u["verified_on"].startswith("asserted by host %s at import: " % b["header"]["host"]))

    def test_a_non_empty_log_is_refused(self):
        self.push_out()
        self.imp()
        with self.assertRaises(ProjectError) as cm:
            self.imp()
        self.assertEqual(cm.exception.code, "not_empty")
        self.assertEqual(len(self.audit_rows()), 1)

    def test_resume_over_an_equal_prefix(self):
        first = self.out.with_name("first.bundle")
        self.push_out(first)
        n = companypush.read_bundle(first)["header"]["head"]
        self.imp(first)
        with roster.CompanyStore(self.local) as cs:
            cs.append([{"kind": "person", "body": {"id": "emp-late", "name": "Late", "kind": "employee",
                                                   "source": "test", "certainty": "stated"}}],
                      author="operator:test", operator=True)
        self.push_out()
        res = self.imp(resume=True)
        self.assertEqual((res["resumed_from"], res["imported"], res["grants"]), (n, 1, 0))
        self.assertEqual(self.co.head_seq(), n + 1)
        self.assertIn("emp-late", self.co.state()["people"])
        self.assertEqual(self.audit_rows()[-1][1]["resumed_from"], n)

    def test_resume_refuses_a_different_prefix(self):
        self.push_out()
        self.imp()
        with roster.CompanyStore(self.local) as cs:
            cs.db.execute("UPDATE entries SET at = '2026-01-01T00:00:00.000000Z' WHERE seq = 1")
            cs.db.commit()
            cs.append([{"kind": "person", "body": {"id": "emp-late", "name": "Late", "kind": "employee",
                                                   "source": "test", "certainty": "stated"}}],
                      author="operator:test", operator=True)
        other = self.out.with_name("other.bundle")
        self.push_out(other)
        with self.assertRaises(ProjectError) as cm:
            self.imp(other, resume=True)
        self.assertEqual(cm.exception.code, "resume_mismatch")
        self.assertNotIn("emp-late", self.co.state()["people"])

    def test_resume_refuses_a_server_past_the_bundle(self):
        self.push_out()
        self.imp()
        self.co.append([{"kind": "person", "body": {"id": "emp-srv", "name": "Srv", "kind": "employee",
                                                    "source": "test", "certainty": "stated"}}],
                       author="operator:test", operator=True)
        with self.assertRaises(ProjectError) as cm:
            self.imp(resume=True)
        self.assertEqual(cm.exception.code, "resume_mismatch")

    def test_a_grant_conflict_imports_nothing(self):
        self.co.grant(self.me, "read", by="op")
        self.push_out()
        with self.assertRaises(ProjectError) as cm:
            self.imp()
        self.assertEqual(cm.exception.code, "grant_conflict")
        self.assertEqual(self.co.head_seq(), 0)
        self.assertNotIn("import", [a for a, _ in self.audit_rows()])

    def test_an_equal_grant_is_kept(self):
        self.push_out()
        g = companypush.read_bundle(self.out)["grants"][0]
        self.co.backend.grant_put(g["employee"], g["mode"], "op", "2026-01-01T00:00:00Z")
        res = self.imp()
        self.assertEqual(res["grants"], 0)
        self.assertEqual(self.co.backend.grants()[0][2], "op")

    def test_a_key_conflict_imports_nothing(self):
        self.push_out()
        k = companypush.read_bundle(self.out)["keys"][0]
        self.co.backend.key_put(k["key"], "other", "[]")
        with self.assertRaises(ProjectError) as cm:
            self.imp()
        self.assertEqual(cm.exception.code, "key_conflict")
        self.assertEqual(self.co.head_seq(), 0)

    def test_a_fold_mismatch_imports_nothing(self):
        self.push_out()
        real = companypush.fold_sha256
        calls = []

        def fake(entries):
            calls.append(1)
            return real(entries) if len(calls) == 1 else "0" * 64
        with mock.patch.object(companypush, "fold_sha256", fake):
            with self.assertRaises(ProjectError) as cm:
                self.imp()
        self.assertEqual(cm.exception.code, "fold_mismatch")
        self.assertEqual(self.co.head_seq(), 0)
        self.assertEqual(self.audit_rows(), [])

    def test_by_is_required(self):
        self.push_out()
        with self.assertRaises(ProjectError) as cm:
            projectservice.import_bundle(self.co, self.out, by=" ")
        self.assertEqual(cm.exception.code, "bad_request")
        self.assertEqual(self.co.head_seq(), 0)

    def test_the_app_login_cannot_import(self):
        self.push_out()
        app = projectservice.open_company(self.app_dsn, "tenant-a")
        self.addCleanup(app.close)
        with self.assertRaises(Exception):
            projectservice.import_bundle(app, self.out, by="david")
        self.assertEqual(self.co.head_seq(), 0)


class ThreeSteps(Server):
    def test_push_import_confirm(self):
        before = roster.company_state_for_home(self.home)
        self.ok(self.cli("roster", "company", "push", "--out", str(self.out)))
        self.imp()
        tcp.make_company(self.home)
        with self.assertRaises(remoteproject.CompanyConfigError):  # not yet: the local file is still there
            remoteproject.load_config(self.home)
        res = json.loads(self.ok(self.cli("roster", "company", "push", "--confirm", str(self.out))))
        self.assertFalse(self.local.exists())
        self.assertTrue(Path(res["renamed_to"]).is_file())
        self.assertIn(str(self.out.resolve()), res["note"])
        self.assertIn("safe to delete", res["note"])
        self.assertIsNotNone(remoteproject.load_config(self.home))
        after = roster.company_state_for_home(self.home)
        self.assertFalse(after.pop("mirror")["stale"])
        self.assertEqual(after, before)
        with roster.CompanyStore(res["renamed_to"]) as kept:  # the renamed file keeps the log and its audit rows
            self.assertEqual(kept.head_seq(), res["head"])

    def test_confirm_after_a_local_append_refuses(self):
        self.push_out()
        self.imp()
        with roster.CompanyStore(self.local) as cs:
            cs.append([{"kind": "person", "body": {"id": "emp-late", "name": "Late", "kind": "employee",
                                                   "source": "test", "certainty": "stated"}}],
                      author="operator:test", operator=True)
        tcp.make_company(self.home)
        with self.assertRaises(ProjectError) as cm:
            companypush.confirm(self.home, self.out, transport=self.svc)
        self.assertEqual(cm.exception.code, "local_moved")
        self.assertTrue(self.local.exists())

    def test_an_imported_session_worker_defaults_is_bounded_at_use(self):
        """d2: a session-written worker.defaults travels as history; a host whose workers don't publish its lists
        refuses it at use (install.py calls check_worker_defaults), as on the host that wrote it."""
        policy = {"name": "worker.defaults", "allowed_models": ["model-x"], "allowed_claude": ["/opt/x/claude"],
                  "reason": "test", "source": "test"}
        with roster.CompanyStore(self.local) as cs:
            head = cs.head_seq()
            cs.backend.begin()
            cs.backend.insert_entry(head + 1, "co-wd", "b-wd", "policy", self.me, "run-old",
                                    "2026-11-18T00:00:00.000000Z", _canon(policy))
            cs._materialise(cs.backend)
            cs.backend.commit()
        self.push_out()
        self.imp()
        tcp.make_company(self.home)
        companypush.confirm(self.home, self.out, transport=self.svc)
        st = roster.company_state_for_home(self.home)
        defaults = authority.worker_defaults(st)
        self.assertIsNotNone(defaults)
        self.assertEqual(defaults["entry"], "co-wd")
        with self.assertRaises(authority.AuthorityError) as cm:
            authority.check_worker_defaults(self.root, st, defaults["models"], defaults["claude"])
        self.assertEqual(cm.exception.code, "bad_policy")


if __name__ == "__main__":
    unittest.main()
