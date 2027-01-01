"""Distribution D2 (reviews/distribution/P0.md §4; Codex GO event-a5eceb69, rulings event-3f4b2803, always-on
event-cf6e2325): `synthetics setup` takes an empty home to an installed employee with a Postern channel in one owner
command, and a rerun resumes without rewriting anything. Every test passes --no-start and its own launch-agents,
key and Postern directories, so launchctl and the real ~/Library are never touched."""
import hashlib
import json
import os
import plistlib
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import capture, install, readiness, setup
from synthetics.store import SESSION_ENV

REPO = Path(__file__).resolve().parent.parent
ALL_FLAGS_HELP = "Usage: lookalike [options]\n" + "\n".join("  %s  x" % f for f in readiness.PROBE_FLAGS)


def fake_cli(directory, help_text=ALL_FLAGS_HELP, name="claude"):
    path = Path(directory) / name
    path.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "9.9.9 (fake)"; exit 0; fi\n'
                    "cat <<'EOF'\n%s\nEOF\n" % help_text)
    path.chmod(0o700)
    return str(path)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class SetupCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.addCleanup(self._tmp.cleanup)
        self.home = self.tmp / "home"
        self.agents = self.tmp / "agents"
        self.keys = self.tmp / "keys"
        self.postern = self.tmp / "postern"
        self.claude = fake_cli(self.tmp)

    def run_setup(self, *extra, owner="alex", new=True, env=None):
        argv = [sys.executable, "-B", "-m", "synthetics", "--home", str(self.home), "setup", "--json",
                "--owner", owner, "--executor", self.claude, "--postern-dir", str(self.postern),
                "--key-dir", str(self.keys), "--launch-agents-dir", str(self.agents), "--no-start"]
        if new:
            argv += ["--name", "Ada", "--role", "helper"]
        child = {k: v for k, v in os.environ.items() if k != SESSION_ENV}
        child["PYTHONPATH"] = str(REPO)
        child.update(env or {})
        done = subprocess.run(argv + list(extra), cwd=str(REPO), env=child, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=300)
        try:
            result = json.loads(done.stdout)
        except ValueError:
            result = None
        return done, result

    def states(self, result):
        return {s["step"]: s["state"] for s in result["steps"]}

    def identity(self):
        conn = sqlite3.connect(str(self.home / "state.sqlite3"))
        try:
            return json.loads(conn.execute("SELECT data FROM identity").fetchone()[0])
        finally:
            conn.close()

    def plist(self, label):
        with open(self.agents / (label + ".plist"), "rb") as handle:
            return plistlib.load(handle)

    def labels(self):
        ident = self.identity()
        return install.worker_label(ident), install.ADAPTER_PREFIX + "postern-" + hashlib.sha256(
            ident["id"].encode()).hexdigest()[:16]


