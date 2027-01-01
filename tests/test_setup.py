"""Distribution D2 (reviews/distribution/P0.md §4; Codex GO event-a5eceb69, rulings event-3f4b2803, always-on
event-cf6e2325): `synthetics setup` takes an empty home to an installed employee with a Postern channel in one owner
command, and a rerun resumes without rewriting anything. Every test passes --no-start and its own launch-agents,
key and Postern directories, so launchctl and the real ~/Library are never touched."""
import hashlib
import json
import os
import plistlib
import shutil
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
from tests.test_desk_setup import Case as DeskCase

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


def signing_cli(directory, owner, employee="", name="claude",
                help_text=ALL_FLAGS_HELP + "\n  auth   Manage authentication"):
    """A Claude whose `auth status` runs the shell line OWNER, or EMPLOYEE when asked the way an employee starts it.
    Each such call is written down with its API key variable."""
    path = Path(directory) / name
    path.write_text("""#!/bin/sh
case "$*" in
  --version) echo "9.9.9 (fake)"; exit 0;;
  --help) cat <<'EOF'
%s
EOF
  exit 0;;
  "auth status") echo "owner key=$ANTHROPIC_API_KEY run=$SYNTHETICS_SESSION_RUN" >> "$0.calls"
  %s;;
  "--setting-sources  auth status") echo "employee key=$ANTHROPIC_API_KEY" >> "$0.calls"
  %s;;
  *) echo "unexpected: $*" >> "$0.calls"; exit 9;;
esac
""" % (help_text, owner, employee))
    path.chmod(0o700)
    return str(path)


YES, NO = """echo '{"loggedIn": true}'""", """echo '{"loggedIn": false}'; exit 1"""


class SignInTests(SetupCase):
    def calls(self):
        path = Path(self.claude + ".calls")
        return path.read_text().splitlines() if path.exists() else []

    def test_nobody_signed_in_stops_before_the_home_exists(self):
        self.claude = signing_cli(self.tmp, NO, YES)
        done, result = self.run_setup()
        self.assertEqual((done.returncode, result["failed"]), (1, "preflight"))
        detail = result["steps"][-1]["detail"]
        for words in ("Nobody is signed in to Claude", self.claude, "run this command again"):
            self.assertIn(words, detail)
        self.assertFalse(self.home.exists())
        self.assertFalse(self.agents.exists())

    def test_signed_in_goes_on(self):
        self.claude = signing_cli(self.tmp, YES, YES)
        done, result = self.run_setup()
        self.assertEqual(self.states(result)["worker"], "done")
        self.assertIn("; signed in to Claude", result["steps"][0]["detail"])

    def test_an_api_key_of_the_owners_shell_is_no_reason_to_stop_or_to_sign_in(self):
        self.claude = signing_cli(self.tmp, YES, NO)
        done, result = self.run_setup(env={"ANTHROPIC_API_KEY": "made-up"})
        self.assertEqual(self.states(result)["worker"], "done")
        detail = result["steps"][0]["detail"]
        self.assertIn("works for you here, but not yet for an employee", detail)
        self.assertNotIn("sign in", detail)
        self.assertEqual(self.calls(), ["owner key=made-up run=", "employee key="])  # the worker never gets the key

    def test_any_unclear_answer_goes_on_and_says_it_could_not_check(self):
        for answer in ("echo oops; exit 1", "exit 3", "echo '[]'", """echo '{"loggedIn": "false"}'""", "echo '{}'"):
            for owner, employee in ((answer, NO), (YES, answer)):
                with self.subTest(owner=owner, employee=employee):
                    made = setup.Setup(self.home, "alex", executor=signing_cli(self.tmp, owner, employee))
                    made.preflight()
                    self.assertIn("couldn't check whether Claude is signed in", made.steps[0]["detail"])

    def test_a_check_that_hangs_goes_on(self):
        slow = signing_cli(self.tmp, "exec sleep 30", YES)
        self.assertEqual(readiness.sign_in(slow, dict(os.environ), dict(os.environ), timeout=0.5), "unknown")

    def test_a_cli_without_the_command_is_never_asked(self):  # it could take "auth status" for a prompt
        self.claude = signing_cli(self.tmp, NO, NO, help_text=ALL_FLAGS_HELP + "\n  --auth-dir  authentication")
        made = setup.Setup(self.home, "alex", executor=self.claude)
        made.preflight()
        self.assertIn("couldn't check", made.steps[0]["detail"])
        self.assertEqual(self.calls(), [])


