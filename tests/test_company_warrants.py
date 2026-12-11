"""Storage P4b2: warrants in company mode (ruling b4 of event-77b35c56; ruling A of event-edb0b446 replaces b5).

Without Postgres: a session's warranted local write in company mode re-checks its delegation chain on the company
server inside the local transaction (POST /v1/company/recheck), never reading or creating a local company file. A
server refusal maps to the same codes and is audited at stage write; an unreachable server refuses (no mirror
fallback); the server's company head seq is written into the audit row (b4 addition) and the receipt.
Ruling A: in company mode a session's delegated project grant, project redact, company grant and company revoke are
refused on the host before anything is written (company_owner_only), naming why and the owner's relay CLI command;
single-box mode is unchanged.
With Postgres: the recheck route checks the run (runs_live, the token's), every chain delegation active, the chain is
the token's, the action is in it, and the parent link. The same four refusals against a live server leave
its grants and entries unchanged, and there is no token route for grant, revoke or redact (404/405).
"""

import contextlib
import io
import json
import os
import sqlite3
import unittest
from pathlib import Path
from unittest import mock

from synthetics import authority, projectmirror, projectservice, remoteproject, roster
from synthetics.projects import ProjectError, ProjectStore
from synthetics.store import Store

from synthetics.cli import main

from tests import test_authority as ta
from tests import test_company_project as tcp
from tests.pgcluster import PgDatabase
from tests.test_company_log import company_script, ops_company, person, root

TOKEN = tcp.TOKEN
RR = {"runtime.request": {"homes": ["employees"]}}


def retract(target):
    return {"kind": "retract", "body": {"target": target, "reason": "stop"}}


def child(parent, grantee, actions, scope):
    return {"kind": "delegation", "body": {"parent": parent, "grantee": grantee, "actions": list(actions),
                                           "scope": scope}}


