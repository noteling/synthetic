"""0.2.1 cost defaults (plan r0, Codex GO 12-12 q1-q5, h1-h3): context_budget enforce by default, dream+compact
seeded on new homes, doctor `cost_defaults`, `upgrade cost-defaults` for older homes, the upgrade-check step and the
corp-upgrade.md section.

Temporary roots only; no worker is started (a runtime state is published with runtime.Controller, as
test_brainconfig_control does), no network.
"""

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import authority, contextbudget, costdefaults, doctor, runtime, upgradecheck
from synthetics.cli import main
from synthetics.store import Store

REPO = Path(__file__).resolve().parent.parent
SHEET = REPO / "docs" / "corp-upgrade.md"


def owner_env():
    return {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}


def call(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    environ = owner_env()
    environ.update(env or {})
    with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


def baseline(**changes):
    value = dict(claude=sys.executable, model="claude-opus-5-5", budget=100.0, timeout=600.0, poll=2.0, retry=60.0,
                 daily_limit=0.0, limit_notify=None, limit_allow=[])
    value.update(changes)
    return value


def open_kinds(home):
    with Store(home) as s:
        return sorted(w["routine"]["kind"] for w in s.work_list("open") if isinstance(w.get("routine"), dict)
                      and w["status"] in ("ready", "waiting"))


def tree_digest(root):
    """Every file's bytes, except what a read-only SQLite reader may leave (the rule of test_upgrade_check
    test_nothing_on_the_root_changes): -shm is skipped, and an empty -wal next to an existing database is ignored."""
    h = hashlib.sha256()
    for p in sorted(Path(root).rglob("*")):
        if not p.is_file() or p.name.endswith("-shm"):
            continue
        if p.name.endswith("-wal") and p.stat().st_size == 0 and p.with_name(p.name[:-4]).is_file():
            continue
        h.update(str(p.relative_to(root)).encode() + b"\0" + p.read_bytes())
    return h.hexdigest()


# ---- T1 parse ----------------------------------------------------------------------------------------------------
class Parse(unittest.TestCase):
    def test_absent_key_is_enforce(self):
        for raw in (None, {}):
            with self.subTest(raw=raw):
                c = contextbudget.parse(raw)
                self.assertEqual(c["mode"], "enforce")
                self.assertEqual(c["problems"], [])

    def test_explicit_measure_and_off_are_obeyed(self):
        for mode in ("measure", "off", "enforce"):
            with self.subTest(mode=mode):
                self.assertEqual(contextbudget.parse({"mode": mode})["mode"], mode)

    def test_invalid_mode_is_enforce_with_a_problem_line(self):
        c = contextbudget.parse({"mode": "loud"})
        self.assertEqual(c["mode"], "enforce")
        self.assertEqual(c["problems"], ["context_budget.mode must be off, measure or enforce; enforce used"])

    def test_not_an_object_is_enforce(self):
        c = contextbudget.parse("measure")
        self.assertEqual(c["mode"], "enforce")
        self.assertEqual(len(c["problems"]), 1)

    def test_other_fields_without_mode_are_enforce(self):
        c = contextbudget.parse({"R": 3.5})
        self.assertEqual((c["mode"], c["R"]), ("enforce", 3.5))

    def test_load_of_a_home_with_no_runtime_file_is_enforce(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertIsNone(contextbudget.raw_setting(t))
            self.assertEqual(contextbudget.load(t)["mode"], "enforce")


# ---- T2 a session in a home without the key is layered -----------------------------------------------------------
class Session(unittest.TestCase):
    def test_no_runtime_key_gives_a_layered_snapshot(self):
        from synthetics.promptcontext import render_context
        with tempfile.TemporaryDirectory() as t:
            home = Path(t) / "e"
            with Store(home) as s:
                s.initialize("Ana", "engineer")
                s.feed("david", "hello")
                run = s.run_begin()
                ctx = s.context(run_id=run["id"])
                ctx["events"] = ctx["pending_events"] = run["events"]
                ctx["run"] = run
                # the engine's path (engine._context_budget): prepare, then the record on the run
                shown, record = contextbudget.prepare(s, ctx, lambda c: render_context(c, preamble=""))
            self.assertEqual(record["mode"], "enforce")
            self.assertEqual(record["shown"], "layered")
            self.assertEqual(shown["context_budget"]["mode"], "enforce")


# ---- T3 seeding -------------------------------------------------------------------------------------------------
class Seeding(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def init(self, name, *extra):
        code, out, err = call(["--home", str(self.root / name), "init", "--name", name, "--role", "r",
                               "--human", "david", *extra])
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_init_seeds_dream_and_compact(self):
        shown = self.init("ana")
        self.assertEqual(shown["routines"], ["dream", "compact"])
        self.assertEqual(open_kinds(self.root / "ana"), ["compact", "dream"])

    def test_init_routines_none_seeds_nothing(self):
        shown = self.init("bo", "--routines", "none")
        self.assertEqual(shown["routines"], [])
        self.assertEqual(open_kinds(self.root / "bo"), [])

    def test_seed_kinds(self):
        self.assertEqual(costdefaults.SEED_KINDS, ("dream", "compact"))

    def test_setup_and_hire_seed_compact_too(self):
        from synthetics import setup
        self.assertEqual(setup.ROUTINE_KINDS.split(","), ["dream", "hourly-check", "compact"])
        src = (REPO / "synthetics" / "hire.py").read_text(encoding="utf-8")
        self.assertIn('s.routine_seed(["dream", "hourly-check", "compact"])', src)


# ---- shared root for T4-T6 ---------------------------------------------------------------------------------------
class Root(unittest.TestCase):
    """Homes: ana (no key, routines seeded: on the defaults), bo (no key, no routines: enforce but no compact),
    cy (explicit measure with R 3.5, worker runtime state published, no routines), di (explicit off, no state)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "root"
        self.root.mkdir(mode=0o700)
        self.h = {n: self.root / n for n in ("ana", "bo", "cy", "di")}
        for n, home in self.h.items():
            with Store(home) as s:
                s.initialize(n.title(), "engineer")
                if n == "ana":
                    s.routine_seed(["dream", "compact"])
        cy = baseline(context_budget={"mode": "measure", "R": 3.5})
        runtime.write_atomic(self.h["cy"] / runtime.CONFIG_FILE, cy)
        with Store(self.h["cy"]) as s:
            runtime.Controller(self.h["cy"], cy).start(s)
        (self.h["di"] / runtime.CONFIG_FILE).write_text(json.dumps({"context_budget": {"mode": "off"}}))

    def cost(self, *argv, env=None):
        return call(["--home", str(self.h["ana"]), "upgrade", "cost-defaults", *argv], env=env)


# ---- T4 doctor ---------------------------------------------------------------------------------------------------
class Doctor(Root):
    def lines(self, name):
        report = doctor.diagnose(self.h[name])
        return [f for f in report["findings"] if f["code"] == "cost_defaults"], report

    def test_clean_home_has_none(self):
        found, report = self.lines("ana")
        self.assertEqual(found, [])
        self.assertEqual(report["context_budget"]["cost_defaults"], [])

    def test_enforce_without_compact_is_named(self):
        found, _ = self.lines("bo")
        details = [f["detail"] for f in found]
        self.assertEqual(len(found), 2, details)
        self.assertTrue(details[0].startswith("no open dream routine"), details)
        self.assertTrue(details[1].startswith("enforce but no compact routine"), details)
        self.assertTrue(all(f["level"] == "warning" for f in found))
        self.assertTrue(all("upgrade cost-defaults" in d for d in details))

    def test_explicit_measure_and_off(self):
        for name, mode in (("cy", "measure"), ("di", "off")):
            with self.subTest(name=name):
                details = [f["detail"] for f in self.lines(name)[0]]
                self.assertEqual(len(details), 3, details)
                self.assertTrue(details[0].startswith("context_budget explicitly %s" % mode), details)
                self.assertTrue(details[2].startswith("no open compact routine"), details)

    def test_warning_does_not_fail_doctor(self):
        report = doctor.diagnose(self.h["bo"])
        self.assertFalse(any(f["level"] == "error" and f["code"] == "cost_defaults" for f in report["findings"]))


# ---- T5 upgrade cost-defaults ------------------------------------------------------------------------------------
class Upgrade(Root):
    def test_dry_run_writes_nothing(self):
        before = tree_digest(self.root)
        code, out, err = self.cost("--all-homes", "--by", "vesper")
        self.assertEqual(code, 0, err)
        self.assertEqual(tree_digest(self.root), before)
        self.assertIn("dry run: nothing written; run again with --confirm", out)
        lines = {n: [ln for ln in out.splitlines() if "/%s (" % n in ln][0] for n in self.h}
        self.assertIn("-> already on the cost defaults", lines["ana"])
        self.assertIn("enforce (default); dream no, compact no -> would seed dream, compact", lines["bo"])
        self.assertIn("measure (explicit); dream no, compact no -> would seed dream, compact; would request "
                      "context_budget enforce", lines["cy"])
        self.assertIn("off (explicit)", lines["di"])

    def test_dry_run_opens_no_store(self):
        with mock.patch("synthetics.store.Store.__init__", side_effect=AssertionError("Store opened")):
            code, out, err = self.cost("--all-homes", "--by", "vesper")
        self.assertEqual(code, 0, err)

    def test_one_home_without_all_homes(self):
        code, out, err = call(["--home", str(self.h["bo"]), "upgrade", "cost-defaults", "--by", "vesper"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len([ln for ln in out.splitlines() if ln.startswith("home ")]), 1, out)

    def test_confirm_seeds_and_requests(self):
        code, out, err = self.cost("--all-homes", "--by", "vesper", "--confirm")
        self.assertEqual(code, 0, err)
        for n in self.h:
            self.assertEqual(open_kinds(self.h[n]), ["compact", "dream"], n)
        with Store(self.h["cy"]) as s:
            reqs = s.runtime_requests()
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["status"], "requested")
        self.assertEqual(reqs[0]["requested_by"], "vesper")
        self.assertEqual(reqs[0]["settings"]["context_budget"], {"mode": "enforce", "R": 3.5})
        di = [ln for ln in out.splitlines() if "/di (" in ln][0]
        self.assertIn("not requested: this worker has no runtime state", di)
        with Store(self.h["bo"]) as s:
            self.assertEqual(s.runtime_requests(), [])

    def test_second_run_changes_nothing(self):
        self.assertEqual(self.cost("--all-homes", "--by", "vesper", "--confirm")[0], 0)
        before = {n: open_kinds(h) for n, h in self.h.items()}
        with Store(self.h["cy"]) as s:
            first = s.runtime_requests()
        code, out, err = self.cost("--all-homes", "--by", "vesper", "--confirm")
        self.assertEqual(code, 0, err)
        self.assertEqual({n: open_kinds(h) for n, h in self.h.items()}, before)
        with Store(self.h["cy"]) as s:
            self.assertEqual(s.runtime_requests(), first)

    def test_keep_skips_a_home(self):
        code, out, err = self.cost("--all-homes", "--by", "vesper", "--confirm", "--keep", str(self.h["cy"]))
        self.assertEqual(code, 0, err)
        self.assertEqual(open_kinds(self.h["cy"]), [])
        with Store(self.h["cy"]) as s:
            self.assertEqual(s.runtime_requests(), [])
        self.assertIn("kept (--keep): unchanged", [ln for ln in out.splitlines() if "/cy (" in ln][0])
        self.assertEqual(open_kinds(self.h["bo"]), ["compact", "dream"])

    def close_as_done(self, name, kind):
        with Store(self.h[name]) as s:
            work = [w for w in s._all("works") if (w.get("routine") or {}).get("kind") == kind][0]
            with s._tx():
                s._routine_save(work, work["routine"], work["updated_at"], "test.done", status="done")

    def test_a_done_routine_is_named_not_reseeded(self):
        # routine_seed counts a done routine as existing, so the step must say how to restore it, not claim success
        self.close_as_done("ana", "compact")
        self.assertEqual(costdefaults.state(self.h["ana"])["problems"],
                         ["enforce but no compact routine (closed as done: `synthetics --home %s routine restore "
                          "compact`)" % self.h["ana"]])
        code, out, err = self.cost("--by", "vesper")
        self.assertIn("-> not seed compact: closed as done; restore with", out)
        code, out, err = self.cost("--by", "vesper", "--confirm")
        self.assertEqual(code, 0, err)
        self.assertIn("not seeded: compact closed as done", out)
        self.assertEqual(open_kinds(self.h["ana"]), ["dream"])

    def test_a_torn_down_routine_is_seeded_again(self):
        with Store(self.h["ana"]) as s:
            s.routine_teardown(["compact"])
        self.assertEqual(open_kinds(self.h["ana"]), ["dream"])
        self.assertEqual(self.cost("--by", "vesper", "--confirm")[0], 0)
        self.assertEqual(open_kinds(self.h["ana"]), ["compact", "dream"])

    def test_keep_naming_no_home_is_a_usage_error(self):
        code, out, err = self.cost("--all-homes", "--by", "vesper", "--keep", str(self.root / "zz"))
        self.assertEqual(code, 2)
        self.assertIn("--keep names no home", err)

    def test_refused_inside_a_session(self):
        before = tree_digest(self.root)
        code, out, err = self.cost("--all-homes", "--by", "vesper", "--confirm",
                                   env={authority.SESSION_ENV: "run-x", authority.HOME_ENV: str(self.h["bo"])})
        self.assertEqual(code, 1)
        self.assertIn("owner-only", err)
        self.assertEqual(open_kinds(self.h["bo"]), [])
        del before  # the refusal writes an audit row; the routines are what must not change

    def test_by_is_required(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                self.cost("--all-homes")


# ---- T6 upgrade check + sheet ------------------------------------------------------------------------------------
class Check(Root):
    def test_step_is_last_and_names_each_cause(self):
        self.assertEqual(upgradecheck.STEPS[-1], "cost_defaults")
        r = upgradecheck.check(self.h["ana"])
        steps = [s["step"] for s in r["remaining"]]
        self.assertEqual(steps[-1], "cost_defaults")
        detail = r["remaining"][-1]["detail"]
        self.assertIn("upgrade cost-defaults --all-homes --by NAME", detail)
        self.assertIn("enforce but no compact routine", detail)
        self.assertNotIn("/ana (", detail)
        rows = {Path(h["home"]).name: h["cost_defaults"] for h in r["homes"]}
        self.assertEqual(rows["ana"], [])
        self.assertEqual(len(rows["cy"]), 3)

    def test_after_the_step_nothing_about_cost_remains(self):
        self.cost("--all-homes", "--by", "vesper", "--confirm", "--keep", str(self.h["di"]))
        r = upgradecheck.check(self.h["ana"])
        detail = [s for s in r["remaining"] if s["step"] == "cost_defaults"][0]["detail"]
        self.assertIn("/di (", detail)
        for n in ("ana", "bo"):
            self.assertNotIn("/%s (" % n, detail)

    def test_sheet_names_the_command_and_the_cases(self):
        flat = " ".join(SHEET.read_text(encoding="utf-8").split())
        self.assertIn("## 0.2.0 -> 0.2.1: cost defaults", SHEET.read_text(encoding="utf-8"))
        self.assertIn("13. **cost defaults** (required", flat)
        self.assertIn("synthetics --home H upgrade cost-defaults --all-homes --by NAME --confirm", flat)
        self.assertIn("enforce but no compact routine", flat)
        self.assertIn("`--keep HOME`", flat)
        self.assertIn("The Codex executor has no per-session cost cap yet", flat)
        self.assertIn("`--budget` (per session, USD) stops only Claude sessions", flat)


if __name__ == "__main__":
    unittest.main()
