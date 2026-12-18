"""No worker, keys, live agents directory or real executable."""
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

from synthetics import hire
from synthetics.store import Store
from tests.test_hire import HireCase


class ProfileCase(HireCase):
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


class Requests(ProfileCase):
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

    def test_role_profile_bound_separately(self):
        self.employee = self.hire({"profile": "developer", "executor_profile": "chat"})["employee"]
        self.assertEqual(self.check()["employee"], self.employee)
        (self.target / "profile.json").write_text("{}")
        with self.assertRaisesRegex(hire.HireError, "fresh"):
            self.check()

    def test_no_published_request_after_interruption(self):
        from synthetics import authority
        with patch.object(authority, "recheck", wraps=authority.recheck) as recheck:
            def interrupt(db, warrant, **kw):
                if (self.target / "hire.json").exists():
                    raise RuntimeError("interrupted")
                return recheck._mock_wraps(db, warrant, **kw)
            recheck.side_effect = interrupt
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.request()
        self.employee = hire.read_record(self.target)["employee"]
        with self.assertRaisesRegex(hire.HireError, "request"):
            self.check()

    def test_installed_or_replaced(self):
        self.request()
        plist = hire.worker_plist(self.employee, self.root / "agents")
        plist.parent.mkdir()
        plist.touch()
        with self.assertRaisesRegex(hire.HireError, "fresh"):
            self.check()
        plist.unlink()
        humans = self.target / "humans.json"
        humans.unlink()
        humans.symlink_to(self.manager / "humans.json")
        with self.assertRaisesRegex(hire.HireError, "fresh"):
            self.check()

    def consume(self, start):
        from synthetics import hire_runner
        with patch.dict(os.environ, self.env(), clear=True):
            return hire_runner.consume(self.manager, self.ids["ada"], self.pin,
                                       agents=self.root / "agents", start=start)

    def test_warning(self):
        self.assertIn("fails if no owner profile is installed", hire.TOOLS[0]["description"])

    def test_unpublished(self):
        from synthetics import hire_profiles
        with patch.object(hire_profiles, "enqueue", side_effect=OSError):
            with self.assertRaises(OSError):
                self.request()
        self.assertEqual(self.consume(self.fail), [{"directory": "cleo", "state": "unpublished"}])

    def test_claim_reentrant(self):
        self.request()
        calls = []

        def start(plan, stage):
            stage("doctor")
            calls.append(plan["executable"])
            with self.assertRaisesRegex(hire.HireError, "busy"):
                self.consume(self.fail)
            return True

        self.assertEqual(self.consume(start)[0]["state"], "started")
        self.assertEqual(calls, [str(self.exe)])
        self.assertEqual(self.consume(self.fail), [])

    def test_crash(self):
        self.request()

        def die(plan, stage):
            stage("worker")
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.consume(die)
        self.assertEqual(self.consume(self.fail), [
            dict(employee=self.employee, state="uncertain", step="worker")])
        self.assertEqual(self.consume(self.fail)[0]["state"], "blocked")
        with Store(self.manager) as store:
            messages = [e for e in store.event_pending() if e["source"] == "hire-runner"]
            self.assertEqual(len(messages), 1)
            self.assertIn("uncertain", messages[0]["body"])

    def test_ack_stopped(self):
        from synthetics import hire_runner
        self.request()
        self.consume(lambda *_: False)
        with patch.dict(os.environ, self.env(), clear=True):
            with self.assertRaises(hire.HireError):
                hire_runner.reconcile(self.manager, self.ids["ada"], self.ids["bob"])
            self.assertEqual(self.consume(self.fail)[0]["state"], "blocked")
            hire_runner.reconcile(self.manager, self.ids["ada"], self.employee)
            with self.assertRaises(hire.HireError):
                hire_runner.reconcile(self.manager, self.ids["ada"], self.employee)
        self.assertEqual(self.consume(self.fail), [])

    def test_cleanup_uncertain(self):
        self.request()

        def failed(plan, stage):
            raise hire.HireError("hire_cleanup", "private")
        self.assertEqual(self.consume(failed)[0]["state"], "uncertain")

    def test_stop_and_report(self):
        self.request()

        def broken(plan, stage):
            stage("doctor")
            raise RuntimeError("private detail")

        self.assertEqual(self.consume(broken)[0]["state"], "stopped")
        self.assertEqual(self.consume(self.fail)[0]["state"], "blocked")
        with Store(self.manager) as s:
            messages = [e for e in s.event_pending() if e["source"] == "hire-runner"]
        self.assertEqual(len(messages), 1)
        self.assertIn("doctor", messages[0]["body"])
        self.assertNotIn("private detail", str(messages))

    def test_changed_before_claim(self):
        self.request()
        self.exe.write_text("changed")
        self.assertEqual(self.consume(self.fail)[0]["step"], "executor")
        self.assertEqual(self.consume(self.fail)[0]["state"], "blocked")

    def test_inherited_gui(self):
        from synthetics import hire_runner
        self.request()
        for name in ("SYNTHETICS_HOME", "SYNTHETICS_SESSION_RUN"):
            with patch.dict(os.environ, {name: ""}, clear=True), self.assertRaisesRegex(hire.HireError, "session"):
                hire_runner.consume(self.manager, self.ids["ada"], self.pin,
                                    agents=self.root / "agents", start=self.fail)
        self.assertEqual(self.consume(lambda *_: False)[0]["state"], "stopped")

    def test_only_report_retried(self):
        from synthetics import hire_runner
        self.request()
        record = hire_runner._record

        def crash(store, action, *args, **kwargs):
            if action == hire_runner.SENT:
                raise OSError
            record(store, action, *args, **kwargs)

        with patch.object(hire_runner, "_record", crash), self.assertRaises(OSError):
            self.consume(lambda *_: True)
        self.assertEqual(self.consume(self.fail)[0]["state"], "started")
        with Store(self.manager) as s:
            self.assertEqual(len([e for e in s.event_pending() if e["source"] == "hire-runner"]), 1)


