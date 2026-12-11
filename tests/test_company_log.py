"""Storage P4b1: the company log on the company server (rulings b1-b3, b7 of event-77b35c56).

Without Postgres: a host with company log entries is never put in company mode (b7, until `roster company push` moves it, P4d);
company mode reads the company roster from the host mirror and never from the local file, with a stale marker that
authority.require shows in its audit rows and refusal text (b2); the RemoteCompany client refuses operator appends,
warrants and unfenced writes before any call; owner writes from a company-mode host are refused (they are the relay
CLI's); a preset root is inert in company mode and the preset command is refused (H3); `authority delegate --export`
verifies a root's sources on this host and writes it with verified_on, appending nothing (H1).
With Postgres (tests/pgcluster.py): /v1/company routes through projectservice.dispatch as the relay routes them:
tenant-wide read, grant + runs_live fence for writes, the token's author, no operator from a token, worker.defaults
and preset roots refused (H2, H3), an operator root needs verified_on (H1), heads carry the company log, and the drain
mirrors it so the host fold equals the server's.
"""

import contextlib
import io
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import authority, capture, projectmirror, projectservice, remoteproject, roster
from synthetics.cli import main
from synthetics.projects import ProjectError
from synthetics.store import Store

from tests import test_company_project as tcp
from tests.pgcluster import PgDatabase

TOKEN = tcp.TOKEN
KEY = b"f" * 64
AUTH = {"channel": "fieldpost", "at": "2026-12-10T00:00:00Z"}


def person(pid, name=None, kind="employee"):
    return {"kind": "person", "body": {"id": pid, "name": name or pid, "kind": kind, "source": "test",
                                       "certainty": "stated"}}


def root(grantee, actions, scope, verified_on="host:/root/home", sources=None):
    body = {"grantee": grantee, "actions": list(actions), "scope": scope,
            "sources": sources or [{"event": "event-1", "excerpt": "words", "auth": AUTH}]}
    if verified_on is not None:
        body["verified_on"] = verified_on
    return {"kind": "delegation", "body": body}


def preset_root(grantee):
    src = {"kind": authority.OWNER_SETUP, "auth": {"owner_setup": True}, "argv": ["setup"], "user": "u",
           "home": "/nowhere", "owner": "david", "humans_sha256": "0" * 64, "at": "2026-12-10T00:00:00Z"}
    return {"kind": "delegation", "body": {"grantee": grantee, "actions": ["runtime.request"],
                                           "scope": {"runtime.request": {"homes": ["employees"]}},
                                           "sources": [src]}}


def ops_company(tmp, batches):
    """A local company log written as the owner, standing in for the server's rows (no-PG tests)."""
    cs = roster.CompanyStore(Path(tmp) / "ops-company" / "memory.sqlite3")
    for b in batches:
        cs.append(b, author="operator:test", operator=True)
    return cs


def company_script(entries, extra=None):
    head = entries[-1]["seq"] if entries else 0
    answers = {("GET", "/v1/project"): (200, {"projects": [], "heads": {
                   "company": {"head_seq": head, "redact_gen": 0, "last_at": None}}}),
               ("GET", "/v1/company/entries"): (200, {"entries": entries, "head_seq": head})}
    answers.update(extra or {})
    return tcp.Scripted(answers)


# ---- without Postgres -------------------------------------------------------------------------------------------
class Unmigrated(tcp.Home):
    """b7: until P4d (`roster company push`), a host whose company log has entries is never put in company mode."""

    def test_local_entries_refuse_company_mode_everywhere(self):
        with roster.CompanyStore(roster.company_path(self.home.parent)) as cs:
            cs.append([person("emp-a")], author="operator:test", operator=True)
        tcp.make_company(self.home)
        with self.assertRaises(remoteproject.CompanyConfigError) as cm:
            remoteproject.load_config(self.home)
        self.assertEqual(cm.exception.code, "company_unmigrated")
        self.assertIn("roster company push --out", str(cm.exception))
        self.assertIn("1 entr", str(cm.exception))
        with mock.patch.object(remoteproject, "urllib_transport", tcp.Scripted()) as t, Store(self.home) as store:
            with self.assertRaises(ProjectError) as cm:
                capture.open_project(store, "p")
            self.assertEqual(cm.exception.code, "company_unmigrated")
            with self.assertRaises(ProjectError) as cm:
                roster.company_state_for_home(self.home)
            self.assertEqual(cm.exception.code, "company_unmigrated")
            self.assertEqual(t.calls, [])

    def test_an_empty_or_missing_local_log_is_allowed(self):
        tcp.make_company(self.home)
        self.assertIsNotNone(remoteproject.load_config(self.home))
        roster.CompanyStore(roster.company_path(self.home.parent)).close()  # a file with no entries
        self.assertTrue(roster.company_path(self.home.parent).exists())
        self.assertIsNotNone(remoteproject.load_config(self.home))


