"""Git in an employee's folder must not find a checkout that the home happens to sit in.

Each test builds a repository with a home inside it (outer/.synthetics/ada), as on the Mac where this went wrong, and
lets a stand-in CLI, or a job, run real git from the workspace.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import jobs
from synthetics.brain import BrainError, ClaudeBrain
from synthetics.codexbrain import CodexBrain
from synthetics.floorsession import MeetingSession
from synthetics.store import Store

ROOT = Path(__file__).resolve().parent.parent
NAME = "GIT_CEILING_DIRECTORIES"

# Run from the workspace: where does git end up from each folder? None means it refused.
PROBE = '''
import json, os, subprocess, sys
if sys.argv[1:] == ["login", "status"]:  # Codex is asked this first, outside the workspace
    sys.exit(print("Logged in using ChatGPT"))
def top(folder):
    out = subprocess.run(["git", "-C", folder, "rev-parse", "--show-toplevel"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
    return out.stdout.strip() if out.returncode == 0 else None
seen = dict((name, top(folder)) for name, folder in json.loads(%r).items())
seen["value"] = os.environ.get("GIT_CEILING_DIRECTORIES")
seen["argv"] = sys.argv[1:]
with open(%r + ".part", "w") as handle:
    json.dump(seen, handle)
os.replace(%r + ".part", %r)
'''


class GitCeiling(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        # Neither this run's own ceiling nor its git settings may decide the result.
        kept = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        kept.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        environment = patch.dict(os.environ, kept, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.outer = self.base / "outer"
        self.homes = self.outer / ".synthetics"
        self.home = self.homes / "ada"
        self.workspace = self.home / "workspace"
        self.clone = self.workspace / "clone"
        for folder in (self.outer / "src", self.homes / "ben" / "workspace", self.workspace / "notes", self.clone / "src"):
            folder.mkdir(parents=True)
        for repository in (self.outer, self.clone):
            subprocess.run(["git", "init", "-q", str(repository)], check=True, stdin=subprocess.DEVNULL)
        self.result = self.base / "seen.json"
        folders = dict(workspace=".", notes="notes", home="..", neighbour=str(self.homes / "ben" / "workspace"),
                       clone="clone", clone_src="clone/src", outer=str(self.outer), outer_src=str(self.outer / "src"))
        self.probe = self.base / "probe"
        self.probe.write_text("#!%s\n" % sys.executable
                              + PROBE % (json.dumps(folders), str(self.result), str(self.result), str(self.result)))
        self.probe.chmod(0o700)

    def seen(self):
        end = time.monotonic() + 30
        while not self.result.exists() and time.monotonic() < end:
            time.sleep(0.05)
        self.assertTrue(self.result.exists(), "the probe never ran")
        data = json.loads(self.result.read_text())
        self.result.unlink()
        return data

    def check(self, data):
        for name in ("workspace", "notes", "home", "neighbour"):
            self.assertIsNone(data[name], "git in %s found a repository" % name)
        for name in ("clone", "clone_src"):
            self.assertEqual(data[name], str(self.clone), name)
        for name in ("outer", "outer_src"):  # named by path: deliberate, still works
            self.assertEqual(data[name], str(self.outer), name)

    def claude(self):
        with self.assertRaises(BrainError):  # the stand-in gives no answer; only what it saw matters
            ClaudeBrain(self.home, executable=str(self.probe)).run({})
        return self.seen()

    def job(self, **changes):
        with Store(self.home) as store:
            store.initialize("Ada", "Maintainer")
            work = store.work_put("Look at git")["id"]
            run = store.run_begin()["id"]
        env = dict(os.environ, SYNTHETICS_SESSION_RUN=run, SYNTHETICS_HOME=str(self.home), PYTHONPATH=str(ROOT), **changes)
        before = os.getcwd()
        os.chdir(str(self.workspace))
        try:
            job = jobs.start(self.home, work, [str(self.probe)], env=env)
        finally:
            os.chdir(before)
        data = self.seen()
        end = time.monotonic() + 30
        while not (Path(job["dir"]) / "exit.json").exists() and time.monotonic() < end:
            time.sleep(0.05)
        return data

    def test_the_setup_shows_the_problem(self):
        subprocess.run([str(self.probe)], cwd=str(self.workspace), check=True)
        self.assertEqual(self.seen()["workspace"], str(self.outer))

    def test_claude_session(self):
        self.check(self.claude())

    def test_codex_session(self):
        with self.assertRaises(BrainError):
            CodexBrain(self.home, executable=str(self.probe)).run({})
        data = self.seen()
        self.check(data)
        policy = [a for a in data["argv"] if a.startswith("shell_environment_policy.set=")]
        self.assertEqual(len(policy), 1)
        self.assertIn('"%s" = "%s"' % (NAME, self.homes), policy[0])  # what Codex gives its shell

    def test_meeting_session(self):
        session = MeetingSession(self.home, "run-test", "m1", "brief", lambda *a, **k: None, executable=str(self.probe))
        with patch.object(session, "command", return_value=[str(self.probe)]):
            session.start()
            self.addCleanup(session.stop)
            self.check(self.seen())

    def test_job(self):
        self.check(self.job())

    def test_a_value_already_set_is_kept(self):
        for existing in ("/some/where", os.pathsep + "/some/where"):
            with self.subTest(existing=existing), patch.dict(os.environ, {NAME: existing}):
                data = self.claude()
                self.check(data)
                self.assertEqual(data["value"], str(self.homes) + os.pathsep + existing)

    def test_a_job_does_not_repeat_the_sessions_entry(self):
        existing = str(self.homes) + os.pathsep + "/some/where"
        data = self.job(**{NAME: existing})
        self.check(data)
        self.assertEqual(data["value"], existing)


if __name__ == "__main__":
    unittest.main()