class Provision(ProfileCase):

    def fixture(self, digest="a"*64):
        self.request()
        self.plan = self.check()
        self.routes = self.root / "routes.json"
        self.undo = self.root / "undo"
        edges = []
        for name, other in (("ada", "bob"), ("bob", "ada")):
            with Store(self.homes[name]) as s:
                s.channel_register("fieldpost", digest, ["fieldpost"], "alex", [other])
            edges.append(dict(sender_id=self.ids[name], sender_home=str(self.homes[name]),
                              recipient_id=self.ids[other], recipient_home=str(self.homes[other])))
        self.data = dict(routes=edges, aliases=dict(self.ids, elsewhere="other"),
                         credential_file=str(self.root / "key"))
        self.routes.write_text(json.dumps(self.data))
        self.before = self.routes.read_bytes()
        self.undo.mkdir()
        from synthetics import hire_setup
        self.setup = hire_setup

    def prepare(self):
        with patch.dict(os.environ, self.env(), clear=True):
            return self.setup.prepare(self.plan, self.manager, self.root / "agents",
                                      self.routes, self.root / "key", "a"*64, self.undo)

    def test_setup(self):
        self.fixture()
        humans = (self.target / "humans.json").read_bytes()
        pending = self.prepare()
        self.assertEqual(self.before, self.routes.read_bytes())
        from synthetics import runtime
        config = json.loads((self.target / runtime.CONFIG_FILE).read_bytes())
        self.assertEqual(config["limit_notify"], self.ids["ada"])
        self.assertEqual(config["daily_limit"], 0)
        self.assertEqual(json.loads(Path(config["brain_config"]).read_bytes())["executor"]["executable"],
                         str(self.exe))
        with Store(self.target) as s:
            self.assertEqual(s.channel_list()[0]["routes"], sorted([*self.ids, *self.ids.values()]))
        with patch.dict(os.environ, self.env(), clear=True):
            pending.publish()
            pending.verify()
        data = json.loads(self.routes.read_bytes())
        self.assertEqual(len(data["routes"]), 6)
        self.assertEqual(data["aliases"]["cleo"], self.employee)
        self.assertEqual((self.target / "humans.json").read_bytes(), humans)
        self.assertFalse(self.marker.exists())
        with Store(self.manager) as s:
            self.assertEqual(s.routed_by(self.employee), ["fieldpost"])

    def test_route_conflicts(self):
        self.fixture()
        for key, value in [("aliases", dict(self.ids, cleo="other")),
                           ("credential_file", "/other")]:
            self.routes.write_text(json.dumps(dict(self.data, **{key: value})))
            with self.assertRaisesRegex(hire.HireError, "routes"):
                self.prepare()
            self.check()

    def test_peer_cas(self):
        self.fixture()
        pending = self.prepare()
        with Store(self.manager) as s:
            s.channel_register("fieldpost", "b"*64, ["fieldpost"], "alex", ["bob"])
        with patch.dict(os.environ, self.env(), clear=True), self.assertRaisesRegex(ValueError, "changed"):
            pending.publish()
        self.assertEqual(self.routes.read_bytes(), self.before)

    def test_recheck_before_publish(self):
        self.fixture()
        pending = self.prepare()
        self.ok("ada", "authority", "preset", "revoke")
        with patch.dict(os.environ, self.env(), clear=True), self.assertRaisesRegex(hire.HireError, "grant"):
            pending.publish()
        self.assertEqual(self.routes.read_bytes(), self.before)

    def test_human_alias_not_copied(self):
        self.fixture()
        self.data["aliases"]["alex"] = self.ids["bob"]
        self.routes.write_text(json.dumps(self.data))
        with self.assertRaisesRegex(hire.HireError, "routes"):
            self.prepare()
        self.check()

    def test_stage_drift(self):
        self.fixture()
        pending = self.prepare()
        cfg = Path(pending.expected["brain_config"])
        cfg.write_text("{}")
        with patch.dict(os.environ, self.env(), clear=True), self.assertRaisesRegex(hire.HireError, "fresh"):
            pending.publish()
        self.assertEqual(self.routes.read_bytes(), self.before)

    def test_concurrent_route_edit(self):
        self.fixture()
        pending = self.prepare()
        self.routes.write_bytes(self.before + b" ")
        with patch.dict(os.environ, self.env(), clear=True), self.assertRaisesRegex(hire.HireError, "routes"):
            pending.publish()
        self.assertEqual(self.routes.read_bytes(), self.before + b" ")
        with Store(self.manager) as s:
            self.assertEqual(s.routed_by(self.employee), [])

    def launch(self, fault=""):
        import plistlib
        from unittest.mock import Mock
        self.fixture()
        p = self.prepare()
        p.agents.mkdir()
        self.plist = hire.worker_plist(self.employee, p.agents)
        ctl = self.ctl = Mock()
        ctl.job.return_value = ("absent", None)

        def bootstrap(path):
            self.assertEqual(path, self.plist)
            args = plistlib.loads(path.read_bytes())["ProgramArguments"]
            self.assertEqual(args[args.index("--brain-config")+1], p.expected["brain_config"])
            self.assertIn("--runtime-config", args)
            ctl.job.return_value = ("running", 321)
            ctl.pid.return_value = 321
            if fault == "foreign":
                path.unlink()
                path.write_bytes(b"replacement")
            if fault == "other":
                ctl.pid.return_value = 123

        ctl.bootstrap.side_effect = bootstrap
        ctl.bootout.side_effect = lambda label: setattr(ctl.job, "return_value", ("absent", None))
        state = dict(pid=321, label=self.plist.stem, source="file", policy=dict(allowed_claude=[]),
                     problems=[], probation=None, effective=p.expected if fault != "runtime" else {})
        digest = p.expected["brain_config_sha256"]
        report = dict(active_runtime=dict(brain_config_sha256=digest),
                      executor=dict(config_sha256=digest, adapter="codex-cli", protocol="chatgpt-login",
                                    shell_sandbox="host-account"),
                      findings=[] if fault != "doctor" else [dict(level="warning", code="route_missing")])
        with patch.dict(os.environ, self.env(), clear=True), patch("synthetics.runtime.read_state", return_value=state):
            p.publish()
            if fault == "collision":
                self.plist.write_bytes(b"other")
            from synthetics import hire_worker
            with patch.object(hire_worker, "_report", return_value=report):
                return hire_worker.launch(p, ctl, lambda: None, lambda step: None)

    def test_launch(self):
        self.assertTrue(self.launch())
        self.assertTrue(self.plist.exists())
        self.ctl.bootout.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_bad_runtime(self):
        with self.assertRaises(hire.HireError):
            self.launch("runtime")
        self.assertFalse(self.plist.exists())
        self.ctl.bootout.assert_called_once()

    def test_final_doctor(self):
        with self.assertRaises(hire.HireError):
            self.launch("doctor")
        self.assertFalse(self.plist.exists())
        self.ctl.bootout.assert_called_once()

    def test_worker_replaced(self):
        with self.assertRaisesRegex(hire.HireError, "cleanup"):
            self.launch("foreign")
        self.assertEqual(self.plist.read_bytes(), b"replacement")
        self.ctl.bootout.assert_not_called()

    def test_job_path_changed(self):
        with self.assertRaises(hire.HireError):
            self.launch("other")
        self.assertTrue(self.plist.exists())
        self.ctl.bootout.assert_not_called()

    def test_worker_collision(self):
        with self.assertRaises(hire.HireError):
            self.launch("collision")
        self.assertEqual(self.plist.read_bytes(), b"other")
        self.ctl.bootstrap.assert_not_called()

    def test_candidate_doctor(self):
        from synthetics import hire_worker
        self.fixture()
        p = self.prepare()
        with patch.dict(os.environ, dict(self.env(), HOME=str(self.root)), clear=True):
            hire_worker.doctor(p, candidate=True)
            p.publish()
        self.assertFalse(self.marker.exists())

    def test_two_hires_real_doctor(self):
        from contextlib import ExitStack
        import plistlib
        from unittest.mock import Mock
        from synthetics import engine, hire_control, hire_runner, runtime
        secret = b"offline fixture key"
        digest = Store.credential_hash(secret)
        self.fixture(digest)
        second = self.hire(dict(name="Dora", executor_profile="chat"))["employee"]
        agents = self.root / "agents"
        agents.mkdir()
        key = self.root / "key"
        key.write_bytes(secret)
        key.chmod(0o600)
        relay = agents / "relay.plist"
        cmd = ["python", "-u", "-m", "fieldpost", "relay", "--config", str(self.routes)]
        relay.write_bytes(plistlib.dumps(dict(Label="relay", ProgramArguments=cmd)))
        pin = hashlib.sha256(relay.read_bytes()).hexdigest()
        args = ["poll", str(self.manager), self.ids["ada"], self.pin, str(agents),
                str(self.routes), str(key), digest, str(relay), pin, str(self.undo)]
        ctl = Mock()
        pids = {"relay": 42}
        ctl.pid.side_effect = lambda path: pids[path.stem]
        ctl.job.side_effect = lambda label: ("running", pids[label]) if label in pids else ("absent", None)
        ctl.restart.side_effect = lambda label: pids.update({label: pids[label]+1})

        def bootstrap(path):
            argv = plistlib.loads(path.read_bytes())["ProgramArguments"]
            cfg = argv[argv.index("--brain-config")+1]
            home = Path(cfg).parent
            stack.enter_context(engine.WorkerLock(home))
            effective = json.loads((home / runtime.CONFIG_FILE).read_text())
            del effective["version"]
            pids[path.stem] = os.getpid()
            policy = dict(allowed_claude=[], allowed_config=dict(path=cfg, sha256=effective["brain_config_sha256"]))
            state = dict(pid=os.getpid(), label=path.stem, source="file", policy=policy,
                         problems=[], probation=None, effective=effective)
            (home / runtime.STATE_FILE).write_text(json.dumps(state))

        ctl.bootstrap.side_effect = bootstrap
        with ExitStack() as stack, patch.dict(os.environ, dict(self.env(), HOME=str(self.root)), clear=True), \
                patch.object(hire_control, "Control", return_value=ctl), patch.object(hire_control.time, "sleep"):
            self.assertEqual(hire_runner.main(args), 0)
            self.assertEqual(hire_runner.main(args), 0)
        self.assertEqual(ctl.bootstrap.call_count, 2)
        self.assertEqual(pids["relay"], 44)
        self.assertEqual(len(json.loads(self.routes.read_bytes())["routes"]), 10)
        for uid, name in [(self.employee, "cleo"), (second, "dora")]:
            self.assertTrue((self.undo / uid / "routes.before").exists())
            with Store(self.root / name) as s:
                self.assertEqual(s.channel_list()[0]["routes"], sorted([*self.ids, *self.ids.values()]))
        self.assertFalse(self.marker.exists())

    def relay(self, fault=""):
        import plistlib
        from unittest.mock import Mock
        from synthetics import hire_control as control
        secret = b"offline fixture key"
        digest = Store.credential_hash(secret)
        self.fixture(digest)
        agents = self.root / "agents"
        agents.mkdir()
        key = self.root / "key"
        key.write_bytes(secret)
        key.chmod(0o600)
        path = agents / "relay.plist"
        args = ["python", "-u", "-m", "fieldpost", "relay", "--config", str(self.routes)]
        path.write_bytes(plistlib.dumps(dict(Label="relay", ProgramArguments=args)))
        pin = hashlib.sha256(path.read_bytes()).hexdigest()
        ctl = self.ctl = Mock()
        ctl.pid.return_value = 42

        def restart(label):
            self.assertEqual(label, "relay")
            self.assertNotEqual(self.routes.read_bytes(), self.before)
            if fault != "stuck":
                ctl.pid.return_value = 43

        ctl.restart.side_effect = restart
        if fault == "key":
            key.write_bytes(secret + b"!")
        if fault == "plist":
            pin = "0"*64
        self.steps = []
        with patch.dict(os.environ, dict(self.env(), HOME=str(self.root)), clear=True), \
                patch.object(control.time, "sleep"), patch.object(control.hire_worker, "launch") as launch:
            launch.side_effect = lambda p, c, verify, stage: verify() is None
            return control.start(self.plan, self.steps.append, self.manager, agents, self.routes,
                                 key, digest, path, pin, self.undo, ctl)

    def test_restart(self):
        self.assertTrue(self.relay())
        self.ctl.restart.assert_called_once()
        self.assertEqual(self.steps, ["relay", "config", "doctor", "routes", "relay"])

    def test_wrong_key(self):
        with self.assertRaises(hire.HireError):
            self.relay("key")
        self.assertEqual(self.before, self.routes.read_bytes())
        self.ctl.restart.assert_not_called()

    def test_wrong_plist(self):
        with self.assertRaises(hire.HireError):
            self.relay("plist")
        self.ctl.restart.assert_not_called()

    def test_stuck(self):
        with self.assertRaises(hire.HireError):
            self.relay("stuck")
        self.ctl.restart.assert_called_once()

    def test_loaded_path(self):
        from synthetics import hire_control as control
        ctl = control.Control()
        path = self.root / "worker.plist"
        with patch.object(ctl, "_call") as run:
            run.return_value = "\tpath = %s\n\tstate = waiting\n" % path
            self.assertIsNone(ctl.pid(path))
            with self.assertRaises(hire.HireError):
                ctl.pid(self.root / "other.plist")
            run.return_value += "\tpid = 42\n"
            with self.assertRaises(hire.HireError):
                ctl.pid(path)
            run.return_value = run.return_value.replace("waiting", "running")
            self.assertEqual(ctl.pid(path), 42)
            run.return_value += "\tpath = /other\n"
            with self.assertRaises(hire.HireError):
                ctl.pid(path)


class OwnerCommand(ProfileCase):
    def test_bound(self):
        from synthetics import hire_runner, hire_control
        self.request()
        root = self.root
        args = ["poll", str(self.manager), self.ids["ada"], self.pin, str(root/"agents"),
                str(root/"routes"), str(root/"key"), "1"*64, str(root/"relay"), "2"*64, str(root)]
        with patch.dict(os.environ, self.env(), clear=True), patch.object(hire_control, "start") as start:
            start.return_value = False
            with patch("builtins.print") as output:
                self.assertEqual(hire_runner.main(args), 1)
                self.assertIn("stopped", output.call_args.args[0])
                self.assertEqual(hire_runner.main(args), 1)
                self.assertEqual(hire_runner.main(["reconcile", *args[1:3], self.employee]), 0)
                self.assertEqual(hire_runner.main(args), 0)
            start.assert_called_once()
            self.assertEqual(start.call_args.args[2:-1], (self.manager, root/"agents", root/"routes",
                             root/"key", "1"*64, root/"relay", "2"*64, root))