class MirrorReads(tcp.Home):
    """b2: company mode reads the roster from the host mirror, never the local file, and says how fresh it is."""

    def setUp(self):
        super().setUp()
        self.ops = ops_company(self.temp.name, [[person(self.me, "Vesper"), person("david", "David", "human")]])
        self.addCleanup(self.ops.close)

    def drain(self, now=None, script=None):
        with mock.patch.object(remoteproject, "urllib_transport", script or company_script(self.ops.entries())), \
                Store(self.home) as store:
            return projectmirror.drain(store, force=True, now=now)

    def test_single_box_reads_the_local_log_with_no_marker(self):
        with roster.CompanyStore(roster.company_path(self.home.parent)) as cs:
            cs.append([person("emp-a")], author="operator:test", operator=True)
        st = roster.company_state_for_home(self.home)
        self.assertEqual(sorted(st["people"]), ["emp-a"])
        self.assertNotIn("mirror", st)

    def test_company_mode_reads_the_mirror(self):
        tcp.make_company(self.home)
        old = os.umask(0o022)  # the files are 0600 whatever the engine's umask
        try:
            out = self.drain()
        finally:
            os.umask(old)
        self.assertEqual(out["company"], "updated")
        st = roster.company_state_for_home(self.home)
        self.assertEqual(sorted(st["people"]), ["david", self.me])
        self.assertFalse(st["mirror"]["stale"])
        self.assertEqual(st["mirror"]["head_seq"], 2)
        self.assertFalse(roster.company_path(self.home.parent).exists())  # nothing local was made
        people = self.home.parent / "company" / "people"
        self.assertTrue(any(p.name.endswith(".md") for p in people.iterdir()))
        self.assertEqual(os.stat(self.home.parent / "company" / projectmirror.MIRROR_FILE).st_mode & 0o077, 0)
        self.assertEqual(self.drain()["company"], "unchanged")

    def test_mirror_fold_equals_the_owner_fold(self):
        tcp.make_company(self.home)
        self.drain()
        st = roster.company_state_for_home(self.home)
        st.pop("mirror")
        self.assertEqual(st, self.ops.state())

    def test_incremental(self):
        tcp.make_company(self.home)
        self.drain()
        self.ops.append([person("emp-b")], author="operator:test", operator=True)
        self.assertEqual(self.drain()["company"], "updated")
        self.assertIn("emp-b", roster.company_state_for_home(self.home)["people"])

    def test_never_synced_is_empty_and_stale(self):
        tcp.make_company(self.home)
        st = roster.company_state_for_home(self.home)
        self.assertEqual(st["people"], {})
        self.assertEqual(st["mirror"], {"synced_at": None, "head_seq": 0, "stale": True})

    def test_an_old_sync_is_stale(self):
        tcp.make_company(self.home)
        old = datetime.now(timezone.utc) - timedelta(seconds=projectmirror.COMPANY_STALE_AFTER + 60)
        self.drain(now=old)
        st = roster.company_state_for_home(self.home)
        self.assertTrue(st["mirror"]["stale"])
        self.assertIn(self.me, st["people"])  # stale is still read, and said

    def test_unreachable_keeps_the_mirror(self):
        tcp.make_company(self.home)
        self.drain()
        self.assertEqual(self.drain(script=tcp.Scripted(down=True)), {"error": "project_unreachable"})
        self.assertIn(self.me, roster.company_state_for_home(self.home)["people"])

    def test_a_local_company_file_is_never_written_by_the_drain(self):
        tcp.make_company(self.home)
        self.drain()
        self.assertFalse(roster.company_path(self.home.parent).exists())


