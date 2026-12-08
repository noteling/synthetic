"""Distribution D2c-1 through `synthetics setup` (Codex rulings C8, B2, event-3f4b2803): --preset super asks the owner
yes/no with the plain warning (default no), registers the employee and the owner, writes the owner_setup root; a
rerun is a no-op; --revoke-preset is one command. Every run passes --no-start and private directories, so launchctl
and the real ~/Library are never touched."""
import json
import os
import subprocess
import sys
import unittest

from synthetics import authority, setup
from synthetics.store import SESSION_ENV
from tests.test_setup import REPO, SetupCase


class SetupPresetTests(SetupCase):
    def run_preset(self, *extra, answer=None, new=True, env=None):
        argv = [sys.executable, "-B", "-m", "synthetics", "--home", str(self.home), "setup", "--json",
                "--owner", "alex", "--executor", self.claude, "--postern-dir", str(self.postern),
                "--key-dir", str(self.keys), "--launch-agents-dir", str(self.agents), "--no-start"]
        if new:
            argv += ["--name", "Ada", "--role", "helper"]
        child = {k: v for k, v in os.environ.items() if k != SESSION_ENV}
        child["PYTHONPATH"] = str(REPO)
        child.update(env or {})
        done = subprocess.run(argv + list(extra), cwd=str(REPO), env=child, capture_output=True, text=True,
                              input=answer if answer is not None else "", timeout=300)
        try:
            result = json.loads(done.stdout)
        except ValueError:
            result = None
        return done, result

    def show(self):
        done = subprocess.run([sys.executable, "-B", "-m", "synthetics", "--home", str(self.home), "authority",
                               "show"], cwd=str(REPO), capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              env=dict({k: v for k, v in os.environ.items() if k != SESSION_ENV},
                                       PYTHONPATH=str(REPO)), timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_no_preset_flag_means_no_preset_step_and_no_delegation(self):
        done, result = self.run_preset()
        self.assertIsNotNone(result, done.stderr)
        self.assertNotIn("preset", self.states(result))
        self.assertEqual(self.show(), [])
        self.assertNotIn("Preset 'super'", done.stderr)

    def test_end_of_input_is_no(self):
        done, result = self.run_preset("--preset", "super")
        self.assertIsNotNone(result, done.stderr)
        self.assertEqual(self.states(result)["preset"], "declined")
        self.assertEqual(self.show(), [])
        for words in ("Preset 'super' gives Ada", "hire new employees", "read other employees' memory", "not sandboxed",
                      authority.PRESET_REVOKE, "Type yes to grant [no]"):
            self.assertIn(words, done.stderr)

    def test_any_answer_but_yes_is_no(self):
        done, result = self.run_preset("--preset", "super", answer="sure\n")
        self.assertEqual(self.states(result)["preset"], "declined")
        self.assertEqual(self.show(), [])

    def test_yes_grants_one_preset_and_a_rerun_is_a_no_op(self):
        done, result = self.run_preset("--preset", "super", answer="yes\n")
        self.assertIsNotNone(result, done.stderr)
        self.assertEqual(self.states(result)["preset"], "done", done.stderr)
        shown = self.show()
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0]["grantee"], self.identity()["id"])
        self.assertEqual(shown[0]["sources"][0]["kind"], "owner_setup")
        self.assertEqual(shown[0]["sources"][0]["owner"], "alex")
        people = {e["body"]["id"]: e["body"]["kind"] for e in map(json.loads, (self.tmp / "company" / "log.jsonl")
                                                                      .read_text().splitlines()) if e["kind"] == "person"}
        self.assertEqual(people, {self.identity()["id"]: "employee", "alex": "human"})
        done, again = self.run_preset("--preset", "super", answer="yes\n", new=False)
        self.assertEqual(self.states(again)["preset"], "already", done.stderr)
        self.assertEqual([d["id"] for d in self.show()], [shown[0]["id"]])

    def test_revoke_preset_is_one_command_and_says_what_it_retracted(self):
        self.run_preset("--preset", "super", answer="yes\n")
        pid = self.show()[0]["id"]
        argv = [sys.executable, "-B", "-m", "synthetics", "--home", str(self.home), "setup", "--revoke-preset"]
        env = dict({k: v for k, v in os.environ.items() if k != SESSION_ENV}, PYTHONPATH=str(REPO))
        done = subprocess.run(argv, cwd=str(REPO), env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("retracted: " + pid, done.stdout)
        self.assertIn(authority.PRESET_CONFIRM, done.stdout)
        self.assertEqual(self.show(), [])
        done = subprocess.run(argv, cwd=str(REPO), env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=120)
        self.assertIn("nothing (no preset)", done.stdout)

    def test_revoke_preset_is_refused_in_a_session(self):
        self.run_preset("--preset", "super", answer="yes\n")
        argv = [sys.executable, "-B", "-m", "synthetics", "--home", str(self.home), "setup", "--revoke-preset"]
        env = dict({k: v for k, v in os.environ.items() if k != SESSION_ENV}, PYTHONPATH=str(REPO))
        env[SESSION_ENV] = "run-x"
        done = subprocess.run(argv, cwd=str(REPO), env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=120)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(len(self.show()), 1)

    def test_owner_is_still_required_without_revoke(self):
        argv = [sys.executable, "-B", "-m", "synthetics", "--home", str(self.home), "setup", "--json"]
        env = dict({k: v for k, v in os.environ.items() if k != SESSION_ENV}, PYTHONPATH=str(REPO))
        done = subprocess.run(argv, cwd=str(REPO), env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=120)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--owner", done.stderr)
        self.assertFalse(self.home.exists())

    def test_a_second_human_in_the_company_fails_the_preset_step(self):
        self.run_preset()
        env = dict({k: v for k, v in os.environ.items() if k != SESSION_ENV}, PYTHONPATH=str(REPO))
        put = subprocess.run([sys.executable, "-B", "-m", "synthetics", "--home", str(self.home), "roster", "company",
                              "put", "sam", "--kind", "human", "--name", "Sam", "--by", "alex", "--source", "t"],
                             cwd=str(REPO), env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                             timeout=120)
        self.assertEqual(put.returncode, 0, put.stderr)
        done, result = self.run_preset("--preset", "super", answer="yes\n", new=False)
        self.assertEqual(result["failed"], "preset")
        self.assertIn("multi_owner", json.dumps(result["steps"]))
        self.assertEqual(self.show(), [])


class PresetStepUnitTests(unittest.TestCase):
    def test_preset_step_sits_after_routines_and_before_the_worker(self):
        self.assertEqual(setup.STEPS.index("preset"), setup.STEPS.index("routines") + 1)
        self.assertLess(setup.STEPS.index("preset"), setup.STEPS.index("worker"))


if __name__ == "__main__":
    unittest.main()