# ---- without Postgres -------------------------------------------------------------------------------------------
class LocalWarrant(tcp.Home):
    """b4: a warranted local write (fenced_file, a Store target) re-checks on the server."""

    def setUp(self):
        super().setUp()
        self.ops = ops_company(self.temp.name, [[person(self.me, "Vesper"), person("david", "David", "human")],
                                                [root(self.me, ["runtime.request"], RR)]])
        self.addCleanup(self.ops.close)
        tcp.make_company(self.home)
        with mock.patch.object(remoteproject, "urllib_transport", company_script(self.ops.entries())), \
                Store(self.home) as store:
            projectmirror.drain(store, force=True)
        with Store(self.home) as s:
            self.run = s.run_begin()["id"]
        self.env = {authority.SESSION_ENV: self.run, authority.HOME_ENV: str(self.home)}
        self.warrant = authority.require("runtime.request", env=self.env, what="t")["warrant"]
        self.wrote = []

    def server(self, status=200, payload=None, down=False):
        script = tcp.Scripted({("POST", "/v1/company/recheck"): (status, payload if payload is not None
                                                                  else {"ok": True, "head_seq": 7})}, down=down)
        return mock.patch.object(remoteproject, "urllib_transport", script), script

    def rows(self, action):
        with Store(self.home) as s:
            return [a.get("data") or a for a in s.audit_list(50) if a["action"] == action]

    def write(self):
        self.wrote.append(1)
        return "wrote"

    def test_the_warrant_names_the_server_not_a_local_file(self):
        self.assertEqual(self.warrant["company"], "remote")
        self.assertIsNone(self.warrant["company_path"])

    def test_attach_never_opens_a_local_company_file_for_a_remote_warrant(self):
        # Even a remote warrant carrying a path (an old or hand-made one) must not ATTACH it: the log is on the server.
        stray = Path(self.temp.name) / "stray-company.sqlite3"
        w = dict(self.warrant, company_path=str(stray))
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        authority.attach(db, w)
        self.assertNotIn("w_co", {r[1] for r in db.execute("PRAGMA database_list")})
        self.assertFalse(stray.exists())
        authority.detach(db, w)

    def test_fenced_file_rechecks_on_the_server(self):
        patch, script = self.server()
        with patch:
            self.assertEqual(authority.fenced_file(self.warrant, self.write), "wrote")
        (call,) = script.calls
        self.assertEqual((call.method, call.path), ("POST", "/v1/company/recheck"))
        self.assertEqual(call.body, {"run": self.run, "chain": self.warrant["chain"], "action": "runtime.request"})
        self.assertFalse(roster.company_path(self.home.parent).exists())  # never read, never created

    def test_success_audits_the_company_seq(self):
        patch, _ = self.server()
        with patch:
            authority.fenced_file(self.warrant, self.write)
        (row,) = self.rows("authority.fenced")
        self.assertEqual((row["company_seq"], row["run"], row["delegation"]),
                         (7, self.run, self.warrant["delegation"]))
        self.assertEqual(authority.receipt(self.warrant)["company_seq"], 7)

    def test_server_refusals_map_and_write_nothing(self):
        for code in ("run_inactive", "delegation_retracted", "preset_inert", "not_delegated"):
            patch, _ = self.server(409, {"error": code, "message": "no"})
            with patch, self.assertRaises(authority.AuthorityError, msg=code) as cm:
                authority.fenced_file(self.warrant, self.write)
            self.assertEqual(cm.exception.code, code)
        self.assertEqual(self.wrote, [])
        refused = self.rows("authority.refused")
        self.assertEqual(sorted(r["code"] for r in refused),
                         ["delegation_retracted", "not_delegated", "preset_inert", "run_inactive"])
        self.assertTrue(all(r["stage"] == "write" for r in refused))
        self.assertEqual(self.rows("authority.fenced"), [])

    def test_unreachable_refuses_with_no_mirror_fallback(self):
        patch, _ = self.server(down=True)
        with patch, self.assertRaises(authority.AuthorityError) as cm:
            authority.fenced_file(self.warrant, self.write)
        self.assertEqual(cm.exception.code, "project_unreachable")
        self.assertEqual(self.wrote, [])
        self.assertFalse(roster.company_path(self.home.parent).exists())
        (row,) = self.rows("authority.refused")
        self.assertEqual((row["code"], row["stage"]), ("project_unreachable", "write"))
        self.assertEqual(self.rows("authority.fenced"), [])

    def test_an_answer_without_ok_refuses(self):
        for payload in ({}, {"ok": "yes", "head_seq": 3}, ["ok"]):
            patch, _ = self.server(200, payload)
            with patch, self.assertRaises(authority.AuthorityError, msg=payload) as cm:
                authority.fenced_file(self.warrant, self.write)
            self.assertEqual(cm.exception.code, "project_unreachable")
        self.assertEqual(self.wrote, [])

    def test_a_finished_local_run_refuses_before_any_call(self):
        with Store(self.home) as s:
            s.run_finish(self.run, "done")
        patch, script = self.server()
        with patch, self.assertRaises(authority.AuthorityError) as cm:
            authority.fenced_file(self.warrant, self.write)
        self.assertEqual(cm.exception.code, "run_inactive")
        self.assertEqual(script.calls, [])

    def test_a_store_target_rechecks_on_the_server(self):
        with Store(self.home) as s:
            ops = [s.launch_op_begin({"kind": "worker", "op": "restart", "label": "l%d" % i})["id"] for i in (1, 2)]
        patch, _ = self.server(409, {"error": "delegation_retracted", "message": "no"})
        with patch, Store(self.home) as s, self.assertRaises(authority.AuthorityError):
            authority.fenced(self.warrant, lambda: s.launch_op_settle(ops[0], "confirmed", warrant=self.warrant))
        with Store(self.home) as s:
            self.assertEqual(s._get("launch_ops", ops[0])["status"], "pending")  # rolled back
        patch, script = self.server()
        with patch, Store(self.home) as s:
            authority.fenced(self.warrant, lambda: s.launch_op_settle(ops[1], "confirmed", warrant=self.warrant))
            self.assertEqual(s._get("launch_ops", ops[1])["status"], "settled")
        self.assertEqual([c.path for c in script.calls], ["/v1/company/recheck"])
        self.assertFalse(roster.company_path(self.home.parent).exists())


GRANTS = ["project.grant", "project.redact", "company.grant"]
GRANT_SCOPE = {"project.grant": {"projects": ["p"], "max_mode": "write"}, "project.redact": {"projects": ["p"]},
               "company.grant": {"max_mode": "read"}}