@unittest.skipUnless(sys.platform == "darwin", "Desk is a Mac app")
class NextStepTests(DeskCase):
    """Ada and Bo belong to sam; Desk's own setup runs for real, without its service."""

    def setUp(self):
        super().setUp()
        self.apps = self.base / "Applications"
        (self.apps / "SyntheticsDesk.app").mkdir(parents=True)

    def line(self, home=None, name="Ada"):
        before = self.files()
        said = setup.next_step(home or self.ada, name, apps=[self.apps], connection=self.connection,
                               agents=self.base / "agents")
        self.assertEqual(self.files(), before)
        return said

    def test_without_the_app_it_says_how_to_get_it(self):
        (self.apps / "SyntheticsDesk.app").rmdir()
        self.assertIn("install Synthetics Desk", self.line())
        self.assertNotIn("open SyntheticsDesk", self.line())

    def test_with_the_app_it_says_what_to_press(self):
        self.assertIn("open SyntheticsDesk, choose Set Up\u2026, then Set Up", self.line())
        self.setup_desk()
        self.assertEqual(self.line(), "Next: open SyntheticsDesk and talk to Ada.")
        self.assertIn("Set Up Again\u2026", self.line(self.hire("cy", "Cy"), "Cy"))

    def test_a_folder_set_up_again_under_the_same_name(self):
        self.setup_desk()
        shutil.rmtree(self.ada)
        self.assertIn("Set Up Again\u2026", self.line(self.hire("ada", "Ada")))

    def test_desk_for_someone_else_is_not_recommended(self):
        self.setup_desk()
        said = self.line(self.hire("cy", "Cy", owner="kim"), "Cy")
        self.assertIn("Desk can't show Cy (its owner is kim)", said)
        self.assertNotIn("open SyntheticsDesk", said)

    def test_two_owners_and_no_desk_yet(self):
        said = self.line(self.hire("cy", "Cy", owner="kim"), "Cy")
        self.assertIn("Next: talk to Cy", said)
        self.assertNotIn("open SyntheticsDesk", said)

    def test_desk_for_another_folder_is_not_recommended(self):
        self.setup_desk()
        other = self.base / "elsewhere" / "ada"
        said = self.line(other)
        self.assertIn("Desk shows the employees in %s" % self.root, said)
        self.assertNotIn("open SyntheticsDesk", said)

    def test_an_unreadable_desk_file_never_breaks_setup(self):
        self.app.mkdir()
        self.connection.path.write_text("{")
        self.assertIn("Next: talk to Ada", self.line())


class ClosingLineTests(unittest.TestCase):
    def closing(self, ok=True, sign_in="yes", adapter=None, start=True):
        import argparse
        import contextlib
        import io
        parser = argparse.ArgumentParser()
        setup.add_parser(parser.add_subparsers())
        args = parser.parse_args(["setup", "--owner", "alex"] + ([] if start else ["--no-start"]))

        def run(made):
            made.identity, made.sign_in = {"name": "Ada"}, sign_in
            return dict({"ok": ok, "steps": []}, **(
                {"adapter": dict(label="L", sender="alex", source_prefix="acme:", key_file="K")} if adapter
                else {"postern": {}}))
        out = io.StringIO()
        with mock.patch.object(setup.Setup, "run", run), mock.patch.object(setup, "next_step", lambda *a: "NEXT"), \
                contextlib.redirect_stdout(out):
            code = setup.cli(args, "/nowhere/ada")
        self.assertEqual(code, 0 if ok else 1)
        return out.getvalue()

    def test_each_outcome_has_its_own_last_line(self):
        self.assertEqual(self.closing(), "NEXT\n")
        self.assertIn("not yet for an employee", self.closing(sign_in="owner_only"))
        self.assertIn("Not ready yet", self.closing(ok=False))
        self.assertEqual(self.closing(ok=False, start=False), "")
        self.assertIn("your adapter L", self.closing(adapter=True))
        self.assertNotIn("NEXT", self.closing(adapter=True))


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
