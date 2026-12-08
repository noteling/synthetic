"""Distribution D2c-1 (reviews/distribution/P0-r1-addendum.md; Codex rulings B2, C5, C7, C8, event-3f4b2803): the
owner's 'super' preset is one owner_setup root delegation, written only by the owner actor, in effect only while the
host has a single owner (re-checked at every use and at the write), revocable with one command, and listed by
doctor with its last audited uses."""
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import authority, capture, doctor
from synthetics.cli import main
from synthetics.projects import ProjectError
from synthetics.roster import CompanyStore, company_path
from synthetics.store import Store

HUMANS = {"default_human": "alex", "senders": ["alex"], "channel_prefixes": ["postern:"]}


class PresetCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.homes, self.ids, self.runs = {}, {}, {}
        for name in ("ada", "bob"):
            home = self.root / name
            with Store(home) as s:
                self.ids[name] = s.initialize(name.title(), "helper")["id"]
            self.homes[name] = home
        capture.write_humans(self.homes["ada"], HUMANS)
        for name, pid in self.ids.items():
            self.ok("ada", "roster", "company", "put", pid, "--kind", "employee", "--name", name.title(),
                    "--by", "alex", "--source", "test")
        self.ok("ada", "roster", "company", "put", "alex", "--kind", "human", "--name", "Alex", "--by", "alex",
                "--source", "test")
        for name, home in self.homes.items():
            with Store(home) as s:
                self.runs[name] = s.run_begin()["id"]

    # ---- helpers ----
    def env(self, session=None):
        environ = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        if session:
            environ[authority.SESSION_ENV] = self.runs[session]
            environ[authority.HOME_ENV] = str(self.homes[session])
        return environ

    def cli(self, home, *argv, session=None):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env(session), clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(["--home", str(self.homes.get(home, home)), *argv])
        text = out.getvalue()
        return code, (json.loads(text) if text.strip().startswith(("{", "[")) else text), err.getvalue()

    def ok(self, home, *argv, **kw):
        code, out, err = self.cli(home, *argv, **kw)
        self.assertEqual(code, 0, err)
        return out

    def refused(self, code_name, home, *argv, **kw):
        code, out, err = self.cli(home, *argv, **kw)
        self.assertNotEqual(code, 0, out)
        self.assertIn(code_name, err)
        return err

    def grant(self):
        out = self.ok("ada", "authority", "preset", "super", "--yes")
        self.assertEqual(out["state"], "done")
        return out["preset"]

    def delegations(self):
        return self.ok("ada", "authority", "show")

    def audit(self, name, action):
        with Store(self.homes[name]) as s:
            return [a for a in s.audit_list(500) if a["action"] == action]

    def check_bob(self, session="ada"):
        return self.cli("ada", "authority", "check", "worker.manage", "--target-home", str(self.homes["bob"]),
                        "--item", "restart", session=session)

    def company(self):
        return CompanyStore(company_path(self.root))

    def preset_body(self, **source):
        with mock.patch.dict(os.environ, self.env(), clear=True):
            src = authority.owner_setup_source(self.homes["ada"], ["test"])
        src.update(source)
        return {"grantee": self.ids["ada"], "actions": sorted(authority.PRESET_SUPER),
                "scope": authority.PRESET_SUPER, "sources": [src]}