class RemoteCompanyClient(tcp.Home):
    def setUp(self):
        super().setUp()
        tcp.make_company(self.home)
        self.script = tcp.Scripted({("POST", "/v1/company/append"): (200, {"ids": ["co-1"], "head_seq": 1})})
        self.rc = remoteproject.RemoteCompany(remoteproject.load_config(self.home), me=self.me,
                                              transport=self.script)

    def test_refusals_before_any_call(self):
        cases = [(dict(operator=True, run="run-1", fence="x"), "operator_only"),
                 (dict(warrant={"run": "run-1"}, run="run-1", fence="x"), "company_unsupported"),
                 (dict(run=None, fence="x"), "run_required"),
                 (dict(run="run-1", fence=None), "run_required")]
        for kw, code in cases:
            with self.assertRaises(ProjectError, msg=kw) as cm:
                self.rc.append([person("emp-x")], author=self.me, **kw)
            self.assertEqual(cm.exception.code, code, kw)
        with self.assertRaises(ProjectError) as cm:
            self.rc.append([person("emp-x")], author="emp-other", run="run-1", fence="x")
        self.assertEqual(cm.exception.code, "author_mismatch")
        for op in ("grant", "revoke", "redact"):
            with self.assertRaises(ProjectError) as cm:
                getattr(self.rc, op)("x")
            self.assertEqual(cm.exception.code, "operator_only")
        self.assertEqual(self.script.calls, [])

    def test_a_session_append_goes_to_the_company_route(self):
        self.rc.append([person("emp-x")], author=self.me, run="run-1", fence="x", key="k1")
        (call,) = self.script.calls
        self.assertEqual((call.method, call.path), ("POST", "/v1/company/append"))
        self.assertEqual((call.body["run"], call.body["key"], call.body["fenced"]), ("run-1", "k1", True))

    def test_render_is_the_drains(self):
        self.assertIsNone(self.rc.render())
        self.assertEqual(self.script.calls, [])

    def test_open_company_picks_the_mode(self):
        self.assertIsInstance(roster.open_company(self.home), remoteproject.RemoteCompany)
        single = self.home.parent / "single"
        with Store(single) as s:
            s.initialize("S", "x")
        with roster.open_company(single) as cs:
            self.assertIsInstance(cs, roster.CompanyStore)


class Cli(tcp.Home):
    def cli(self, *argv, env=None):
        environ = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        environ.update(env or {})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(["--home", str(self.home), *argv])
        return code, out.getvalue(), err.getvalue()


class OwnerWritesOnACompanyHost(Cli):
    def test_owner_roster_put_is_refused_and_nothing_is_written(self):
        tcp.make_company(self.home)
        with mock.patch.object(remoteproject, "urllib_transport", tcp.Scripted()) as t:
            code, out, err = self.cli("roster", "company", "put", "emp-x", "--name", "X", "--kind", "employee",
                                      "--by", "operator", "--source", "test")
        self.assertNotEqual(code, 0, out)
        self.assertIn("operator_only", err)
        self.assertIn("relay", err)
        self.assertFalse(roster.company_path(self.home.parent).exists())
        self.assertEqual([c for c in t.calls if c.method == "POST"], [])

    def test_owner_import_is_refused_and_writes_no_local_log(self):
        src = Path(self.temp.name) / "co.jsonl"
        with roster.CompanyStore(Path(self.temp.name) / "x" / "memory.sqlite3") as cs:
            cs.append([person("emp-a")], author="operator:test", operator=True)
            src.write_text(cs.export_path.read_text())
        tcp.make_company(self.home)
        code, out, err = self.cli("roster", "company", "import", str(src))
        self.assertNotEqual(code, 0, out)
        self.assertIn("operator_only", err)
        self.assertFalse(roster.company_path(self.home.parent).exists())

    def test_hire_and_retire_are_refused_before_anything_is_made(self):
        from synthetics import hire
        tcp.make_company(self.home)
        before = sorted(p.name for p in self.home.parent.iterdir())
        with Store(self.home) as store:
            for fn, args in ((hire.hire, {"name": "New", "role": "r"}), (hire.retire, {"employee": "x",
                                                                                       "reason": "r"})):
                with self.assertRaises(hire.HireError) as cm:
                    fn(store, "run-1", args)
                self.assertEqual(cm.exception.code, "company_unsupported", fn.__name__)
        self.assertEqual(sorted(p.name for p in self.home.parent.iterdir()), before)

    def test_preset_is_refused_in_company_mode(self):
        tcp.make_company(self.home)
        with mock.patch.object(remoteproject, "urllib_transport", tcp.Scripted()) as t:
            code, out, err = self.cli("authority", "preset", "super", "--yes")
        self.assertNotEqual(code, 0, out)
        self.assertIn("company_unsupported", err)
        self.assertEqual([c for c in t.calls if c.method == "POST"], [])