OWNER_CLI = "python -m relay --pg-conninfo-file owner.conninfo "


def session_cli(home, run, *argv):
    """main() as a session of ``home`` (run ``run``): (exit code, stdout, stderr)."""
    environ = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
    environ.update({authority.SESSION_ENV: run, authority.HOME_ENV: str(home)})
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        code = main(["--home", str(home), *argv])
    return code, out.getvalue(), err.getvalue()


class OwnerOnlyCases:
    """Ruling A: the four delegated access changes, each refused in company mode with the owner's command."""

    def cases(self):
        me = self.me
        return [
            (["project", "grant", "p", "emp-x", "--mode", "read", "--by", me],
             OWNER_CLI + "project grant tenant-a p emp-x read"),
            (["project", "redact", "p", "entry-1", "--reason", "leak", "--by", me],
             OWNER_CLI + "project redact tenant-a p entry-1 --reason REASON"),
            (["roster", "company", "grant", "emp-x", "--mode", "read", "--by", me],
             OWNER_CLI + "company grant tenant-a emp-x read"),
            (["roster", "company", "revoke", "emp-x", "--by", me],
             OWNER_CLI + "company revoke tenant-a emp-x")]

    def assert_refused(self, run):
        for argv, command in self.cases():
            code, out, err = session_cli(self.home, run, *argv)
            self.assertNotEqual(code, 0, (argv, out))
            self.assertIn("company_owner_only", err, argv)
            self.assertIn("only the owner changes access", err, argv)
            self.assertIn(command, err, argv)
        with Store(self.home) as s:
            rows = [a["data"] for a in s.audit_list(200) if a["action"] == "authority.refused"]
            used = [a for a in s.audit_list(200) if a["action"] == "authority.used"]
        self.assertEqual(sorted(r["what"] for r in rows if r.get("code") == "company_owner_only"),
                         ["company grant", "company revoke", "project grant", "project redact"])
        self.assertEqual(used, [])  # refused before a warrant was even issued


class CompanyModeOwnerOnly(OwnerOnlyCases, tcp.Home):
    """No PG: the refusal happens on the host, and nothing is sent to a write route."""

    def setUp(self):
        super().setUp()
        self.ops = ops_company(self.temp.name, [[person(self.me, "Vesper"), person("emp-x", "X"),
                                                 person("david", "David", "human")],
                                                [root(self.me, GRANTS, GRANT_SCOPE)]])
        self.addCleanup(self.ops.close)
        tcp.make_company(self.home)
        self.script = company_script(self.ops.entries())
        self.script.answers[("GET", "/v1/project")] = (200, {"projects": ["p"], "heads": {
            "company": {"head_seq": self.ops.head_seq(), "redact_gen": 0, "last_at": None}}})
        patch = mock.patch.object(remoteproject, "urllib_transport", self.script)
        patch.start()
        self.addCleanup(patch.stop)
        with Store(self.home) as store:
            projectmirror.drain(store, force=True)
        with Store(self.home) as s:
            self.run = s.run_begin()["id"]

    def test_each_of_the_four_is_refused_with_the_owner_command(self):
        before = len(self.script.calls)
        self.assert_refused(self.run)
        writes = [c for c in self.script.calls[before:] if c.method != "GET"]
        self.assertEqual(writes, [])

    def test_an_unreadable_config_still_refuses_with_a_placeholder(self):
        with mock.patch.object(remoteproject, "load_config", side_effect=remoteproject.CompanyConfigError("bad")):
            with self.assertRaises(authority.AuthorityError) as cm:
                authority.company_owner_only({"owner": False, "id": self.me, "home": str(self.home),
                                              "run": self.run}, self.home, "company revoke", employee="emp-x")
        self.assertEqual(cm.exception.code, "company_owner_only")
        self.assertIn(OWNER_CLI + "company revoke TENANT emp-x", str(cm.exception))

    def test_the_owner_and_single_box_pass_the_check(self):
        authority.company_owner_only({"owner": True}, self.home, "project grant", project="p", employee="e", mode="r")
        os.unlink(self.home / "company.json")
        authority.company_owner_only({"owner": False, "id": self.me, "home": str(self.home), "run": self.run},
                                     self.home, "project grant", project="p", employee="e", mode="read")