class GrantTests(PresetCase):
    def test_preset_covers_every_catalogue_action(self):
        # Static: a new catalogue action must be placed in (or deliberately kept out of) the preset.
        self.assertEqual(set(authority.PRESET_SUPER), set(authority.CATALOGUE))
        authority.parse_scope(sorted(authority.PRESET_SUPER), authority.PRESET_SUPER, max_usd=None)

    def test_super_needs_yes_and_the_refusal_is_the_plain_warning(self):
        err = self.refused("not_confirmed", "ada", "authority", "preset", "super")
        for words in ("every action the owner can delegate", "hire new employees", "retire employees", "never deleted",
                      "read other employees' memory", "not sandboxed", "one owner", authority.PRESET_REVOKE):
            self.assertIn(words, err)
        self.assertEqual(self.delegations(), [])

    def test_super_writes_one_owner_setup_root_and_is_idempotent(self):
        pid = self.grant()
        shown = self.delegations()
        self.assertEqual([d["id"] for d in shown], [pid])
        d = shown[0]
        self.assertEqual(d["grantee"], self.ids["ada"])
        self.assertEqual(sorted(d["actions"]), sorted(authority.CATALOGUE))
        self.assertIsNone(d["parent"])
        self.assertEqual(len(d["sources"]), 1)
        src = d["sources"][0]
        self.assertEqual(set(src), set(authority.OWNER_SETUP_KEYS))
        self.assertEqual((src["kind"], src["auth"], src["owner"], src["home"]),
                         ("owner_setup", "owner_setup", "alex", str(self.homes["ada"])))
        self.assertEqual(src["humans_sha256"],
                         hashlib.sha256(capture.humans_path(self.homes["ada"]).read_bytes()).hexdigest())
        again = self.ok("ada", "authority", "preset", "super", "--yes")
        self.assertEqual((again["state"], again["preset"]), ("already", pid))
        self.assertEqual(len(self.delegations()), 1)
        self.assertTrue(self.audit("ada", "authority.preset"))

    def test_session_uses_the_preset_over_another_employee_home_and_it_is_audited(self):
        pid = self.grant()
        code, out, err = self.check_bob()
        self.assertEqual(code, 0, err)
        self.assertEqual(out["delegation"], pid)
        used = self.audit("ada", "authority.used")
        self.assertEqual(used[0]["data"]["delegation"], pid)

    def test_without_a_preset_the_same_check_is_refused(self):
        self.refused("not_delegated", "ada", "authority", "check", "worker.manage", "--target-home",
                     str(self.homes["bob"]), "--item", "restart", session="ada")


