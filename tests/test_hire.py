"""Distribution D2c-3 (reviews/distribution/P0-r1-addendum.md; Codex rulings B5, C5, C6, C9, question-6069df46; the
D2c-3 GO event-fc90e3f2): the holder of the owner's preset hires employees (a new home with the owner's humans.json,
zero delegations, routines, and one printed setup command for the owner) and retires them (never itself, a human
or an unregistered home; no file deleted). Only the owner's preset root carries either action."""
import hashlib
import json
import os
import plistlib
import shlex
from pathlib import Path

from synthetics import authority, hire
from synthetics.projects import ProjectError
from synthetics.store import Store
from tests import test_preset as tp


class HireCase(tp.PresetCase):
    def hire(self, args=None, who="ada", run=True, agents=None):
        agents = agents or self.root / "no-agents"
        with Store(self.homes[who]) as s:
            return hire.hire(s, self.runs[who] if run else None,
                             dict({"name": "Cleo", "role": "Researcher", "purpose": "Find things."}, **(args or {})),
                             agents=str(agents))

    def hire_refused(self, code, args=None, exc=authority.AuthorityError, **kw):
        with self.assertRaises(exc) as cm:
            self.hire(args, **kw)
        self.assertEqual(cm.exception.code, code, cm.exception)
        return cm.exception


class ScopeTests(HireCase):
    def test_the_preset_carries_hire_and_retire_only_from_the_owner_setup_root(self):
        self.assertEqual(authority.PRESET_SUPER["employee.hire"], {})
        self.assertEqual(authority.PRESET_SUPER["employee.retire"], {"homes": ["employees"]})
        for action in ("employee.hire", "employee.retire"):
            self.assertIn(action, authority.OWNER_SETUP_ACTIONS)
        warning = authority.preset_warning("Ada", self.ids["ada"])
        for words in ("hire new employees", "retire employees", "never deleted", "never itself and never a human"):
            self.assertIn(words, warning)

    def test_a_root_citing_human_words_cannot_carry_hire_or_retire(self):  # C5
        src = [{"event": "event-" + "a" * 32, "excerpt": "hire people", "auth": "fieldpost"}]
        for action, scope in (("employee.hire", {}), ("employee.retire", {"homes": ["employees"]})):
            body = {"grantee": self.ids["ada"], "actions": [action], "scope": {action: scope}, "sources": src}
            with self.company() as cs:
                with self.assertRaises(ProjectError) as cm:
                    cs.append([{"kind": "delegation", "body": body}], author="operator:test", operator=True)
            self.assertEqual(cm.exception.code, "owner_setup_only", action)
        self.assertEqual(self.delegations(), [])

    def test_a_child_cannot_hold_hire_or_retire(self):  # C5: no super by copy
        pid = self.grant()
        for action, scope in (("employee.hire", {}), ("employee.retire", {"homes": [self.ids["bob"]]})):
            err = self.refused("exceeds_parent", "ada", "authority", "delegate", "--grantee", self.ids["bob"],
                               "--action", action, "--scope", json.dumps({action: scope}), "--parent", pid,
                               session="ada")
            self.assertIn("C5", err)
        self.assertEqual([d["id"] for d in self.delegations()], [pid])

    def test_without_the_preset_hire_is_refused_and_nothing_is_created(self):
        before = sorted(p.name for p in self.root.iterdir())
        self.hire_refused("not_delegated")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)

    def test_hire_outside_a_session_is_refused(self):
        self.grant()
        self.hire_refused("not_a_session", run=False, exc=hire.HireError)