class FreshInstallTests(SetupCase):
    def test_fresh_home_runs_every_step_and_stops_at_ready_when_not_started(self):
        done, result = self.run_setup()
        self.assertEqual(done.returncode, 1, done.stderr)  # --no-start: installed but not running, so not ready
        self.assertEqual(self.states(result), {"preflight": "ok", "employee": "done", "channel": "done",
                                               "routines": "ok", "worker": "done", "adapter": "done",
                                               "ready": "todo"})
        self.assertFalse(result["ok"])
        humans = json.loads(capture.humans_path(self.home).read_text())
        self.assertEqual(humans["default_human"], "alex")
        self.assertEqual(humans["senders"], ["alex"])
        self.assertEqual(humans["channel_prefixes"], ["postern:"])

    def test_home_made_by_setup_is_fully_known_to_satchel(self):
        # Codex ruling event-160f1bf9: every file setup leaves in the home must be on Satchel's lists.
        from synthetics import satchel
        self.run_setup()
        included, excluded = satchel.inventory(self.home)  # raises unknown_home_file on anything unlisted
        self.assertIn("humans.json", included)
        self.assertFalse((self.home / "postern.json").exists())  # the Postern config lives outside the home

    def test_channel_routes_the_owner_with_a_private_key_and_postern_config(self):
        self.run_setup()
        ident = self.identity()
        name = "postern-" + hashlib.sha256(ident["id"].encode()).hexdigest()[:8]
        key = self.keys / (name + ".key")
        self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
        listed = json.loads(subprocess.run(
            [sys.executable, "-B", "-m", "synthetics", "--home", str(self.home), "channel", "list"], cwd=str(REPO),
            capture_output=True, text=True, stdin=subprocess.DEVNULL, env=dict(os.environ, PYTHONPATH=str(REPO))
        ).stdout)
        mine = [c for c in listed if c["id"] == name]
        self.assertEqual(mine[0]["routes"], ["alex"])
        self.assertEqual(mine[0]["source_prefixes"], ["postern:"])
        config = self.postern / "postern.json"
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.postern / "inbox").stat().st_mode), 0o700)
        self.assertEqual(json.loads(config.read_text()),
                         {"v": 1, "channel": name, "key_file": str(key), "homes": [str(self.home)],
                          "inbox": "inbox", "outbox": "outbox"})

    def test_postern_files_are_private_under_a_permissive_umask(self):
        old = os.umask(0o022)
        try:
            self.run_setup()
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE((self.postern / "postern.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.postern / "inbox").stat().st_mode), 0o700)

    def test_routines_are_seeded(self):
        self.run_setup()
        listed = subprocess.run([sys.executable, "-B", "-m", "synthetics", "--home", str(self.home), "routine",
                                 "list"], cwd=str(REPO), capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                env=dict(os.environ, PYTHONPATH=str(REPO))).stdout
        self.assertIn('"dream"', listed)
        self.assertIn('"hourly-check"', listed)

    def test_worker_plist_has_no_daily_limit_notifies_the_owner_and_stays_on(self):
        # F8 (daily limit 0 by default) and A1 (event-cf6e2325: RunAtLoad + KeepAlive, no daily command).
        self.run_setup()
        worker, adapter = self.labels()
        wp = self.plist(worker)
        argv = wp["ProgramArguments"]
        self.assertEqual(float(argv[argv.index("--daily-limit") + 1]), 0.0)
        self.assertEqual(argv[argv.index("--limit-notify") + 1], "alex")
        self.assertIn("--runtime-config", argv)
        self.assertEqual(argv[argv.index("--claude") + 1], self.claude)
        self.assertTrue(wp["RunAtLoad"])
        self.assertEqual(wp["KeepAlive"], {"SuccessfulExit": False})
        self.assertTrue(readiness.autostart(wp)["ok"])
        ap = self.plist(adapter)
        self.assertEqual(ap["ProgramArguments"][-5:], ["synthetics", "postern", "run", "--config",
                                                       str(self.postern / "postern.json")])
        self.assertTrue(ap["RunAtLoad"])
        self.assertIs(ap["KeepAlive"], True)


class ResumeTests(SetupCase):
    def test_rerun_is_a_no_op(self):
        self.run_setup()
        worker, adapter = self.labels()
        before = {p.name: sha(p) for p in list(self.agents.iterdir()) + [self.postern / "postern.json",
                                                                         capture.humans_path(self.home)]}
        done, result = self.run_setup(new=False)
        self.assertEqual(self.states(result), {"preflight": "ok", "employee": "already", "channel": "already",
                                               "routines": "ok", "worker": "already", "adapter": "already",
                                               "ready": "todo"})
        after = {p.name: sha(p) for p in list(self.agents.iterdir()) + [self.postern / "postern.json",
                                                                        capture.humans_path(self.home)]}
        self.assertEqual(before, after)
        conn = sqlite3.connect(str(self.home / "state.sqlite3"))
        try:
            welcomes = sum(1 for (d,) in conn.execute("SELECT data FROM events")
                           if json.loads(d).get("kind") == "onboarding")
        finally:
            conn.close()
        self.assertEqual(welcomes, 1)

    def test_changed_worker_arguments_need_reinstall(self):
        self.run_setup()
        worker, _ = self.labels()
        path = self.agents / (worker + ".plist")
        before = sha(path)
        done, result = self.run_setup("--daily-limit", "5", new=False)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(result["failed"], "worker")
        self.assertIn("--reinstall", result["steps"][-1]["detail"])
        self.assertEqual(sha(path), before)
        self.assertNotIn("adapter", self.states(result))
        done, result = self.run_setup("--daily-limit", "5", "--reinstall", new=False)
        self.assertEqual(self.states(result)["worker"], "done")
        argv = self.plist(worker)["ProgramArguments"]
        self.assertEqual(float(argv[argv.index("--daily-limit") + 1]), 5.0)

    def test_existing_home_with_another_owner_is_refused_before_any_install(self):
        self.run_setup()
        for child in self.agents.iterdir():
            child.unlink()
        done, result = self.run_setup(owner="mallory", new=False)
        self.assertEqual(result["failed"], "employee")
        self.assertIn("'alex'", result["steps"][-1]["detail"])
        self.assertEqual(list(self.agents.iterdir()), [])
        self.assertEqual(json.loads(capture.humans_path(self.home).read_text())["default_human"], "alex")

    def test_postern_config_with_other_settings_is_refused(self):
        self.postern.mkdir(mode=0o700)
        (self.postern / "postern.json").write_text('{"v": 1, "channel": "someone-else"}\n')
        done, result = self.run_setup()
        self.assertEqual(result["failed"], "channel")
        self.assertIn("--postern-dir", result["steps"][-1]["detail"])
        self.assertFalse(self.agents.exists())
        self.assertEqual(json.loads((self.postern / "postern.json").read_text())["channel"], "someone-else")


class RefusalTests(SetupCase):
    def test_executor_missing_a_flag_fails_preflight_before_the_home_exists(self):
        self.claude = fake_cli(self.tmp, ALL_FLAGS_HELP.replace("--no-chrome", "--chrome"), name="old")
        done, result = self.run_setup()
        self.assertEqual(result["failed"], "preflight")
        self.assertIn("--no-chrome", result["steps"][-1]["detail"])
        self.assertFalse(self.home.exists())

    def test_without_claude_setup_says_what_to_install_before_the_home_exists(self):
        empty = self.tmp / "nobody"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(empty), "PATH": str(empty)}):
            made = setup.Setup(self.home, "alex", name="Ada", role="helper")
            with self.assertRaises(setup.SetupError) as caught:
                made.preflight()
        for words in ("Claude isn't installed here", "https://claude.com/claude-code", "sign in", "--executor"):
            self.assertIn(words, str(caught.exception))
        self.assertFalse(self.home.exists())
        with self.assertRaises(setup.SetupError) as caught:  # a path the owner named keeps its own message
            setup.Setup(self.home, "alex", name="Ada", role="helper", executor=str(empty / "claude")).preflight()
        self.assertIn("is not an executable file", str(caught.exception))

    def test_new_home_needs_name_and_role(self):
        done, result = self.run_setup(new=False)
        self.assertEqual(result["failed"], "employee")
        self.assertIn("--name and --role", result["steps"][-1]["detail"])
        self.assertFalse(self.agents.exists())

    def test_bad_owner_id_is_refused(self):
        done, result = self.run_setup(owner="alex smith")
        self.assertEqual(result["failed"], "preflight")
        self.assertFalse(self.home.exists())

    def test_refused_inside_a_session(self):
        done, result = self.run_setup(env={SESSION_ENV: "run-x"})
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("refused inside an employee session", done.stderr)
        self.assertFalse(self.home.exists())
        self.assertFalse(self.agents.exists())

    def test_setup_run_refuses_a_session_env_even_when_called_directly(self):
        os.environ[SESSION_ENV] = "run-x"
        self.addCleanup(os.environ.pop, SESSION_ENV, None)
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, "", "test runner: no child commands expected")

        # Same isolated dirs as run_setup, start=False and a refusing runner:
        # if the session guard ever stops refusing, this run must not reach
        # ~/Library/LaunchAgents, the real key dir or a live launchctl.
        with self.assertRaises(setup.SetupError):
            setup.Setup(self.home, "alex", name="Ada", role="helper", executor=self.claude,
                        postern_dir=self.postern, key_dir=self.keys, launch_agents_dir=self.agents,
                        start=False, runner=runner).run()
        self.assertEqual(calls, [])
        self.assertFalse(self.home.exists())
        self.assertFalse(self.agents.exists())
        self.assertFalse(self.keys.exists())
        self.assertFalse(self.postern.exists())


