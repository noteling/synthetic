"""`upgrade cost-defaults` dry run from a session (work-2f40994c; Codex ruling event-44b6acaa, 12-12).

The owner is unchanged. Without --confirm a session may run the dry run on its own home; on other homes (another
--home, or --all-homes) only while it holds worker.manage whose homes cover every other home. Conditions:
(1) a session's dry-run report lists only the home path, the routine changes and the context_budget mode change,
    never an employee ID, problem text, memory, work or message content;
(2) --confirm stays owner-only in every case, also for a session holding worker.manage;
(3) the refusal for a session without worker.manage names what it lacks (worker.manage) and the flag that needed it.
"""
import json
import unittest

from tests import test_authority as _warrant  # module import: a bare WarrantTest name would be collected here
from synthetics.store import Store

WORKER = {"worker.manage": {"homes": ["employees"], "ops": ["restart"]}}
SESSION_ROW_KEYS = {"home", "seed", "restore", "idle_skip", "idle_kept", "kept", "enforce", "mode_from", "mode_to"}


class SessionDryRun(_warrant.WarrantTest):
    def setUp(self):
        super().setUp()
        with Store(self.homes["rowan"]) as s:
            s.memory_put(self.ids["rowan"], "secret plan", "MEMORYTEXT-rowan", source="test")
        (self.homes["rowan"] / "runtime.json").write_text(json.dumps({"context_budget": {"mode": "measure"}}))

    def cost(self, home, *argv, session=None):
        return self.cli(home, "upgrade", "cost-defaults", "--by", "codex", *argv, session=session)

    def kinds(self, name):
        with Store(self.homes[name]) as s:
            return sorted(w["routine"]["kind"] for w in s.work_list("open") if isinstance(w.get("routine"), dict))

    def snapshot(self):
        out = {}
        for name in self.homes:
            with Store(self.homes[name]) as s:
                out[name] = (self.kinds(name), s.runtime_requests())
        return out

    # ---- own home ------------------------------------------------------------------------------------------------
    def test_own_home_dry_run_is_allowed_and_writes_nothing(self):
        before = self.snapshot()
        code, out, err = self.cost("vesper", session="vesper")
        self.assertEqual(code, 0, err)
        self.assertIn("would seed dream, compact", out)
        self.assertIn("dry run: nothing written", out)
        self.assertEqual(self.snapshot(), before)

    def test_own_home_confirm_is_owner_only(self):
        code, out, err = self.cost("vesper", "--confirm", session="vesper")
        self.assertEqual(code, 1)
        self.assertIn("owner_only", err)
        self.assertEqual(self.kinds("vesper"), [])

    # ---- condition (1): what a session's report carries ----------------------------------------------------------
    def test_session_report_has_only_home_routines_and_mode(self):
        self.root_delegation(actions=["worker.manage"], scope=WORKER)
        code, out, err = self.cost("codex", "--all-homes", "--json", session="codex")
        self.assertEqual(code, 0, err)
        self.assertFalse(out["owner"])
        self.assertEqual(len(out["homes"]), 3, out)
        for row in out["homes"]:
            self.assertLessEqual(set(row), SESSION_ROW_KEYS, row)
        rowan = [r for r in out["homes"] if r["home"].endswith("/rowan")][0]
        self.assertEqual((rowan["mode_from"], rowan["mode_to"]), ("measure", "enforce"))
        self.assertEqual(rowan["seed"], ["dream", "compact"])
        text = json.dumps(out)
        for name in self.ids:
            self.assertNotIn(self.ids[name], text)
        self.assertNotIn("MEMORYTEXT", text)
        self.assertNotIn("problems", text)

    def test_session_text_names_no_employee(self):
        self.root_delegation(actions=["worker.manage"], scope=WORKER)
        code, out, err = self.cost("codex", "--all-homes", session="codex")
        self.assertEqual(code, 0, err)
        homes = [ln for ln in out.splitlines() if ln.startswith("home ")]
        self.assertEqual(len(homes), 3, out)
        for name in self.ids:
            self.assertNotIn(self.ids[name], out)
        rowan = [ln for ln in homes if "/rowan" in ln][0]
        self.assertIn("context_budget measure -> enforce", rowan)
        self.assertIn("would seed dream, compact", rowan)

    def test_owner_report_is_unchanged(self):
        code, out, err = self.cost("codex", "--all-homes", "--json")
        self.assertEqual(code, 0, err)
        self.assertTrue(out["owner"])
        self.assertIn("employee", out["homes"][0])
        self.assertIn("problems", out["homes"][0])

    # ---- other homes need worker.manage --------------------------------------------------------------------------
    def test_all_homes_with_worker_manage_is_allowed_and_audited(self):
        d = self.root_delegation(actions=["worker.manage"], scope=WORKER)
        before = self.snapshot()
        code, out, err = self.cost("codex", "--all-homes", session="codex")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.snapshot(), before)
        used = [json.dumps(a) for a in self.audit("codex", "authority.used")]
        self.assertTrue(any(d in u and "upgrade cost-defaults" in u for u in used), used)

    def test_all_homes_without_worker_manage_is_refused_naming_flag_and_action(self):
        code, out, err = self.cost("vesper", "--all-homes", session="vesper")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--all-homes", err)
        self.assertIn("worker.manage", err)
        refused = [json.dumps(a) for a in self.audit("vesper", "authority.refused")]
        self.assertTrue(any("upgrade cost-defaults" in r for r in refused), refused)

    def test_other_home_without_worker_manage_is_refused(self):
        code, out, err = self.cost("rowan", session="vesper")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("worker.manage", err)
        self.assertIn("--home", err)

    def test_other_home_with_worker_manage_is_allowed(self):
        self.root_delegation(actions=["worker.manage"], scope=WORKER)
        code, out, err = self.cost("rowan", session="codex")
        self.assertEqual(code, 0, err)
        self.assertEqual(len([ln for ln in out.splitlines() if ln.startswith("home ")]), 1, out)

    def test_worker_manage_for_one_home_does_not_cover_all_homes(self):
        self.root_delegation(actions=["worker.manage"],
                             scope={"worker.manage": {"homes": [self.ids["vesper"]], "ops": ["restart"]}})
        code, out, err = self.cost("codex", "--all-homes", session="codex")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn(str(self.homes["rowan"].resolve()), err)
        self.assertNotIn(str(self.homes["vesper"].resolve()), err)
        self.assertEqual(self.cost("vesper", session="codex")[0], 0, "covered single home still runs")

    def test_another_delegation_kind_does_not_count(self):
        self.root_delegation(actions=["runtime.request"], scope={"runtime.request": {"homes": ["employees"]}})
        code, out, err = self.cost("codex", "--all-homes", session="codex")
        self.assertEqual(code, 1)
        self.assertIn("worker.manage", err)

    # ---- condition (2): --confirm stays owner-only ---------------------------------------------------------------
    def test_confirm_is_refused_even_with_worker_manage(self):
        self.root_delegation(actions=["worker.manage"], scope=WORKER)
        before = self.snapshot()
        for argv in (("--all-homes", "--confirm"), ("--confirm",)):
            with self.subTest(argv=argv):
                code, out, err = self.cost("codex", *argv, session="codex")
                self.assertEqual(code, 1)
                self.assertIn("owner_only", err)
        self.assertEqual(self.snapshot(), before)

    # ---- an unverifiable session is never the owner --------------------------------------------------------------
    def test_lapsed_run_is_refused(self):
        with Store(self.homes["vesper"]) as s:
            s.run_finish(self.runs["vesper"], "done")
        code, out, err = self.cost("vesper", session="vesper")
        self.assertEqual(code, 1)
        self.assertIn("run_inactive", err)
        self.assertEqual(out, "")


# Only this file's tests run here; the inherited WarrantTest tests run in test_authority (unittest and pytest
# skip non-callable attributes).
for _name in dir(_warrant.WarrantTest):
    if _name.startswith("test_") and _name not in vars(SessionDryRun):
        setattr(SessionDryRun, _name, None)


if __name__ == "__main__":
    unittest.main()