class HireTests(HireCase):
    def test_hire_makes_a_registered_home_with_the_owners_humans_json_and_no_delegations(self):
        pid = self.grant()
        old_umask = os.umask(0o022)  # the modes below must come from hire, not from the runner's umask
        try:
            out = self.hire()
        finally:
            os.umask(old_umask)
        target = self.root / "cleo"
        self.assertEqual(out["home"], str(target))
        self.assertEqual(out["delegation"], pid)
        self.assertEqual((target / "humans.json").read_bytes(), (self.homes["ada"] / "humans.json").read_bytes())
        self.assertEqual(os.stat(target / "humans.json").st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o700)
        with Store(target) as s:
            self.assertEqual(s.identity()["id"], out["employee"])
            self.assertEqual(sorted(r["routine"]["kind"] for r in s.work_list()
                                    if r.get("routine")), ["compact", "dream", "hourly-check"])  # 0.2.1 C2
        with self.company() as cs:
            state = cs.state()
        self.assertEqual(state["people"][out["employee"]]["kind"], "employee")
        self.assertEqual([d for d in state["delegations"].values() if d["grantee"] == out["employee"]], [])
        self.assertEqual(out["delegations"], 0)
        self.assertEqual([r["data"]["target"] for r in self.audit_at(target, "authority.hire")], [out["employee"]])
        self.assertTrue(any(r["data"].get("action") == "employee.hire" for r in self.audit("ada", "authority.used")))

    def test_a_retracted_preset_stops_hire_at_the_write_and_nothing_is_created(self):
        from unittest import mock
        self.grant()
        with mock.patch.object(authority, "recheck", side_effect=authority.AuthorityError(
                "delegation_retracted", "gone")):
            with self.assertRaises(authority.AuthorityError):
                self.hire()
        self.assertFalse((self.root / "cleo").exists())
        with self.company() as cs:
            self.assertEqual([p for p in cs.state()["people"].values() if p.get("name") == "Cleo"], [])

    def test_hire_records_the_pending_owner_step_and_tells_the_holder_to_say_it(self):
        self.grant()
        out = self.hire()
        record = json.loads((self.root / "cleo" / hire.HIRE_FILE).read_text())
        self.assertEqual(record["state"], "pending")
        self.assertEqual(record["owner"], "alex")
        self.assertEqual(record["command"], out["owner_command"])
        argv = shlex.split(out["owner_command"])
        self.assertEqual(argv[argv.index("--home") + 1], str(self.root / "cleo"))
        self.assertEqual(argv[argv.index("--owner") + 1], "alex")
        self.assertIn("setup", argv)
        self.assertIn("Tell your owner now", out["tell_owner"])
        self.assertIn("owner_command", out["tell_owner"])

    def test_a_name_already_in_the_roster_is_refused_before_anything_is_written(self):
        self.grant()
        self.hire()
        before = sorted(p.name for p in self.root.iterdir())
        self.hire_refused("name_taken", exc=hire.HireError)
        self.hire_refused("name_taken", {"name": "Bob"}, exc=hire.HireError)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)

    def test_an_existing_directory_is_never_reused(self):
        self.grant()
        (self.root / "cleo").mkdir()
        out = self.hire()
        self.assertEqual(out["home"], str(self.root / "cleo-2"))
        self.assertEqual(list((self.root / "cleo").iterdir()), [])

    def audit_at(self, home, action):
        with Store(home) as s:
            return [a for a in s.audit_list(500) if a["action"] == action]