class SingleBoxStillDelegates(unittest.TestCase):
    """Ruling A changes company mode only: on one box a session's delegated project grant and company grant work."""

    setUp, tearDown = ta.WarrantTest.setUp, ta.WarrantTest.tearDown
    cli, ok, refused, root_delegation, audit, grants, pgrant = (
        ta.WarrantTest.cli, ta.WarrantTest.ok, ta.WarrantTest.refused, ta.WarrantTest.root_delegation,
        ta.WarrantTest.audit, ta.WarrantTest.grants, ta.WarrantTest.pgrant)

    def test_delegated_grants_still_work(self):
        self.root_delegation()
        self.assertEqual(self.pgrant("codex", "rowan", "post")[0], 0)
        self.assertEqual(self.grants()[self.ids["rowan"]], "post")
        self.ok("codex", "roster", "company", "grant", self.ids["vesper"], "--mode", "read",
                "--by", self.ids["codex"], session="codex")
        self.assertFalse([r for r in self.audit("codex", "authority.refused")
                          if r["data"].get("code") == "company_owner_only"])


# ---- with Postgres ----------------------------------------------------------------------------------------------
class Server(PgDatabase, tcp.Home):
    def setUp(self):
        tcp.Home.setUp(self)
        self.pg_setup()
        self.co = projectservice.open_company(self.owner_dsn, "tenant-a", create=True)
        self.addCleanup(self.co.close)
        self.co.append([person(self.me, "Vesper"), person("emp-other", "Other"), person("emp-x", "X"),
                        person("david", "David", "human")], author="operator:test", operator=True)
        self.co.append([root(self.me, ["project.grant", "project.redact", "company.grant", "runtime.request"],
                             {"project.grant": {"projects": ["p"], "max_mode": "write"},
                              "project.redact": {"projects": ["p"]}, "company.grant": {"max_mode": "read"},
                              "runtime.request": {"homes": ["employees"]}})], author="operator:test", operator=True)
        self.root = self.co.entries()[-1]["id"]
        self.co.grant(self.me, "write", by="op")
        self.ops = ProjectStore(Path(self.temp.name) / "ops" / "p" / "memory.sqlite3", "p", backend=self.owner())
        self.addCleanup(self.ops.close)
        self.ops.grant(self.me, "write", by="op")
        self.start("run-1")

    def raw(self, method, path, body=None, employee=None, tenant="tenant-a"):
        return projectservice.dispatch(self.app_dsn, tenant, employee or self.me, method, path, {}, body)

    def start(self, run, employee=None):
        status, out = self.raw("POST", "/v1/runs/start", {"run": run, "host": "h"}, employee=employee)
        self.assertEqual(status, 200, out)

    def recheck(self, run="run-1", chain=None, action="runtime.request", employee=None):
        return self.raw("POST", "/v1/company/recheck", {"run": run, "chain": chain or [self.root], "action": action},
                        employee=employee)

    def owner_append(self, item):
        self.co.append([item], author="operator:test", operator=True)
        return self.co.entries()[-1]["id"]