class OwnerOnlyTests(PresetCase):
    """C7: owner_setup only with no session environment; a forged source is refused and audited."""

    def test_session_cannot_grant_or_revoke_and_is_audited(self):
        self.refused("owner_only", "ada", "authority", "preset", "super", "--yes", session="ada")
        self.assertEqual(self.delegations(), [])
        pid = self.grant()
        self.refused("owner_only", "ada", "authority", "preset", "revoke", session="ada")
        self.assertEqual([d["id"] for d in self.delegations()], [pid])
        refused = [r["data"] for r in self.audit("ada", "authority.refused")]
        self.assertEqual([r["what"] for r in refused if r.get("code") == "owner_only"],
                         ["authority preset", "authority preset"])

    def test_session_on_the_operator_write_path_is_refused_and_audited(self):
        body = self.preset_body()
        with mock.patch.dict(os.environ, self.env("ada"), clear=True), self.company() as cs:
            with self.assertRaises(ProjectError) as cm:
                cs.append([{"kind": "delegation", "body": body}], author="operator:x", operator=True)
        self.assertEqual(cm.exception.code, "owner_setup_forged")
        self.assertEqual(self.delegations(), [])
        codes = [r["data"].get("code") for r in self.audit("ada", "authority.refused")]
        self.assertIn("owner_setup_forged", codes)

    def test_session_cannot_build_an_owner_setup_source(self):
        with mock.patch.dict(os.environ, self.env("ada"), clear=True):
            with self.assertRaises(authority.AuthorityError) as cm:
                authority.owner_setup_source(self.homes["ada"], ["x"])
        self.assertEqual(cm.exception.code, "owner_only")

    def append_owner(self, body):
        with mock.patch.dict(os.environ, self.env(), clear=True), self.company() as cs:
            with self.assertRaises(ProjectError) as cm:
                cs.append([{"kind": "delegation", "body": body}], author="operator:x", operator=True)
        self.assertEqual(self.delegations(), [])
        return cm.exception.code

    def test_forged_sources_are_refused_even_for_the_owner(self):
        self.assertEqual(self.append_owner(self.preset_body(humans_sha256="0" * 64)), "owner_setup_forged")
        self.assertEqual(self.append_owner(self.preset_body(auth="fieldpost")), "owner_setup_forged")
        self.assertEqual(self.append_owner(self.preset_body(home=str(self.homes["bob"]))), "owner_setup_forged")
        self.assertEqual(self.append_owner(self.preset_body(home="relative/ada")), "owner_setup_forged")
        self.assertEqual(self.append_owner(self.preset_body(extra="x")), "owner_setup_forged")
        self.assertEqual(self.append_owner(self.preset_body(argv="not-a-list")), "owner_setup_forged")
        body = self.preset_body()
        body["grantee"] = self.ids["bob"]  # the preset goes only to the employee of its own home
        self.assertEqual(self.append_owner(body), "owner_setup_forged")
        body = self.preset_body()
        body["sources"].append({"event": "event-x", "excerpt": "y", "auth": {"channel": "z"}})
        self.assertEqual(self.append_owner(body), "owner_setup_forged")
        body = self.preset_body()
        body["actions"] = ["worker.manage"]
        body["scope"] = {"worker.manage": authority.PRESET_SUPER["worker.manage"]}
        self.assertEqual(self.append_owner(body), "owner_setup_forged")
        body = self.preset_body()
        body["scope"] = dict(authority.PRESET_SUPER, **{"kit.run": {"kits": ["/tmp"]}})
        self.assertEqual(self.append_owner(body), "owner_setup_forged")
        body = self.preset_body()
        body["context_refs"] = ["event-x"]
        self.assertEqual(self.append_owner(body), "owner_setup_forged")

    def test_near_miss_forgeries_are_refused(self):
        # Each body differs from a well-formed one in exactly one field that no other check would catch.
        # A relative home that resolves to the grantee's own home from the current directory.
        cwd = os.getcwd()
        os.chdir(str(self.root))
        try:
            self.assertEqual(self.append_owner(self.preset_body(home="ada")), "owner_setup_forged")
        finally:
            os.chdir(cwd)
        # The source names an owner who is not the one human of humans.json (sha unchanged). Sam is the only
        # live human in the roster and Alex is retired, so only the humans.json owner check sees it.
        self.ok("ada", "roster", "company", "put", "sam", "--kind", "human", "--name", "Sam", "--by", "alex",
                "--source", "test")
        self.ok("ada", "roster", "company", "retire", "alex", "--reason", "left", "--by", "sam", "--source", "test")
        self.assertEqual(self.append_owner(self.preset_body(owner="sam")), "multi_owner")

    def test_a_well_formed_owner_write_is_accepted(self):
        with mock.patch.dict(os.environ, self.env(), clear=True), self.company() as cs:
            out = cs.append([{"kind": "delegation", "body": self.preset_body()}], author="operator:x",
                            operator=True)
        self.assertEqual([d["id"] for d in self.delegations()], out["ids"])