class PresetInert(unittest.TestCase):
    def test_a_preset_root_is_inert_in_a_company_fold(self):
        entries = [{"seq": 1, "id": "co-1", "batch": "b", "kind": "delegation", "author": "operator:setup",
                    "run": None, "at": "", "body": dict(preset_root("emp-a")["body"],
                                                        scope={"runtime.request": {"homes": ["employees"]}})}]
        state = roster.company_fold(entries)
        state["mirror"] = {"synced_at": "2026-12-10T00:00:00.000000Z", "head_seq": 1, "stale": False}
        why = authority.preset_inert(state, entries[0]["body"]["sources"][0], 1)
        self.assertIn("company mode", why)
        self.assertIsNone(authority.covering(state, "emp-a", "runtime.request", lambda sc: True))


class ExportRoot(Cli):
    """H1: the owner verifies a root's sources on the host holding the event; the relay CLI appends the file."""

    def setUp(self):
        super().setUp()
        capture.write_humans(self.home, {"default_human": "david", "senders": ["david"],
                                         "channel_prefixes": ["fieldpost"],
                                         "operators": {"senders": ["codex-desktop"], "source_prefixes": []}})
        with Store(self.home) as s:
            s.channel_register("fieldpost", Store.credential_hash(KEY), ["fieldpost"], "test", routes=["david"])
            self.ev = s.feed("david", "Sure: you may restart workers.", source="fieldpost", external_id="a",
                             credential=KEY)["id"]
            self.ev_sec = s.feed("codex-desktop", "you may restart workers", source="fieldpost", external_id="b",
                                 credential=KEY)["id"]
        tcp.make_company(self.home)
        self.out = Path(self.temp.name) / "root.json"

    def export(self, ev, excerpt="you may restart workers", env=None):
        return self.cli("authority", "delegate", "--grantee", self.me, "--action", "runtime.request",
                        "--scope", json.dumps({"runtime.request": {"homes": ["employees"]}}),
                        "--source", ev, "--excerpt", excerpt, "--by", "david", "--export", str(self.out), env=env)

    def test_export_writes_verified_on_and_appends_nothing(self):
        old = os.umask(0o022)
        try:
            with mock.patch.object(remoteproject, "urllib_transport", tcp.Scripted()) as t:
                code, out, err = self.export(self.ev)
        finally:
            os.umask(old)
        self.assertEqual(code, 0, err)
        body = json.loads(self.out.read_text())
        self.assertEqual(os.stat(self.out).st_mode & 0o077, 0)
        self.assertEqual(body["grantee"], self.me)
        self.assertEqual(body["sources"][0]["event"], self.ev)
        self.assertTrue(body["sources"][0]["auth"])
        self.assertIn(str(self.home.resolve()), body["verified_on"])
        self.assertNotIn("parent", body)
        self.assertEqual(t.calls, [])
        self.assertFalse(roster.company_path(self.home.parent).exists())

    def test_export_still_verifies(self):
        for ev, excerpt, code_name in ((self.ev_sec, "you may restart workers", "not_human_source"),
                                       (self.ev, "not in the message", "excerpt_mismatch")):
            code, out, err = self.export(ev, excerpt)
            self.assertNotEqual(code, 0, out)
            self.assertIn(code_name, err)
            self.assertFalse(self.out.exists())

    def test_export_is_owner_only(self):
        with Store(self.home) as s:
            run = s.run_begin()["id"]
        code, out, err = self.export(self.ev, env={authority.SESSION_ENV: run, authority.HOME_ENV: str(self.home)})
        self.assertNotEqual(code, 0, out)
        self.assertIn("root_requires_owner", err)
        self.assertFalse(self.out.exists())