class RecheckRoute(Server):
    def test_ok_returns_the_company_head(self):
        status, out = self.recheck()
        self.assertEqual((status, out), (200, {"ok": True, "head_seq": self.co.head_seq()}))

    def test_refusals(self):
        self.start("run-o", employee="emp-other")
        other = self.owner_append(root("emp-other", ["runtime.request"], RR))
        cases = [
            (dict(run="run-none"), "run_inactive", 409),
            (dict(run="run-o"), "run_inactive", 409),                       # another employee's run
            (dict(chain=[other]), "not_delegated", 403),                     # chain[0] is not the token's
            (dict(action="limit.raise"), "not_delegated", 403),              # action not in the delegation
            (dict(chain=["dlg-nope"]), "delegation_retracted", 409),
            (dict(chain=[]), "bad_request", 400)]
        for kw, code, want in cases:
            status, out = self.recheck(**kw) if kw.get("chain") != [] else self.raw(
                "POST", "/v1/company/recheck", {"run": "run-1", "chain": [], "action": "runtime.request"})
            self.assertEqual((out.get("error"), status), (code, want), kw)

    def test_a_retracted_root_and_its_child(self):
        kid = self.owner_append(child(self.root, self.me, ["runtime.request"], RR))
        self.assertEqual(self.recheck(chain=[kid, self.root])[0], 200)
        self.owner_append(retract(self.root))
        for chain in ([self.root], [kid, self.root]):
            status, out = self.recheck(chain=chain)
            self.assertEqual(out.get("error"), "delegation_retracted", chain)

    def test_the_parent_link_must_hold(self):
        other = self.owner_append(root("emp-other", ["runtime.request"], RR))
        status, out = self.recheck(chain=[self.root, other])
        self.assertEqual(out.get("error"), "not_delegated")

    def test_an_ended_run(self):
        self.raw("POST", "/v1/runs/end", {"run": "run-1"})
        self.assertEqual(self.recheck()[1].get("error"), "run_inactive")

    def test_recheck_is_post_only(self):
        for method in ("GET", "PUT", "DELETE"):
            status, out = self.raw(method, "/v1/company/recheck", {"run": "run-1", "chain": [self.root],
                                                                   "action": "runtime.request"})
            self.assertEqual((status, out.get("error")), (405, "method_not_allowed"), method)


class NoAccessRoutes(Server):
    """Ruling A: the server has no token route that changes access. Adding one needs a ruling (B is its own slice)."""

    def test_grant_revoke_redact_routes_are_gone(self):
        w = {"warrant": {"run": "run-1", "chain": [self.root], "action": "project.grant"}}
        for path, body in (("/v1/project/p/grant", dict(w, employee="emp-x", mode="read")),
                           ("/v1/project/p/revoke", dict(w, employee="emp-x")),
                           ("/v1/project/p/redact", dict(w, entry="e-1", reason="r")),
                           ("/v1/company/grant", dict(w, employee="emp-x", mode="read")),
                           ("/v1/company/revoke", dict(w, employee="emp-x"))):
            status, out = self.raw("POST", path, body)
            self.assertIn(status, (404, 405), (path, out))
        self.assertIsNone(self.ops.grant_mode("emp-x"))
        self.assertIsNone(self.co.grant_mode("emp-x"))


class EndToEnd(Server):
    """A host in company mode: require reads the mirror, the write lands on the server under the server's check."""

    def setUp(self):
        super().setUp()
        self.svc = tcp.Service(self.app_dsn, {TOKEN: ("tenant-a", self.me)})
        tcp.make_company(self.home)
        patch = mock.patch.object(remoteproject, "urllib_transport", self.svc)
        patch.start()
        self.addCleanup(patch.stop)
        with Store(self.home) as store:
            projectmirror.drain(store, force=True)

    def test_the_four_refusals_against_a_live_server_change_nothing(self):
        refuse = type("R", (OwnerOnlyCases,), {})()
        refuse.me, refuse.home = self.me, self.home
        refuse.assertNotEqual, refuse.assertIn, refuse.assertEqual = self.assertNotEqual, self.assertIn, self.assertEqual
        with Store(self.home) as s:
            run = s.run_begin()["id"]
        self.start(run)
        entries, project_head = len(self.co.entries()), self.ops.head_seq()
        refuse.assert_refused(run)
        self.assertIsNone(self.ops.grant_mode("emp-x"))
        self.assertIsNone(self.co.grant_mode("emp-x"))
        self.assertEqual((len(self.co.entries()), self.ops.head_seq()), (entries, project_head))

    def test_a_session_fenced_file_with_a_live_server_run(self):
        with Store(self.home) as s:
            run = s.run_begin()["id"]
        self.start(run)
        env = {authority.SESSION_ENV: run, authority.HOME_ENV: str(self.home)}
        w = authority.require("runtime.request", env=env, what="t")["warrant"]
        self.assertEqual(authority.fenced_file(w, lambda: "ok"), "ok")
        self.assertEqual(w["company_seq"], self.co.head_seq())
        self.owner_append(retract(self.root))
        with self.assertRaises(authority.AuthorityError) as cm:
            authority.fenced_file(w, lambda: "no")
        self.assertEqual(cm.exception.code, "delegation_retracted")


if __name__ == "__main__":
    unittest.main()