class SingleOwnerTests(PresetCase):
    """B2: multi_owner re-checked at every use; the preset is inert until the owner re-confirms."""

    def two_humans(self):
        capture.write_humans(self.homes["ada"], dict(HUMANS, senders=["alex", "sam"]))

    def test_refused_at_write_on_a_multi_owner_host(self):
        self.two_humans()
        err = self.refused("multi_owner", "ada", "authority", "preset", "super", "--yes")
        self.assertIn("alex, sam", err)
        self.assertEqual(self.delegations(), [])

    def test_refused_at_write_when_the_company_has_another_human(self):
        self.ok("ada", "roster", "company", "put", "sam", "--kind", "human", "--name", "Sam", "--by", "alex",
                "--source", "test")
        self.refused("multi_owner", "ada", "authority", "preset", "super", "--yes")
        self.assertEqual(self.delegations(), [])

    def test_a_second_human_in_humans_json_makes_it_inert_and_the_refusal_names_the_commands(self):
        pid = self.grant()
        self.two_humans()
        err = self.refused("preset_inert", "ada", "authority", "check", "worker.manage", "--target-home",
                           str(self.homes["bob"]), "--item", "restart", session="ada")
        self.assertIn("multi_owner", err)
        self.assertIn(authority.PRESET_CONFIRM, err)
        self.assertIn(authority.PRESET_REVOKE, err)
        refused = [r["data"] for r in self.audit("ada", "authority.refused")]
        self.assertEqual((refused[0]["code"], refused[0]["preset"]), ("preset_inert", pid))

    def test_any_humans_json_change_makes_it_inert(self):
        self.grant()
        capture.write_humans(self.homes["ada"], dict(HUMANS, channel_prefixes=["postern:", "other:"]))
        code, out, err = self.check_bob()
        self.assertNotEqual(code, 0)
        self.assertIn("changed since the owner confirmed", err)

    def test_a_missing_humans_json_makes_it_inert(self):
        self.grant()
        capture.humans_path(self.homes["ada"]).unlink()
        self.refused("preset_inert", "ada", "authority", "check", "worker.manage", "--target-home",
                     str(self.homes["bob"]), "--item", "restart", session="ada")

    def test_another_human_added_later_stays_inert_after_retirement_until_reconfirmed(self):
        old = self.grant()
        self.ok("ada", "roster", "company", "put", "sam", "--kind", "human", "--name", "Sam", "--by", "alex",
                "--source", "test")
        self.assertNotEqual(self.check_bob()[0], 0)
        self.ok("ada", "roster", "company", "retire", "sam", "--reason", "left", "--by", "alex", "--source", "test")
        code, out, err = self.check_bob()
        self.assertNotEqual(code, 0)
        self.assertIn("added or changed after the preset", err)
        new = self.ok("ada", "authority", "preset", "super", "--yes")  # the owner re-confirms
        self.assertEqual((new["state"], new["retracted"]), ("done", [old]))
        self.assertEqual([d["id"] for d in self.delegations()], [new["preset"]])
        code, out, err = self.check_bob()
        self.assertEqual(code, 0, err)
        self.assertEqual(out["delegation"], new["preset"])

    def test_children_under_an_inert_preset_stop_too(self):
        pid = self.grant()
        scope = json.dumps({"worker.manage": {"homes": [self.ids["ada"]], "ops": ["restart"]}})
        self.ok("ada", "authority", "delegate", "--grantee", self.ids["bob"], "--action", "worker.manage",
                "--scope", scope, "--parent", pid, session="ada")
        check = ("authority", "check", "worker.manage", "--target-home", str(self.homes["ada"]), "--item", "restart")
        self.assertEqual(self.cli("bob", *check, session="bob")[0], 0)
        self.two_humans()
        self.refused("not_delegated", "bob", *check, session="bob")

    def test_the_write_rechecks_the_preset_inside_its_transaction(self):
        pid = self.grant()
        env = self.env("ada")
        w = authority.require("limit.resume", home=self.homes["ada"], env=env)["warrant"]
        self.assertEqual(w["chain"], [pid])
        self.two_humans()
        wrote = []
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(authority.AuthorityError) as cm:
                authority.fenced_file(w, lambda: wrote.append(1))
        self.assertEqual(cm.exception.code, "preset_inert")
        self.assertEqual(wrote, [])
        refused = [r["data"] for r in self.audit("ada", "authority.refused") if r["data"].get("stage") == "write"]
        self.assertEqual(refused[0]["code"], "preset_inert")