class RequireShowsTheMirror(tcp.Home):
    """b2 condition: wherever authority.require reads the mirror, its audit row and refusal text say so."""

    def setUp(self):
        super().setUp()
        self.ops = ops_company(self.temp.name, [[person(self.me, "Vesper"), person("david", "David", "human")],
                                                [root(self.me, ["runtime.request"],
                                                      {"runtime.request": {"homes": ["employees"]}})]])
        self.addCleanup(self.ops.close)
        tcp.make_company(self.home)
        with Store(self.home) as s:
            self.run = s.run_begin()["id"]
        self.env = {authority.SESSION_ENV: self.run, authority.HOME_ENV: str(self.home)}

    def drain(self, now=None):
        with mock.patch.object(remoteproject, "urllib_transport", company_script(self.ops.entries())), \
                Store(self.home) as store:
            projectmirror.drain(store, force=True, now=now)

    def rows(self, action):
        with Store(self.home) as s:
            return [a for a in s.audit_list(50) if a["action"] == action]

    def test_used_row_carries_the_mirror(self):
        self.drain()
        res = authority.require("runtime.request", env=self.env, what="t")
        self.assertIsNotNone(res["delegation"])
        (row,) = self.rows("authority.used")
        data = row.get("data") or row
        self.assertEqual(data["company_mirror"]["stale"], False)
        self.assertTrue(data["company_mirror"]["synced_at"])

    def test_refusal_text_and_row_say_stale(self):
        self.drain(now=datetime.now(timezone.utc) - timedelta(seconds=projectmirror.COMPANY_STALE_AFTER + 60))
        with self.assertRaises(authority.AuthorityError) as cm:
            authority.require("limit.raise", env=self.env, what="t")
        self.assertEqual(cm.exception.code, "not_delegated")
        self.assertIn("host mirror", str(cm.exception))
        self.assertIn("stale", str(cm.exception))
        (row,) = self.rows("authority.refused")
        data = row.get("data") or row
        self.assertTrue(data["company_mirror"]["stale"])

    def test_single_box_rows_have_no_mirror(self):
        os.unlink(self.home / "company.json")
        with roster.CompanyStore(roster.company_path(self.home.parent)) as cs:
            for e in self.ops.entries():
                cs.append([{"kind": e["kind"], "body": e["body"]}], author="operator:test", operator=True)
        authority.require("runtime.request", env=self.env, what="t")
        (row,) = self.rows("authority.used")
        self.assertNotIn("company_mirror", row.get("data") or row)


# ---- with Postgres ----------------------------------------------------------------------------------------------
class Server(PgDatabase, tcp.Home):
    def setUp(self):
        tcp.Home.setUp(self)
        self.pg_setup()
        self.co = projectservice.open_company(self.owner_dsn, "tenant-a", create=True)
        self.addCleanup(self.co.close)
        self.co.append([person(self.me, "Vesper"), person("emp-other", "Other"), person("david", "David", "human")],
                       author="operator:test", operator=True)
        self.co.grant(self.me, "write", by="op")
        self.svc = tcp.Service(self.app_dsn, {TOKEN: ("tenant-a", self.me), "tok-other": ("tenant-a", "emp-other"),
                                              "tok-b": ("tenant-b", self.me)})
        tcp.make_company(self.home)
        self.cfg = remoteproject.load_config(self.home)
        patch = mock.patch.object(remoteproject, "urllib_transport", self.svc)
        patch.start()
        self.addCleanup(patch.stop)

    def raw(self, method, path, body=None, query=None, employee=None, tenant="tenant-a"):
        return projectservice.dispatch(self.app_dsn, tenant, employee or self.me, method, path, query or {}, body)

    def start(self, run, employee=None):
        status, out = self.raw("POST", "/v1/runs/start", {"run": run, "host": "h"}, employee=employee)
        self.assertEqual(status, 200, out)

    def append(self, batch, run="run-1", employee=None, **extra):
        body = {"batch": batch, "run": run, "fenced": True, **extra}
        return self.raw("POST", "/v1/company/append", body, employee=employee)