class HelperTests(unittest.TestCase):
    def test_child_env_drops_session_variables(self):
        env = {"PATH": "/bin", SESSION_ENV: "run-x", "SYNTHETICS_SESSION_TOKEN": "t"}
        old = dict(os.environ)
        try:
            os.environ.clear()
            os.environ.update(env)
            child = setup._child_env()
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(child, {"PATH": "/bin"})

    def test_every_child_command_runs_without_the_session_env(self):
        seen = []

        def runner(cmd, **kw):
            seen.append(kw["env"])
            return subprocess.CompletedProcess(cmd, 0, "[]", "")

        with tempfile.TemporaryDirectory() as tmp:
            old = os.environ.get(SESSION_ENV)
            os.environ[SESSION_ENV] = "run-x"
            try:
                setup.Setup(tmp, "alex", runner=runner).cli("channel", "list")
            finally:
                if old is None:
                    os.environ.pop(SESSION_ENV, None)
                else:
                    os.environ[SESSION_ENV] = old
        self.assertEqual(len(seen), 1)
        self.assertNotIn(SESSION_ENV, seen[0])

    def test_wait_started_is_bounded_and_sees_the_seeded_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = setup.Setup(tmp, "alex")
            ticks = iter(range(0, 1000))
            slept = []
            self.assertFalse(s.wait_started(wait=5, clock=lambda: next(ticks), sleep=slept.append))
            self.assertLessEqual(len(slept), 6)
            self.assertGreaterEqual(len(slept), 4)
            (Path(tmp) / "runtime.json").write_text("{}")
            self.assertTrue(s.wait_started(wait=5, clock=lambda: 0, sleep=slept.append))


if __name__ == "__main__":
    unittest.main()