class RevokeAndDoctorTests(PresetCase):
    def test_revoke_retracts_the_preset_and_every_child_and_is_one_command(self):
        pid = self.grant()
        scope = json.dumps({"worker.manage": {"homes": [self.ids["ada"]], "ops": ["restart"]}})
        child = self.ok("ada", "authority", "delegate", "--grantee", self.ids["bob"], "--action", "worker.manage",
                        "--scope", scope, "--parent", pid, session="ada")["ids"][0]
        out = self.ok("ada", "authority", "preset", "revoke")
        self.assertEqual(out["revoked"], [pid])
        self.assertEqual(out["no_longer_active"], [pid, child])
        self.assertEqual(self.delegations(), [])
        self.refused("not_delegated", "ada", "authority", "check", "worker.manage", "--target-home",
                     str(self.homes["bob"]), "--item", "restart", session="ada")
        self.assertEqual(self.ok("ada", "authority", "preset", "revoke")["revoked"], [])

    def company_grants(self):
        return {g["employee"]: (g["mode"], g["by"]) for g in self.ok("ada", "roster", "company", "grants")}

    def test_preset_adds_the_company_write_grant_and_revoke_takes_back_only_that(self):
        self.grant()
        self.assertEqual(self.company_grants()[self.ids["ada"]], ("write", authority.PRESET_GRANT_BY))
        self.assertEqual(self.ok("ada", "authority", "preset", "revoke")["company_grant"], None)
        self.assertNotIn(self.ids["ada"], self.company_grants())

    def test_a_read_grant_before_the_preset_is_restored_on_revoke(self):
        self.ok("ada", "roster", "company", "grant", self.ids["ada"], "--mode", "read", "--by", "alex")
        self.grant()
        self.assertEqual(self.company_grants()[self.ids["ada"]][0], "write")
        self.assertEqual(self.ok("ada", "authority", "preset", "revoke")["company_grant"], "read")
        self.assertEqual(self.company_grants()[self.ids["ada"]][0], "read")

    def test_an_owner_write_grant_is_never_touched(self):
        self.ok("ada", "roster", "company", "grant", self.ids["ada"], "--mode", "write", "--by", "alex")
        self.grant()
        self.ok("ada", "authority", "preset", "revoke")
        self.assertEqual(self.company_grants()[self.ids["ada"]], ("write", "alex"))

    def test_a_refused_preset_grants_nothing_and_retracts_nothing(self):
        old = self.grant()
        self.ok("ada", "authority", "preset", "revoke")
        self.assertNotIn(self.ids["ada"], self.company_grants())
        capture.write_humans(self.homes["ada"], dict(HUMANS, senders=["alex", "sam"]))
        self.refused("multi_owner", "ada", "authority", "preset", "super", "--yes")
        self.assertNotIn(self.ids["ada"], self.company_grants())
        # an inert preset that the owner tries to re-confirm on a multi-owner host stays exactly as it was
        capture.write_humans(self.homes["ada"], HUMANS)
        kept = self.grant()
        self.assertNotEqual(kept, old)
        capture.write_humans(self.homes["ada"], dict(HUMANS, senders=["alex", "sam"]))
        self.refused("multi_owner", "ada", "authority", "preset", "super", "--yes")
        self.assertEqual([d["id"] for d in self.delegations()], [kept])

    def test_doctor_lists_the_preset_and_its_last_uses(self):
        self.assertNotIn("preset", doctor.diagnose(self.homes["ada"]))
        pid = self.grant()
        for _ in range(3):
            self.assertEqual(self.check_bob()[0], 0)
        report = doctor.diagnose(self.homes["ada"])
        self.assertEqual([p["id"] for p in report["preset"]["presets"]], [pid])
        self.assertIsNone(report["preset"]["presets"][0]["inert"])
        self.assertEqual(len(report["preset"]["uses"]), 3)
        self.assertTrue(all(u["delegation"] == pid for u in report["preset"]["uses"]))
        self.assertIn("preset_active", {f["code"] for f in report["findings"]})
        capture.write_humans(self.homes["ada"], dict(HUMANS, senders=["alex", "sam"]))
        report = doctor.diagnose(self.homes["ada"])
        self.assertIn("multi_owner", report["preset"]["presets"][0]["inert"])
        finding = [f for f in report["findings"] if f["code"] == "preset_inert"]
        self.assertEqual(finding[0]["level"], "warning")
        self.assertIn(authority.PRESET_REVOKE, finding[0]["detail"])
        self.assertNotIn("preset", doctor.diagnose(self.homes["bob"]))  # only the holder's home lists it

    def test_doctor_keeps_only_the_last_fifty_uses(self):
        pid = self.grant()
        with Store(self.homes["ada"]) as s:
            for n in range(60):
                s.audit_note("authority.used", pid, {"action": "kit.run", "what": "n%d" % n, "delegation": pid})
            for n in range(5):  # uses under any other delegation are not the preset's
                s.audit_note("authority.used", "co-other", {"action": "kit.run", "what": "o%d" % n,
                                                            "delegation": "co-other"})
        uses = doctor.diagnose(self.homes["ada"])["preset"]["uses"]
        self.assertEqual(len(uses), 50)
        self.assertEqual(uses[0]["what"], "n59")


if __name__ == "__main__":
    unittest.main()