class RetireTests(HireCase):
    def setUp(self):
        super().setUp()
        self.agents = self.root / "agents"
        self.agents.mkdir()

    def retire(self, employee, reason="no longer needed", who="ada", run=True):
        with Store(self.homes[who]) as s:
            return hire.retire(s, self.runs[who] if run else None, {"employee": employee, "reason": reason},
                               agents=str(self.agents))

    def retire_refused(self, code, employee, exc=hire.HireError, **kw):
        with self.assertRaises(exc) as cm:
            self.retire(employee, **kw)
        self.assertEqual(cm.exception.code, code, cm.exception)

    def tree(self, home):
        return sorted(str(p.relative_to(home)) for p in Path(home).rglob("*"))

    def test_retire_writes_the_retire_entry_and_receipts_and_deletes_nothing(self):
        pid = self.grant()
        before = self.tree(self.homes["bob"])
        out = self.retire(self.ids["bob"])
        self.assertEqual((out["retired"], out["files_deleted"], out["delegation"]), (True, 0, pid))
        with self.company() as cs:
            self.assertEqual(cs.state()["people"][self.ids["bob"]]["retired"]["reason"], "no longer needed")
        self.assertTrue(set(before) <= set(self.tree(self.homes["bob"])))  # C6: nothing removed
        self.assertEqual([r["data"]["target"] for r in self.audit("bob", "authority.retire")], [self.ids["bob"]])
        self.retire_refused("already_retired", self.ids["bob"])

    def test_retire_never_targets_the_holder_a_human_or_an_unregistered_home(self):  # C6
        self.grant()
        self.retire_refused("self_target", self.ids["ada"])
        self.retire_refused("not_an_employee", "alex")
        with Store(self.root / "stray") as s:
            stray = s.initialize("Stray", "helper")["id"]
        self.retire_refused("unknown_employee", stray)
        self.ok("ada", "roster", "company", "put", "employee-" + "e" * 32, "--kind", "employee", "--name", "Ghost",
                "--by", "alex", "--source", "test")  # registered, but no home under this root
        self.retire_refused("unknown_employee", "employee-" + "e" * 32)
        self.retire_refused("unknown_employee", "nobody")
        with self.company() as cs:
            self.assertFalse(any(p.get("retired") for p in cs.state()["people"].values()))

    def test_retire_refuses_while_a_worker_is_installed_and_names_the_remove_command(self):
        self.grant()
        plist = hire.worker_plist(self.ids["bob"], str(self.agents))
        plist.write_text("<plist/>")
        with self.assertRaises(hire.HireError) as cm:
            self.retire(self.ids["bob"])
        self.assertEqual(cm.exception.code, "worker_installed")
        self.assertIn("worker remove", str(cm.exception))
        self.assertTrue(plist.exists())
        plist.unlink()
        self.assertTrue(self.retire(self.ids["bob"])["retired"])

    def test_the_holder_removes_the_worker_itself_then_retires(self):  # Codex L2 (event-675f9d51)
        self.grant()
        claude = self.root / "bin" / "claude"
        claude.parent.mkdir()
        claude.write_text("#!/bin/sh\n")
        claude.chmod(0o755)
        (self.homes["bob"] / "runtime.state.json").write_text(json.dumps(
            {"policy": {"allowed_models": ["claude-opus-5-5"], "allowed_claude": [str(claude)]}}))
        with Store(self.homes["bob"]) as s:
            s.run_finish(self.runs["bob"], "done")  # worker remove is idle-gated (D9c)
        self.ok("bob", "worker", "install", "--claude", str(claude), "--launch-agents-dir", str(self.agents),
                "--no-start", session="ada")
        plist = hire.worker_plist(self.ids["bob"], str(self.agents))
        self.assertTrue(plist.exists())
        self.retire_refused("worker_installed", self.ids["bob"])
        out = self.ok("bob", "worker", "remove", "--never-loaded", "--launch-agents-dir", str(self.agents),
                      session="ada")  # the holder's own session, under the preset's worker.manage
        self.assertEqual((out["outcome"], out["removed"]), ("confirmed", True))
        self.assertFalse(plist.exists())
        self.assertTrue(self.retire(self.ids["bob"])["retired"])

    def test_the_retire_tool_description_says_remove_the_worker_first(self):  # Codex L1 (event-675f9d51)
        text = next(t for t in hire.TOOLS if t["name"] == "employee_retire")["description"]
        self.assertNotIn("settle", text)
        self.assertIn("remove it first", text)
        self.assertIn("worker_installed", text)

    def test_without_the_preset_retire_is_refused(self):
        self.retire_refused("not_delegated", self.ids["bob"], exc=authority.AuthorityError)

    def test_a_hired_employee_can_be_retired_and_keeps_its_files(self):
        self.grant()
        hired = HireCase.hire(self)
        before = self.tree(hired["home"])
        self.assertTrue(self.retire(hired["employee"])["retired"])
        self.assertTrue(set(before) <= set(self.tree(hired["home"])))

    def test_no_target_receipt_no_retire(self):
        from unittest import mock
        self.grant()
        with mock.patch.object(hire, "_target_receipt", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.retire(self.ids["bob"])
        with self.company() as cs:
            self.assertFalse(cs.state()["people"][self.ids["bob"]].get("retired"))

    def test_a_retracted_preset_stops_retire_at_the_write(self):
        from unittest import mock
        self.grant()
        with mock.patch.object(authority, "recheck", side_effect=authority.AuthorityError(
                "delegation_retracted", "gone")):
            with self.assertRaises(authority.AuthorityError):
                self.retire(self.ids["bob"])
        with self.company() as cs:
            self.assertFalse(cs.state()["people"][self.ids["bob"]].get("retired"))
        self.assertEqual(self.audit("bob", "authority.retire"), [])


class OwnerCommandTests(HireCase):
    def setUp(self):
        super().setUp()
        self.agents = self.root / "la"
        self.agents.mkdir()
        self.id16 = hashlib.sha256(self.ids["ada"].encode()).hexdigest()[:16]

    def worker_plist(self, args):
        from synthetics import install
        with open(self.agents / (install.worker_label({"id": self.ids["ada"]}) + ".plist"), "wb") as h:
            plistlib.dump({"Label": "x", "ProgramArguments": args}, h)

    def argv(self, out):
        return shlex.split(out["owner_command"])

    def test_a_brain_config_hirer_passes_its_executor_and_model(self):
        self.grant()
        cfg = self.root / "brain-config.json"
        cfg.write_text(json.dumps({"version": 1, "executor": {"adapter": "claude-cli", "executable": "/opt/x y/cli"},
                                   "connection": {"protocol": "claude-login", "model": "eng-default"}}))
        self.worker_plist(["/usr/bin/python3", "-m", "synthetics", "worker", "--brain-config", str(cfg)])
        out = self.hire(agents=self.agents)
        argv = self.argv(out)
        self.assertEqual(argv[argv.index("--executor") + 1], "/opt/x y/cli")  # quoted: survives the space
        self.assertEqual(argv[argv.index("--model") + 1], "eng-default")
        self.assertEqual(out["not_inherited"], [])
        self.assertNotIn("--preset", argv)  # the hire never gets the preset; no prompt to answer

    def test_configured_claude_hire_does_not_fall_back_to_direct_for_default_model(self):
        self.grant()
        cfg = self.root / "brain-config.json"
        cfg.write_text(json.dumps({"version": 1, "executor": {"adapter": "claude-cli", "executable": "/opt/x",
                                                              "sandbox": "full"},
                                   "connection": {"protocol": "claude-login"}}))
        self.worker_plist(["python", "--brain-config", str(cfg)])
        out = self.hire(agents=self.agents)
        argv = self.argv(out)
        self.assertIn("--configured-claude", argv)
        self.assertNotIn("full", argv)
        self.assertIn("boxed-shell", out["configured_claude"])

    def test_a_runtime_json_hirer_passes_claude_and_model(self):
        self.grant()
        (self.homes["ada"] / "runtime.json").write_text(json.dumps({"claude": "/usr/local/bin/claude",
                                                                     "model": "claude-opus-5-5"}))
        self.worker_plist(["/usr/bin/python3", "-m", "synthetics", "worker", "--runtime-config"])
        argv = self.argv(self.hire(agents=self.agents))
        self.assertEqual(argv[argv.index("--executor") + 1], "/usr/local/bin/claude")
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")

    def test_no_worker_plist_and_a_bring_your_own_adapter_are_named_not_inherited(self):
        self.grant()
        (self.agents / ("com.synthetics.adapter.acme-%s.plist" % self.id16)).write_text("x")
        (self.agents / ("com.synthetics.adapter.postern-%s.plist" % self.id16)).write_text("x")
        out = self.hire(agents=self.agents)
        values = [m["value"] for m in out["not_inherited"]]
        self.assertEqual(values, ["executor, model", "adapter acme"])
        self.assertNotIn("--adapter", self.argv(out))
        record = json.loads((Path(out["home"]) / hire.HIRE_FILE).read_text())
        self.assertEqual(record["not_inherited"], out["not_inherited"])


class SetupOnHireTests(HireCase):
    """GO conditions 2 + 3: the printed setup command, run by the owner on the hire, changes nothing the hire
    already has, gives it its own channel key, and clears the pending entry."""

    def run_owner_command(self, out):
        import subprocess
        import sys
        from tests.test_setup import REPO, fake_cli
        argv = shlex.split(out["owner_command"])
        self.assertEqual(argv[:3], [sys.executable, "-m", "synthetics"])
        extra = ["--json", "--executor", fake_cli(self.root), "--postern-dir", str(self.root / "pd"),
                 "--key-dir", str(self.root / "keys"), "--launch-agents-dir", str(self.root / "la"), "--no-start"]
        env = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        env["PYTHONPATH"] = str(REPO)
        done = subprocess.run(argv + extra, cwd=str(REPO), env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=300)
        return done, json.loads(done.stdout)

    def snapshot(self, home):
        with Store(home) as s:
            return {"works": sorted((w["id"], w["updated_at"]) for w in s.work_list()),
                    "memories": sorted(m["id"] for m in s._all("memories"))
                    if hasattr(s, "memory_search") else None,
                    "humans": (Path(home) / "humans.json").read_bytes(),
                    "identity": s.identity()["id"]}

    def test_setup_on_a_fresh_hire_is_idempotent_and_clears_the_pending_entry(self):
        self.grant()
        out = self.hire()
        target = Path(out["home"])
        self.assertEqual([p["employee"] for p in hire.pending(self.root)], [out["employee"]])
        before = self.snapshot(target)
        done, result = self.run_owner_command(out)
        states = {s["step"]: s["state"] for s in result["steps"]}
        self.assertEqual(states["employee"], "already", done.stderr)
        self.assertEqual(states["routines"], "ok")
        self.assertEqual(states["hire"], "done")
        for step in ("channel", "worker", "adapter"):
            self.assertEqual(states[step], "done", (step, done.stderr))
        after = self.snapshot(target)
        self.assertEqual(after, before)  # no re-seeded routine, memories/works and humans.json untouched
        self.assertEqual(json.loads((target / "humans.json").read_text())["default_human"], "alex")
        self.assertEqual(hire.pending(self.root), [])
        self.assertEqual(json.loads((target / hire.HIRE_FILE).read_text())["state"], "done")
        id8 = hashlib.sha256(out["employee"].encode()).hexdigest()[:8]
        self.assertTrue((self.root / "keys" / ("postern-%s.key" % id8)).is_file())  # the hire's own key
        self.assertEqual(sorted(p.name for p in (self.root / "keys").iterdir()), ["postern-%s.key" % id8])
        again, result2 = self.run_owner_command(out)  # a rerun has nothing left to clear
        self.assertNotIn("hire", {s["step"] for s in result2["steps"]})


class InventoryAndDoctorTests(HireCase):
    def test_satchel_knows_every_file_a_hire_leaves_in_the_new_home(self):  # C9
        from synthetics import satchel
        self.grant()
        out = self.hire()
        included, excluded = satchel.inventory(out["home"])  # raises unknown_home_file on anything unlisted
        self.assertIn("hire.json", included)
        self.assertIn("humans.json", included)

    def test_doctor_lists_the_pending_hire_with_its_command_until_setup_clears_it(self):
        from synthetics import doctor
        self.grant()
        out = self.hire()
        report = doctor.diagnose(self.homes["ada"])
        self.assertEqual([h["employee"] for h in report["preset"]["pending_hires"]], [out["employee"]])
        warnings = [c for c in report["findings"] if c["code"] == "hire_pending"]
        self.assertEqual(len(warnings), 1)
        self.assertIn(out["owner_command"], warnings[0]["detail"])
        hire.mark_done(out["home"], "2026-12-08T00:00:00Z")
        report = doctor.diagnose(self.homes["ada"])
        self.assertEqual(report["preset"]["pending_hires"], [])
        self.assertFalse([c for c in report["findings"] if c["code"] == "hire_pending"])
