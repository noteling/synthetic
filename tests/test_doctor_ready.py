"""Distribution D1 (reviews/distribution/P0.md §2, §4 step 6; Codex GO event-a5eceb69): `doctor --ready` gives one
pass/fail verdict for "this employee can answer its owner", and `doctor --executor-probe` checks a Claude-CLI
lookalike's flags with `--help` (never a model call) and reports which path accepts its model name."""
import fcntl
import json
import os
import plistlib
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synthetics import brain, capture, doctor, install, readiness
from synthetics.store import Store

REPO = Path(__file__).resolve().parent.parent
ALL_FLAGS_HELP = "Usage: lookalike [options]\n" + "\n".join("  %s  something" % f for f in readiness.PROBE_FLAGS)


def fake_cli(directory, help_text, name="lookalike", sleep=None):
    path = Path(directory) / name
    body = "#!/bin/sh\n"
    if sleep:
        body += "sleep %s\n" % sleep
    body += 'if [ "$1" = "--version" ]; then echo "9.9.9 (Lookalike)"; exit 0; fi\n'
    body += "cat <<'EOF'\n%s\nEOF\n" % help_text
    path.write_text(body)
    path.chmod(0o700)
    return str(path)


PMSET_AWAKE = """System-wide power settings:
Currently in use:
 standby              1
 Sleep On Power Button 1
 disksleep            10
 sleep                0
 displaysleep         0
"""
PMSET_SLEEPS = PMSET_AWAKE.replace(" sleep                0", " sleep                1 (sleep prevented by ChatGPT, powerd)")
BATT_AC = "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t100%; charged; present: true\n"
BATT_ON = "Now drawing from 'Battery Power'\n -InternalBattery-0 (id=1)\t80%; discharging; present: true\n"


def pmset_runner(main, batt, fallback=None):
    def runner(argv, **kw):
        if argv[0] == readiness.PMSET:
            return subprocess.CompletedProcess(argv, 0, main if len(argv) == 2 else batt, "")
        return (fallback or subprocess.run)(argv, **kw)
    return runner


def codes(report, level=None):
    return {f["code"] for f in report["findings"] if level is None or f["level"] == level}


class ProbeFlagsTests(unittest.TestCase):
    def test_probe_flags_cover_every_flag_the_brain_passes(self):
        # Drift guard: a flag added to ClaudeBrain.command must be probed too. Built for real, with --add-dir and
        # --model present; the MCP server's own args (--home, --run-id) sit inside the --mcp-config JSON value.
        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp) / "h") as store:
                store.initialize("Example", "assistant")
            claude = brain.ClaudeBrain(Path(tmp) / "h", executable="/bin/echo")
            with mock.patch.object(brain.ClaudeBrain, "_granted_directories", return_value=[tmp]):
                argv = claude.command(run_id="run-x")
        used = {a for a in argv[1:] if re.fullmatch(r"--[a-zA-Z][a-zA-Z-]*", a)}
        self.assertIn("--add-dir", used)
        self.assertIn("--model", used)
        self.assertLessEqual(used, set(readiness.PROBE_FLAGS), used - set(readiness.PROBE_FLAGS))

    def test_model_route_names_the_path_that_accepts_a_name(self):
        native = readiness.model_route("claude-opus-5-5")
        self.assertTrue(native["runtime_json"])
        self.assertTrue(native["brain_config"])
        alias = readiness.model_route("eng-default")
        self.assertFalse(alias["runtime_json"])
        self.assertTrue(alias["brain_config"])
        self.assertIn("brain-config", alias["advice"])
        self.assertFalse(readiness.model_route("x" * 513)["brain_config"])
        self.assertFalse(readiness.model_route("")["brain_config"])


class ExecutorProbeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_all_flags_present_is_ok_and_reports_version(self):
        result = readiness.executor_probe(fake_cli(self.dir, ALL_FLAGS_HELP))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["missing_flags"], [])
        self.assertEqual(result["version"], "9.9.9 (Lookalike)")

    def test_missing_flag_is_listed_and_not_ok(self):
        text = ALL_FLAGS_HELP.replace("--no-chrome", "--chrome-off")
        result = readiness.executor_probe(fake_cli(self.dir, text))
        self.assertFalse(result["ok"])
        self.assertEqual(result["missing_flags"], ["--no-chrome"])

    def test_prefix_of_a_longer_flag_does_not_count(self):
        # "--tools-extra" must not satisfy "--tools"; "--model-list" must not satisfy "--model".
        text = ALL_FLAGS_HELP.replace("  --tools  ", "  --tools-extra  ").replace("  --model  ", "  --model-list  ")
        result = readiness.executor_probe(fake_cli(self.dir, text))
        self.assertEqual(sorted(result["missing_flags"]), ["--model", "--tools"])

    def test_meeting_flag_missing_is_not_a_failure(self):
        text = ALL_FLAGS_HELP.replace("--input-format", "--in-fmt")
        result = readiness.executor_probe(fake_cli(self.dir, text))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["missing_optional"], ["--input-format"])

    def test_hanging_cli_times_out_as_failure(self):
        result = readiness.executor_probe(fake_cli(self.dir, ALL_FLAGS_HELP, sleep=5), timeout=0.5)
        self.assertFalse(result["ok"])
        self.assertIn("timeout", result["error"])

    def wrapper(self, last):
        """A lookalike that is a script around another program, which hangs and writes its pid down."""
        path = self.dir / "wrapper"
        path.write_text("#!/bin/sh\nsleep 30 &\necho $! > '%s/new'\nmv '%s/new' '%s/pid'\n%s\n"
                        % (self.dir, self.dir, self.dir, last))
        path.chmod(0o700)
        return str(path)

    def assert_child_gone(self):
        pid = int((self.dir / "pid").read_text())
        (self.dir / "pid").unlink()
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
        self.fail("the wrapper's child is still running")

    def test_a_hanging_wrapper_leaves_no_process(self):
        for last in ("wait", "exit 0"):  # the script waits for its child, or ends while the child keeps the output open
            with self.subTest(last):
                result = readiness.executor_probe(self.wrapper(last), timeout=2)
                self.assertIn("timeout", result.get("error", ""))
                self.assert_child_gone()

    def test_ctrl_c_leaves_no_process(self):
        def interrupted(process, *args, **kw):
            end = time.monotonic() + 20
            while not (self.dir / "pid").exists() and time.monotonic() < end:
                time.sleep(0.02)
            raise KeyboardInterrupt
        with mock.patch.object(subprocess.Popen, "communicate", interrupted), self.assertRaises(KeyboardInterrupt):
            readiness.executor_probe(self.wrapper("wait"))
        self.assert_child_gone()

    def test_not_executable_is_failure_without_running(self):
        path = self.dir / "plain"
        path.write_text("x")
        path.chmod(0o600)
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("ran")):
            result = readiness.executor_probe(str(path))
        self.assertFalse(result["ok"])
        self.assertIn("not executable", result["error"])

    def test_probe_never_sends_a_prompt(self):
        seen = []

        def runner(argv, **kw):
            seen.append((list(argv), kw.get("input"), kw.get("stdin")))
            return subprocess.CompletedProcess(argv, 0, ALL_FLAGS_HELP, "")
        readiness.executor_probe(sys.executable, runner=runner)
        self.assertEqual([a[1:] for a, _, _ in seen], [["--version"], ["--help"]])
        for _, given, stdin in seen:
            self.assertIsNone(given)
            self.assertEqual(stdin, subprocess.DEVNULL)


class ReadyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "employee"
        with Store(self.home) as store:
            self.identity = store.initialize("Example", "assistant")
        capture.write_humans(self.home, {"version": 1, "default_human": "alex", "senders": ["alex"],
                                         "channel_prefixes": ["postern:"]})
        self.cli = fake_cli(self.root, ALL_FLAGS_HELP)
        (self.home / "runtime.json").write_text(json.dumps(dict(
            claude=self.cli, model="claude-opus-5-5", budget=100, timeout=60, poll=2, retry=60, daily_limit=0,
            limit_notify="alex", limit_allow=[])))
        self.agents = self.root / "agents"
        self.agents.mkdir()
        self.label = install.worker_label(self.identity)
        self.lock = None

    def tearDown(self):
        if self.lock:
            self.lock.close()
        self.tmp.cleanup()

    def route(self, routes=("alex",)):
        with Store(self.home) as store:
            store.channel_register("postern", "a" * 64, ["postern:"], "operator", routes=list(routes))

    def hold_worker_lock(self):
        self.lock = (self.home / "worker.lock").open("w")
        fcntl.flock(self.lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.lock.write(str(os.getpid()))
        self.lock.flush()

    def plist(self, pythonpath=str(REPO), cwd=str(REPO), python=sys.executable, extra=None):
        data = {"Label": self.label, "ProgramArguments": [python, "-u", "-m", "synthetics", "--home",
                                                          str(self.home), "serve"],
                "WorkingDirectory": cwd,
                "EnvironmentVariables": {"HOME": str(Path.home()), "PYTHONPATH": pythonpath, "PATH": "/usr/bin:/bin"}}
        data.update(extra or {})
        with (self.agents / (self.label + ".plist")).open("wb") as handle:
            plistlib.dump(data, handle)

    def diagnose(self, loaded=True, **kw):
        return doctor.diagnose(self.home, ready=True, launch_agents_dir=str(self.agents),
                               launchd=lambda label: (loaded, os.getpid() if loaded else None), **kw)

    def checks(self, report):
        return {c["check"]: c["ok"] for c in report["ready"]["checks"]}

    def test_complete_home_is_ready(self):
        self.route()
        self.hold_worker_lock()
        self.plist()
        report = self.diagnose()
        self.assertTrue(report["ready"]["ready"], report["ready"])
        self.assertTrue(all(self.checks(report).values()), report["ready"])
        origin = report["import_origin"]
        self.assertEqual(Path(origin["worker"]).resolve(), (REPO / "synthetics" / "__init__.py").resolve())

    def test_each_missing_piece_is_named(self):
        report = self.diagnose(loaded=False)
        self.assertFalse(report["ready"]["ready"])
        checks = self.checks(report)
        for name in ("worker_running", "launch_agent_loaded", "owner_routed", "import_origin"):
            self.assertFalse(checks[name], (name, report["ready"]))
        for name in ("identity", "owner", "runtime", "executor"):
            self.assertTrue(checks[name], (name, report["ready"]))
        self.assertTrue(report["ready"]["todo"])

    def test_channel_that_does_not_route_the_owner_is_not_ready(self):
        self.route(routes=("someone-else",))
        self.hold_worker_lock()
        self.plist()
        report = self.diagnose()
        self.assertFalse(self.checks(report)["owner_routed"])
        self.assertFalse(report["ready"]["ready"])

    def test_worker_importing_code_outside_its_pythonpath_is_an_error(self):
        # F4: the plist names one tree, but the interpreter imports another (here the cwd's copy).
        other = self.root / "other"
        (other / "synthetics").mkdir(parents=True)
        (other / "synthetics" / "__init__.py").write_text("")
        self.route()
        self.hold_worker_lock()
        self.plist(pythonpath=str(self.root / "elsewhere"), cwd=str(other))
        report = self.diagnose()
        self.assertFalse(self.checks(report)["import_origin"])
        self.assertIn("import_mismatch", codes(report, "error"))
        self.assertFalse(report["ok"])

    def test_bare_interpreter_with_other_code_is_a_shadow_warning(self):
        # A process without the plist's PYTHONPATH (a GUI app) would import different code: warn, still ready.
        self.route()
        self.hold_worker_lock()
        self.plist()
        real = str((REPO / "synthetics" / "__init__.py").resolve())

        def runner(argv, **kw):
            if argv[0] == readiness.PMSET:
                return subprocess.CompletedProcess(argv, 0, PMSET_AWAKE if len(argv) == 2 else BATT_AC, "")
            path = real if (kw.get("env") or {}).get("PYTHONPATH") else "/opt/stale/synthetics/__init__.py"
            return subprocess.CompletedProcess(argv, 0, path + "\n", "")
        report = self.diagnose(runner=runner)
        self.assertIn("import_shadow", codes(report, "warning"))
        self.assertTrue(self.checks(report)["import_origin"])
        self.assertTrue(report["ready"]["ready"], report["ready"])

    def test_always_on_settings_are_reported_and_only_warn(self):
        # A2 (David event-07da4850 via Codex event-cf6e2325): auto-start, sleep and AC power; warnings, never fixes.
        self.route()
        self.hold_worker_lock()
        self.plist()
        report = self.diagnose(runner=pmset_runner(PMSET_SLEEPS, BATT_ON))
        power = report["always_on"]["power"]
        self.assertEqual(power["sleep_minutes"], 1)
        self.assertEqual(power["sleep_prevented_by"], "ChatGPT, powerd")
        self.assertFalse(power["ac_power"])
        self.assertTrue({"host_sleeps", "on_battery", "autostart_off"} <= codes(report, "warning"), report["findings"])
        self.assertTrue(report["ready"]["ready"], report["ready"])
        quiet = self.diagnose(runner=pmset_runner(PMSET_AWAKE, BATT_AC))
        self.assertEqual(quiet["always_on"]["power"]["sleep_minutes"], 0)
        self.assertTrue(quiet["always_on"]["power"]["ac_power"])
        self.assertFalse({"host_sleeps", "on_battery"} & codes(quiet))

    def test_autostart_reads_run_at_load_and_keep_alive(self):
        self.assertTrue(readiness.autostart({"RunAtLoad": True, "KeepAlive": True})["ok"])
        self.assertTrue(readiness.autostart({"RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}})["ok"])
        self.assertFalse(readiness.autostart({"RunAtLoad": True, "KeepAlive": False})["ok"])
        self.assertFalse(readiness.autostart({"RunAtLoad": False, "KeepAlive": True})["ok"])
        self.assertFalse(readiness.autostart({"KeepAlive": True})["ok"])

    def test_plist_with_auto_start_has_no_autostart_warning(self):
        self.route()
        self.hold_worker_lock()
        self.plist(extra={"RunAtLoad": True, "KeepAlive": True})
        report = self.diagnose(runner=pmset_runner(PMSET_AWAKE, BATT_AC))
        self.assertTrue(report["always_on"]["auto_start"]["ok"])
        self.assertNotIn("autostart_off", codes(report))

    def test_pmset_missing_is_info_not_failure(self):
        self.route()
        self.hold_worker_lock()
        self.plist()

        def runner(argv, **kw):
            if argv[0] == readiness.PMSET:
                raise FileNotFoundError(argv[0])
            return subprocess.run(argv, **kw)
        report = self.diagnose(runner=runner)
        self.assertIn("power_unknown", codes(report, "info"))
        self.assertTrue(report["ready"]["ready"], report["ready"])

    def test_executor_probe_failure_blocks_ready(self):
        self.route()
        self.hold_worker_lock()
        self.plist()
        broken = fake_cli(self.root, ALL_FLAGS_HELP.replace("--strict-mcp-config", "--strict"), name="broken")
        report = self.diagnose(executor_probe=broken)
        self.assertEqual(report["executor_probe"]["missing_flags"], ["--strict-mcp-config"])
        self.assertIn("executor_flags_missing", codes(report, "error"))
        self.assertFalse(self.checks(report)["executor_probe"])
        self.assertFalse(report["ready"]["ready"])

    def test_any_doctor_error_blocks_ready(self):
        # An error no check covers (an invalid profile.json: sessions refuse to start) still blocks the verdict.
        self.route()
        self.hold_worker_lock()
        self.plist()
        (self.home / "profile.json").write_text("{")
        report = self.diagnose(runner=pmset_runner(PMSET_AWAKE, BATT_AC))
        self.assertIn("profile_invalid", codes(report, "error"))
        self.assertTrue(all(self.checks(report).values()), report["ready"])
        self.assertFalse(report["ready"]["ready"])
        self.assertTrue(any("profile_invalid" in t for t in report["ready"]["todo"]), report["ready"])

    def test_installed_but_unloaded_agent_is_not_ready(self):
        self.route()
        self.hold_worker_lock()
        self.plist()
        report = self.diagnose(loaded=False, runner=pmset_runner(PMSET_AWAKE, BATT_AC))
        self.assertFalse(self.checks(report)["launch_agent_loaded"])
        self.assertFalse(report["ready"]["ready"])

    def test_owner_must_be_a_human_sender(self):
        capture.write_humans(self.home, {"version": 1, "default_human": "alex", "senders": ["someone"],
                                         "channel_prefixes": ["postern:"]})
        self.route()
        self.hold_worker_lock()
        self.plist()
        report = self.diagnose(runner=pmset_runner(PMSET_AWAKE, BATT_AC))
        self.assertFalse(self.checks(report)["owner"])
        self.assertFalse(report["ready"]["ready"])

    def test_probe_uses_the_selected_executable_and_reports_the_model_route(self):
        report = doctor.diagnose(self.home, executor_probe="")
        self.assertEqual(report["executor_probe"]["executable"], self.cli)
        self.assertTrue(report["executor_probe"]["ok"], report["executor_probe"])
        self.assertEqual(report["executor_probe"]["model"]["model"], "claude-opus-5-5")
        self.assertTrue(report["executor_probe"]["model"]["runtime_json"])
        self.assertNotIn("ready", report)

    def test_probe_of_an_explicit_path_with_an_alias_model(self):
        report = doctor.diagnose(self.home, executor_probe=self.cli, probe_model="eng-default")
        model = report["executor_probe"]["model"]
        self.assertFalse(model["runtime_json"])
        self.assertTrue(model["brain_config"])
        self.assertIn("executor_model_needs_brain_config", codes(report, "info"))

    def test_without_flags_no_process_runs(self):
        self.route()
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected process")):
            report = doctor.diagnose(self.home)
        self.assertNotIn("ready", report)
        self.assertNotIn("executor_probe", report)
        self.assertEqual(report["channels"][0]["routes"], ["alex"])

    def test_ready_does_not_write_the_home(self):
        self.route()
        self.plist()
        before = {str(p): p.read_bytes() for p in self.home.rglob("*") if p.is_file()
                  and not p.name.endswith(("-shm", "-wal"))}
        self.diagnose()
        after = {str(p): p.read_bytes() for p in self.home.rglob("*") if p.is_file()
                 and not p.name.endswith(("-shm", "-wal"))}
        self.assertEqual(before, after)

    def test_cli_exit_code_follows_the_verdict(self):
        env = dict(os.environ, PYTHONPATH=str(REPO))
        env.pop("SYNTHETICS_SESSION_RUN", None)
        argv = [sys.executable, "-m", "synthetics", "--home", str(self.home), "doctor", "--ready", "--json",
                "--launch-agents-dir", str(self.agents)]
        result = subprocess.run(argv, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(json.loads(result.stdout)["ready"]["ready"])


class NoHomeTests(unittest.TestCase):
    """F2 (Codex GO event-e752c1e0): on a fresh account `doctor --executor-probe` met home_missing with no next
    step, and `doctor --ready` raised KeyError 'ready'. Now home_missing names the setup command (setup probes the
    executor itself) and --ready gives a NOT READY verdict instead of a traceback. Nothing runs, nothing is written."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "ada"
        self.env = dict(os.environ, PYTHONPATH=str(REPO), HOME=self.tmp.name)
        for name in ("SYNTHETICS_SESSION_RUN", "SYNTHETICS_HOME"):
            self.env.pop(name, None)

    def cli(self, *flags):
        argv = [sys.executable, "-m", "synthetics", "--home", str(self.home), "doctor"] + list(flags)
        return subprocess.run(argv, env=self.env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=60)

    def test_missing_home_names_the_setup_command(self):
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected process")):
            report = doctor.diagnose(self.home, executor_probe="")
        detail = [f["detail"] for f in report["findings"] if f["code"] == "home_missing"]
        self.assertEqual(len(detail), 1, report["findings"])
        self.assertIn("synthetics --home %s setup --owner" % self.home.resolve(), detail[0])
        self.assertIn("probes the executor", detail[0])
        self.assertNotIn("\n", detail[0])
        self.assertNotIn("executor_probe", report)
        self.assertNotIn("ready", report)
        self.assertFalse(self.home.exists())

    def test_probe_cli_without_home_prints_the_hint(self):
        result = self.cli("--executor-probe")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertIn("setup --owner", result.stdout)
        self.assertFalse(self.home.exists())

    def test_ready_without_home_is_not_ready_not_a_traceback(self):
        report = doctor.diagnose(self.home, ready=True)
        self.assertFalse(report["ready"]["ready"])
        self.assertIn("doctor errors: home_missing", report["ready"]["todo"])
        result = self.cli("--ready", "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(json.loads(result.stdout)["ready"]["ready"])
        text = self.cli("--ready", "--executor-probe")
        self.assertEqual(text.returncode, 1, text.stderr)
        self.assertEqual(text.stdout.splitlines()[0], "NOT READY")
        self.assertFalse(self.home.exists())

    def test_ready_with_unreadable_home_is_not_ready(self):
        self.home.mkdir()
        (self.home / "state.sqlite3").write_bytes(b"not a database, just text" * 64)
        report = doctor.diagnose(self.home, ready=True)
        self.assertIn("home_unreadable", codes(report, "error"))
        self.assertFalse(report["ready"]["ready"])
        self.assertIn("doctor errors: home_unreadable", report["ready"]["todo"])


if __name__ == "__main__":
    unittest.main()
