"""No worker, keys, live agents directory or real executable."""
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

from synthetics import hire
from synthetics.store import Store
from tests.test_hire import HireCase


class Requests(HireCase):
    def setUp(self):
        super().setUp()
        self.grant()
        self.manager = self.homes["ada"]
        self.exe = self.root / "releases/r1/bin/codex"
        self.exe.parent.mkdir(parents=True)
        self.marker = self.root / "ran"
        self.exe.write_text("#!/bin/sh\ntouch " + str(self.marker))
        self.exe.chmod(0o700)
        self.profile = dict(release="r1", executable=str(self.exe), manager=self.ids["ada"],
                            sha256=hashlib.sha256(self.exe.read_bytes()).hexdigest(),
                            peers=[self.ids["ada"], self.ids["bob"]], expires="2099-01-01T00:00:00Z")
        self.file = self.root / "company/hire-profiles.json"
        self.save()
        self.target = self.root / "cleo"

    def save(self):
        raw = json.dumps({"chat": self.profile}).encode()
        self.file.write_bytes(raw)
        self.file.chmod(0o600)
        self.pin = hashlib.sha256(raw).hexdigest()

    def request(self):
        self.result = self.hire({"executor_profile": "chat"})
        self.employee = self.result["employee"]

    def check(self, session=None):
        from synthetics import hire_profiles
        with patch.dict(os.environ, self.env(session), clear=True):
            return hire_profiles.preflight(self.manager, self.employee, self.pin, agents=self.root / "agents")

    def test_only_id_and_no_command(self):
        with patch.object(hire, "inherited", side_effect=AssertionError):
            self.request()
        self.assertNotIn("owner_command", self.result)
        self.assertNotIn("command", hire.read_record(self.target))
        self.assertEqual(hire.pending(self.root), [])
        record = hire.read_record(self.target)
        record.update(command="touch " + str(self.marker), executable="/evil", peers=["alex"])
        hire._write_json(self.target / "hire.json", record)
        plan = self.check()
        self.assertEqual(plan["peers"], self.profile["peers"])
        self.assertEqual(plan["executable"], str(self.exe))
        self.assertNotIn("command", plan)
        self.assertFalse(self.marker.exists())
        self.assertEqual(hire.read_record(self.target), record)

    def test_refuse_before_creation(self):
        for value in ("missing", "../chat", {"command": "echo"}, None):
            with self.assertRaises(hire.HireError):
                self.hire({"executor_profile": value})
            self.assertFalse(self.target.exists())
        for key, value in [("manager", self.ids["bob"]), ("peers", ["alex", self.ids["ada"]]),
                           ("release", "r2"), ("command", "echo"), ("expires", "2000-01-01T00:00:00Z")]:
            with patch.dict(self.profile, {key: value}):
                self.save()
                with self.assertRaises(hire.HireError):
                    self.request()
                self.assertFalse(self.target.exists())

    def test_recheck(self):
        self.request()
        with self.assertRaisesRegex(hire.HireError, "session"):
            self.check("ada")
        saved = self.pin
        self.pin = "0" * 64
        with self.assertRaisesRegex(hire.HireError, "profile"):
            self.check()
        self.pin = saved
        self.profile["peers"].pop()
        self.save()
        with self.assertRaisesRegex(hire.HireError, "profile"):
            self.check()

    def test_executable_drift(self):
        self.request()
        self.exe.write_text("changed")
        with self.assertRaisesRegex(hire.HireError, "executor"):
            self.check()

    def test_home_and_revocation(self):
        self.request()
        path = self.target / "runtime.json"
        path.touch()
        with self.assertRaisesRegex(hire.HireError, "fresh"):
            self.check()
        path.unlink()
        self.ok("ada", "authority", "preset", "revoke")
        with self.assertRaisesRegex(hire.HireError, "grant"):
            self.check()

    def test_retirement(self):
        self.request()
        with Store(self.manager) as s:
            hire.retire(s, self.runs["ada"], dict(employee=self.employee, reason="test"),
                        agents=self.root / "agents")
        with self.assertRaisesRegex(hire.HireError, "roster"):
            self.check()

    def test_run_history(self):
        self.request()
        with Store(self.target) as s:
            s.run_begin()
        with self.assertRaisesRegex(hire.HireError, "fresh"):
            self.check()

    def test_request_substitution(self):
        self.request()
        record = hire.read_record(self.target)
        record.update(executor_profile="other")
        hire._write_json(self.target / "hire.json", record)
        with self.assertRaisesRegex(hire.HireError, "request"):
            self.check()