class ServerRoutes(Server):
    def test_every_tenant_token_reads(self):
        for emp in (self.me, "emp-other", "emp-nobody"):
            status, st = self.raw("GET", "/v1/company/state", employee=emp)
            self.assertEqual(status, 200, emp)
            self.assertEqual(sorted(st["people"]), ["david", "emp-other", self.me])
            status, page = self.raw("GET", "/v1/company/entries", query={"after": "0"}, employee=emp)
            self.assertEqual((status, page["head_seq"], len(page["entries"])), (200, 3, 3))
            status, meta = self.raw("GET", "/v1/company", employee=emp)
            self.assertEqual((status, meta["may_read"], meta["head_seq"]), (200, True, 3))

    def test_a_tenant_without_a_company_log(self):
        status, out = self.raw("GET", "/v1/company/state", tenant="tenant-b")
        self.assertEqual((status, out["error"]), (404, "unknown_project"))

    def test_heads_carry_the_company_log_for_every_token(self):
        for emp in (self.me, "emp-other"):
            status, out = self.raw("GET", "/v1/project", employee=emp)
            self.assertEqual(status, 200)
            self.assertNotIn("company", out["projects"])
            self.assertEqual(out["heads"]["company"]["head_seq"], 3)

    def test_a_fenced_write_by_the_token(self):
        self.start("run-1")
        status, out = self.append([person("emp-new", "New")], key="k1")
        self.assertEqual(status, 200, out)
        e = self.co.entries()[-1]
        self.assertEqual((e["author"], e["run"], e["body"]["id"]), (self.me, "run-1", "emp-new"))

    def test_write_refusals(self):
        self.start("run-1")
        self.start("run-o", employee="emp-other")
        cases = [
            (dict(run=None), 400, "run_required"),
            (dict(fenced=False), 400, "run_required"),
            (dict(run="run-gone"), 409, "run_inactive"),
            (dict(run="run-o"), 409, "run_inactive"),  # another employee's run
            (dict(author="emp-other"), 403, "author_mismatch"),
            (dict(operator=True), 403, "operator_only"),
        ]
        for extra, status, code in cases:
            got = self.append([person("emp-new")], **extra)
            self.assertEqual((got[0], got[1].get("error")), (status, code), extra)
        got = self.append([person("emp-new")], run="run-o", employee="emp-other")
        self.assertEqual((got[0], got[1]["error"]), (403, "no_grant"))
        self.assertEqual(self.co.head_seq(), 3)

    def test_h2_worker_defaults_by_a_token_is_refused(self):
        self.co.append([root(self.me, ["worker.manage"], {"worker.manage": {"homes": ["employees"], "ops": ["*"]}})],
                       author="operator:test", operator=True)
        self.start("run-1")
        body = {"name": "worker.defaults", "reason": "r", "allowed_models": ["m"], "allowed_claude": ["/c"]}
        got = self.append([{"kind": "policy", "body": body}])
        self.assertEqual((got[0], got[1]["error"]), (403, "operator_only"))
        self.assertIn("worker", got[1]["message"])

    def test_h3_a_preset_root_is_refused_even_from_the_owner(self):
        with self.assertRaises(ProjectError) as cm:
            self.co.append([preset_root(self.me)], author="operator:setup", operator=True)
        self.assertEqual(cm.exception.code, "company_unsupported")

    def test_h1_an_owner_root_needs_verified_on(self):
        scope = {"runtime.request": {"homes": ["employees"]}}
        with self.assertRaises(ProjectError) as cm:
            self.co.append([root(self.me, ["runtime.request"], scope, verified_on=None)],
                           author="operator:test", operator=True)
        self.assertEqual(cm.exception.code, "unverified_root")
        out = self.co.append([root(self.me, ["runtime.request"], scope)], author="operator:test", operator=True)
        d = self.co.state()["delegations"][out["ids"][0]]
        self.assertEqual(d["verified_on"], "host:/root/home")

    def test_check_exported_root(self):
        good = root(self.me, ["runtime.request"], {"runtime.request": {"homes": ["employees"]}})["body"]
        self.assertEqual(projectservice.check_exported_root(dict(good)), good)
        # dict(good, parent=...) is refused as an extra key: "parent" is not in ROOT_KEYS (P4c dropped the separate
        # parent clause, which no input could reach: P4b1 mutant s12 was equivalent).
        for bad in (dict(good, parent="co-1"), dict(good, parent=None), {k: v for k, v in good.items() if k != "verified_on"},
                    dict(good, sources=[]), dict(good, sources=[{"event": "e", "excerpt": "x"}]), []):
            with self.assertRaises(ProjectError, msg=bad):
                projectservice.check_exported_root(bad)


class ServerMirror(Server):
    def drain(self):
        with Store(self.home) as store:
            return projectmirror.drain(store, force=True)

    def test_the_host_fold_equals_the_servers(self):
        self.assertEqual(self.drain()["company"], "updated")
        st = roster.company_state_for_home(self.home)
        st.pop("mirror")
        self.assertEqual(st, self.co.state())

    def test_a_session_write_through_remote_company_reaches_the_mirror(self):
        self.start("run-1")
        rc = remoteproject.RemoteCompany(self.cfg, me=self.me, transport=self.svc)
        rc.append([person("emp-new", "New")], author=self.me, run="run-1", fence="x")
        self.drain()
        self.assertIn("emp-new", roster.company_state_for_home(self.home)["people"])


if __name__ == "__main__":
    unittest.main()
