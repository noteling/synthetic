"""Distribution D2b "bring your own" (reviews/distribution/P0-r1-addendum.md; Codex rulings event-3f4b2803, B1 =
doctor handshake on a scratch message, report only): `setup --adapter NAME --adapter-cmd /abs/bin [-- ARGS]`, a
non-claude `--model` through a brain-config file, `channel selftest`, the doctor adapter handshake and the stdlib-only
reference adapter. Every setup test passes --no-start and its own launch-agents and key directories, so launchctl and
the real ~/Library are never touched."""
import ast
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import capture, channeltest, doctor, install, setup
from synthetics.store import SESSION_ENV, Store
from tests.test_setup import REPO, SetupCase, sha

REFERENCE = REPO / "synthetics" / "reference_adapter.py"
KEY = "k" * 40


def cli_env(extra=None):
    env = {k: v for k, v in os.environ.items() if k != SESSION_ENV and not k.startswith("SYNTHETICS_SESSION")}
    env["PYTHONPATH"] = str(REPO)
    env.update(extra or {})
    return env


def write_key(path, text=KEY, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n")
    path.chmod(mode)
    return path


def run_cli(*argv, env=None, stdin=""):
    return subprocess.run([sys.executable, "-B", "-m", "synthetics"] + [str(a) for a in argv], cwd=str(REPO),
                          env=env or cli_env(), capture_output=True, text=True, input=stdin, timeout=300)


class ByoCase(SetupCase):
    def adapter_label(self, name="acme"):
        return install.ADAPTER_PREFIX + name + "-" + hashlib.sha256(self.identity()["id"].encode()).hexdigest()[:16]

    def byo(self, *extra, name="acme", cmd=None, args=("--inbox", "IN"), **kw):
        cmd = cmd if cmd is not None else sys.executable
        tail = ["--adapter", name, "--adapter-cmd", cmd] + list(extra)
        if args is not None:
            tail += ["--"] + list(args)
        return self.run_setup(*tail, **kw)


class AdapterSetupTests(ByoCase):
    def test_adapter_replaces_postern_channel_prefix_and_plist(self):
        done, result = self.byo()
        self.assertEqual(self.states(result)["adapter"], "done", result)
        humans = json.loads(capture.humans_path(self.home).read_text())
        self.assertEqual(humans["channel_prefixes"], ["acme:"])
        self.assertEqual(humans["default_human"], "alex")
        listed = json.loads(run_cli("--home", self.home, "channel", "list").stdout)
        self.assertEqual([(c["id"], c["source_prefixes"], c["routes"]) for c in listed], [("acme", ["acme:"], ["alex"])])
        key = self.keys / "acme.key"
        self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
        argv = self.plist(self.adapter_label())["ProgramArguments"]
        self.assertEqual(argv, [sys.executable, "--inbox", "IN", "--home", str(self.home), "--key-file", str(key)])
        self.assertFalse(self.postern.exists())  # no Postern config or inbox for a bring-your-own adapter
        self.assertEqual(result["adapter"], {"label": self.adapter_label(), "channel": "acme", "source_prefix": "acme:",
                                             "sender": "alex", "key_file": str(key)})
        self.assertNotIn("postern", result)
        self.assertNotIn(KEY, done.stdout)

    def test_rerun_is_a_no_op(self):
        self.byo()
        before = {p.name: sha(p) for p in self.agents.iterdir()}
        key_before = sha(self.keys / "acme.key")
        done, result = self.byo(new=False)
        states = self.states(result)
        for step in ("employee", "channel", "worker", "adapter"):
            self.assertEqual(states[step], "already", (step, result))
        self.assertEqual({p.name: sha(p) for p in self.agents.iterdir()}, before)
        self.assertEqual(sha(self.keys / "acme.key"), key_before)

    def test_only_the_leading_double_dash_is_stripped(self):
        self.byo(args=("--sep", "--", "x"))
        argv = self.plist(self.adapter_label())["ProgramArguments"]
        self.assertEqual(argv[:4], [sys.executable, "--sep", "--", "x"])

    def test_changed_adapter_args_need_reinstall(self):
        self.byo()
        done, result = self.byo(args=("--inbox", "OTHER"), new=False)
        self.assertEqual(result["failed"], "adapter")
        self.assertIn("--reinstall", result["steps"][-1]["detail"])
        done, result = self.byo("--reinstall", args=("--inbox", "OTHER"), new=False)
        self.assertEqual(self.states(result)["adapter"], "done")
        self.assertEqual(self.plist(self.adapter_label())["ProgramArguments"][1:3], ["--inbox", "OTHER"])

    def test_existing_postern_home_is_refused_and_humans_json_untouched(self):
        self.run_setup()
        before = sha(capture.humans_path(self.home))
        done, result = self.byo(new=False)
        self.assertEqual(result["failed"], "employee")
        self.assertIn("'acme:'", result["steps"][-1]["detail"])
        self.assertIn("never rewrites", result["steps"][-1]["detail"])
        self.assertEqual(sha(capture.humans_path(self.home)), before)

    def test_bad_adapter_inputs_fail_preflight_before_the_home_exists(self):
        script = self.tmp / "notexec"
        script.write_text("#!/bin/sh\n")
        script.chmod(0o600)
        cases = [
            (dict(cmd="python3"), "absolute"),
            (dict(cmd=str(script)), "not an executable"),
            (dict(cmd=str(self.tmp)), "not an executable"),
            (dict(name="postern"), "--adapter 'postern'"),
            (dict(name="selftest"), "--adapter 'selftest'"),
            (dict(name="Acme"), "--adapter 'Acme'"),
            (dict(name="a" * 33), "--adapter"),
            (dict(args=("--home", "/x")), "--home and --key-file"),
            (dict(args=("--key-file", "/x")), "--home and --key-file"),
        ]
        for kwargs, text in cases:
            with self.subTest(kwargs=kwargs):
                done, result = self.byo(**kwargs)
                self.assertEqual(result["failed"], "preflight", result)
                self.assertIn(text, result["steps"][-1]["detail"])
                self.assertFalse(self.home.exists())

    def test_adapter_and_cmd_go_together(self):
        for extra in (["--adapter", "acme"], ["--adapter-cmd", sys.executable]):
            with self.subTest(extra=extra):
                done, result = self.run_setup(*extra)
                self.assertEqual(result["failed"], "preflight")
                self.assertIn("go together", result["steps"][-1]["detail"])
                self.assertFalse(self.home.exists())

    def test_adapter_home_is_fully_known_to_satchel(self):
        from synthetics import satchel
        self.byo("--model", "eng-default", "--brain-config-dir", str(self.tmp / "brain"))
        satchel.inventory(self.home)  # raises on any unlisted home file
        self.assertEqual(sorted(p.name for p in self.home.glob("*brain*")), [])


class BrainConfigSetupTests(SetupCase):
    def brain(self):
        return self.tmp / "brain"

    def test_non_claude_model_writes_a_private_brain_config_and_pins_it_in_the_worker(self):
        done, result = self.run_setup("--model", "eng-default", "--brain-config-dir", str(self.brain()))
        self.assertEqual(self.states(result)["worker"], "done", result)
        path = self.brain() / "brain-config.json"
        self.assertEqual(json.loads(path.read_text()), {
            "version": 1, "executor": {"adapter": "claude-cli", "executable": self.claude},
            "connection": {"protocol": "claude-login", "model": "eng-default"}})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        argv = self.plist(install.worker_label(self.identity()))["ProgramArguments"]
        self.assertEqual(argv[argv.index("--brain-config") + 1], str(path))
        self.assertNotIn("--claude", argv)
        self.assertNotIn("--model", argv)
        self.assertEqual(result["brain_config"], str(path))
        self.assertIn("via brain-config", result["steps"][0]["detail"])
        from synthetics import brainconfig
        loaded = brainconfig.load(str(path))
        self.assertEqual(loaded.connection["model"], "eng-default")

    def test_brain_config_written_under_a_permissive_umask_is_still_private(self):
        old = os.umask(0o022)
        try:
            self.run_setup("--model", "eng-default", "--brain-config-dir", str(self.brain()))
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE((self.brain() / "brain-config.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.brain().stat().st_mode), 0o700)

    def test_rerun_keeps_the_brain_config_and_worker(self):
        self.run_setup("--model", "eng-default", "--brain-config-dir", str(self.brain()))
        before = sha(self.brain() / "brain-config.json")
        plist_before = {p.name: sha(p) for p in self.agents.iterdir()}
        done, result = self.run_setup("--model", "eng-default", "--brain-config-dir", str(self.brain()), new=False)
        self.assertEqual(self.states(result)["worker"], "already", result)
        self.assertEqual(sha(self.brain() / "brain-config.json"), before)
        self.assertEqual({p.name: sha(p) for p in self.agents.iterdir()}, plist_before)

    def test_a_different_existing_brain_config_is_never_replaced(self):
        self.brain().mkdir(mode=0o700)
        (self.brain() / "brain-config.json").write_text('{"version": 1}\n')
        before = sha(self.brain() / "brain-config.json")
        done, result = self.run_setup("--model", "eng-default", "--brain-config-dir", str(self.brain()))
        self.assertEqual(result["failed"], "worker")
        self.assertIn("--brain-config-dir", result["steps"][-1]["detail"])
        self.assertEqual(sha(self.brain() / "brain-config.json"), before)

    def test_configured_hire_refuses_protected_grant_before_channel(self):
        from synthetics.store import Store
        with Store(self.home) as store:
            store.initialize("New", "Helper", non_file_needs=[])
            (self.home / "humans.json").write_text(json.dumps({"default_human": "alex", "senders": ["alex"],
                                                               "channel_prefixes": ["postern:"]}))
            folder = self.tmp / "Library" / "private"
            folder.mkdir(parents=True)
            store.access_grant(folder, "read", "fixture", "alex")
        args = ("--configured-claude", "default", "--brain-config-dir", str(self.brain()))
        _, result = self.run_setup(*args, new=False, env={"HOME": str(self.tmp)})
        self.assertIn("~/Library", result["steps"][-1]["detail"])
        self.assertIn("full", result["steps"][-1]["detail"])
        self.assertFalse(self.keys.exists())
        _, result = self.run_setup(*args, "--configured-claude", "full", new=False, env={"HOME": str(self.tmp)})
        self.assertEqual(self.states(result)["worker"], "done", result)
        self.assertEqual(json.loads(Path(result["brain_config"]).read_text())["executor"]["sandbox"], "full")

    def test_claude_model_keeps_the_runtime_path_and_writes_no_brain_config(self):
        done, result = self.run_setup("--model", "claude-sonnet-9", "--brain-config-dir", str(self.brain()))
        argv = self.plist(install.worker_label(self.identity()))["ProgramArguments"]
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-9")
        self.assertIn("--claude", argv)
        self.assertNotIn("--brain-config", argv)
        self.assertFalse(self.brain().exists())
        self.assertNotIn("brain_config", result)

    def test_unusable_model_names_fail_preflight(self):
        for model in ("", "   ", "a\nb", "x" * 513):
            with self.subTest(model=model[:8]):
                done, result = self.run_setup("--model", model)
                self.assertEqual(result["failed"], "preflight")
                self.assertIn("--model must be", result["steps"][-1]["detail"])
                self.assertFalse(self.home.exists())

    def test_longest_model_name_is_accepted(self):
        done, result = self.run_setup("--model", "x" * 512, "--brain-config-dir", str(self.brain()))
        self.assertEqual(self.states(result)["preflight"], "ok", result)


class SelftestTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(os.path.realpath(self._tmp.name))
        self.addCleanup(self._tmp.cleanup)
        self.key = write_key(self.tmp / "k.key")
        self.scratch_parent = self.tmp / "scratch"
        self.scratch_parent.mkdir()

    def env(self):
        return cli_env({"TMPDIR": str(self.scratch_parent)})

    def test_selftest_round_trip_passes_and_leaves_nothing_behind(self):
        missing_home = self.tmp / "never"
        done = run_cli("--home", missing_home, "channel", "selftest", "--key-file", self.key, "--json", env=self.env())
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        result = json.loads(done.stdout)
        self.assertTrue(result["ok"])
        self.assertEqual([s["step"] for s in result["steps"]],
                         ["key_file", "version", "inbound", "pending", "claim", "ack", "recorded"])
        self.assertTrue(all(s["ok"] for s in result["steps"]))
        self.assertEqual(list(self.scratch_parent.iterdir()), [])  # the scratch home is removed
        self.assertFalse(missing_home.exists())  # --home is never opened
        self.assertNotIn(KEY, done.stdout)

    def test_text_output_and_exit_status(self):
        done = run_cli("channel", "selftest", "--key-file", self.key, env=self.env())
        self.assertEqual(done.returncode, 0)
        self.assertIn("SELFTEST OK", done.stdout)
        self.key.chmod(0o644)
        done = run_cli("channel", "selftest", "--key-file", self.key, env=self.env())
        self.assertEqual(done.returncode, 1)
        self.assertIn("SELFTEST FAILED at key_file", done.stdout)

    def test_group_readable_or_short_or_missing_key_fails_at_key_file(self):
        for name, mode, text in (("open.key", 0o640, KEY), ("short.key", 0o600, "short")):
            with self.subTest(name=name):
                result = channeltest.selftest(write_key(self.tmp / name, text, mode))
                self.assertFalse(result["ok"])
                self.assertEqual(result["failed"], "key_file")
        result = channeltest.selftest(self.tmp / "absent.key")
        self.assertEqual(result["failed"], "key_file")

    def test_refused_inside_a_session_and_without_a_key(self):
        done = run_cli("channel", "selftest", "--key-file", self.key, env=cli_env({SESSION_ENV: "run-x"}))
        self.assertEqual(done.returncode, 2)
        self.assertEqual(json.loads(done.stdout)["error"]["code"], "in_session")
        self.assertEqual(list(self.scratch_parent.iterdir()), [])
        done = run_cli("channel", "selftest", env=self.env())
        self.assertEqual(done.returncode, 2)
        self.assertEqual(json.loads(done.stdout)["error"]["code"], "auth_failed")

    def test_a_broken_cli_step_is_reported_with_its_name(self):
        real = subprocess.run

        def runner(argv, **kw):
            if "claim" in argv:
                return subprocess.CompletedProcess(argv, 2, '{"v": 1, "result": "rejected"}\n', "boom")
            return real(argv, **kw)

        result = channeltest.selftest(self.key, runner=runner)
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed"], "claim")
        self.assertEqual([s["step"] for s in result["steps"]][-1], "claim")

    def test_each_step_checks_its_own_answer(self):
        real = subprocess.run
        for step, fake in (("version", '{"v": 1, "supported": [2]}\n'),
                           ("inbound", '{"v": 1, "result": "rejected"}\n'),
                           ("pending", ""),
                           ("claim", '{"v": 1, "state": "pending"}\n'),
                           ("ack", '{"v": 1, "state": "failed"}\n')):
            with self.subTest(step=step):
                def runner(argv, step=step, fake=fake, **kw):
                    if argv[argv.index("channel") + 1] == step:
                        return subprocess.CompletedProcess(argv, 0, fake, "")
                    return real(argv, **kw)
                result = channeltest.selftest(self.key, runner=runner)
                self.assertEqual(result["failed"], step)

    def test_recorded_step_reads_the_scratch_store_not_the_cli_answer(self):
        real = subprocess.run

        def runner(argv, **kw):  # claims the inbound line was accepted but never feeds it
            if argv[argv.index("channel") + 1] == "inbound":
                return subprocess.CompletedProcess(argv, 0, '{"v": 1, "result": "accepted", "event_id": "x"}\n', "")
            return real(argv, **kw)

        result = channeltest.selftest(self.key, runner=runner)
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed"], "recorded")
        self.assertIn("0 inbound event", result["steps"][-1]["detail"])

    def test_children_run_without_session_environment(self):
        seen = []
        real = subprocess.run

        def runner(argv, **kw):
            seen.append(kw["env"])
            return real(argv, **kw)

        with mock.patch.dict(os.environ, {"SYNTHETICS_SESSION_X": "1", "SYNTHETICS_HOME": "/nope"}):
            channeltest.selftest(self.key, runner=runner)
        self.assertTrue(seen)
        for env in seen:
            self.assertFalse([k for k in env if k.startswith("SYNTHETICS_SESSION") or k == "SYNTHETICS_HOME"])

    def test_registered_check_needs_the_key_in_that_home(self):
        home = self.tmp / "home"
        with Store(home) as store:
            store.initialize("h", "tester")
            store.channel_register("acme", Store.credential_hash(KEY.encode()), ["acme:"], "test", routes=["alex"])
        result = channeltest.selftest(self.key, home=home)
        self.assertTrue(result["ok"], result)
        self.assertIn("channel acme", result["steps"][1]["detail"])
        other = write_key(self.tmp / "other.key", "o" * 40)
        result = channeltest.selftest(other, home=home)
        self.assertEqual(result["failed"], "registered")
        self.assertEqual(len(result["steps"]), 2)  # no round trip once the key is unknown here
        self.assertEqual(channeltest.selftest(self.key, home=self.tmp / "nohome")["failed"], "registered")


class DoctorHandshakeTests(ByoCase):
    def doctor(self):
        done = run_cli("--home", self.home, "doctor", "--ready", "--json", "--launch-agents-dir", self.agents)
        return json.loads(done.stdout)

    def test_handshake_passes_and_never_touches_a_real_message(self):
        self.byo()
        with Store(self.home) as store:
            sent = store.message_send("alex", "a real reply", key="real")
            channel_before = [c for c in store.channel_list() if c["id"] == "acme"][0]
        report = self.doctor()
        shakes = report["adapter_handshake"]
        self.assertEqual([h["label"] for h in shakes], [self.adapter_label()])
        self.assertTrue(shakes[0]["selftest"]["ok"], shakes)
        self.assertEqual(shakes[0]["selftest"]["steps"][1]["step"], "registered")
        checks = {c["check"]: c["ok"] for c in report["ready"]["checks"]}
        self.assertTrue(checks["adapter_handshake"])
        self.assertFalse(checks["adapter_loaded"])  # --no-start
        with Store(self.home) as store:
            message = [m for m in store.outbox_list() if m["id"] == sent["id"]][0]
            self.assertEqual(message["delivery"], "pending")
            self.assertEqual([c for c in store.channel_list() if c["id"] == "acme"][0], channel_before)
            self.assertFalse([e for e in store._all("events") if (e.get("source") or "").startswith("selftest:")])

    def test_wrong_key_in_the_plist_is_a_todo_naming_the_selftest_command(self):
        self.byo()
        write_key(self.keys / "acme.key", "w" * 40)  # the key no longer matches the registered hash
        report = self.doctor()
        self.assertFalse(report["ready"]["ready"])
        self.assertEqual(report["adapter_handshake"][0]["selftest"]["failed"], "registered")
        todo = " ".join(report["ready"]["todo"])
        self.assertIn("channel selftest --key-file %s" % (self.keys / "acme.key"), todo)

    def test_inside_a_session_the_handshake_is_skipped_and_the_key_never_read(self):
        # Codex L1 event-540f653d. The key is made unreadable: read, it would fail at key_file (shown first).
        self.byo()
        with Store(self.home) as store:
            session = {SESSION_ENV: store.run_begin()["id"], "SYNTHETICS_HOME": str(self.home)}
        (self.keys / "acme.key").chmod(0o000)
        try:
            outside = self.doctor()
            self.assertEqual(outside["adapter_handshake"][0]["selftest"]["failed"], "key_file")
            done = run_cli("--home", self.home, "doctor", "--ready", "--json", "--launch-agents-dir", self.agents,
                           env=cli_env(session))
            self.assertTrue(done.stdout, done.stderr)
            report = json.loads(done.stdout)
        finally:
            (self.keys / "acme.key").chmod(0o600)
        shakes = report["adapter_handshake"]
        self.assertEqual([h["label"] for h in shakes], [self.adapter_label()])
        self.assertNotIn("selftest", shakes[0])
        self.assertIn(SESSION_ENV, shakes[0]["skipped"])
        checks = {c["check"]: c for c in report["ready"]["checks"]}
        self.assertFalse(checks["adapter_handshake"]["ok"])
        self.assertIn("run doctor --ready as the owner", checks["adapter_handshake"]["detail"])
        self.assertIn("adapter_loaded", checks)
        self.assertFalse(report["ready"]["ready"])
        with mock.patch.dict(os.environ, session), \
                mock.patch.object(channeltest, "selftest", side_effect=AssertionError("selftest ran")), \
                mock.patch.object(channeltest, "read_credential_file", side_effect=AssertionError("key read")):
            inproc = doctor.diagnose(str(self.home), ready=True, launch_agents_dir=str(self.agents),
                                     launchd=lambda label: (False, None))
        self.assertIn("skipped", inproc["adapter_handshake"][0])

    def test_postern_and_other_homes_adapters_get_no_handshake(self):
        self.run_setup()
        other = self.tmp / "otherhome"
        install.write_adapter(other, install.ADAPTER_PREFIX + "other-x", [sys.executable, "--home", str(other),
                                                                         "--key-file", "/k"], True, self.agents)
        report = self.doctor()
        self.assertNotIn("adapter_handshake", report)
        self.assertNotIn("adapter_handshake", {c["check"] for c in report["ready"]["checks"]})

    def test_adapter_plists_reads_home_and_key_pairs_only(self):
        agents = self.tmp / "a2"
        agents.mkdir()
        home = self.tmp / "h"
        home.mkdir()
        for label, argv in (("one", ["/b", "--home", str(home), "--key-file", "/k1"]),
                            ("two", ["/b", "--key-file", "/k2"]),
                            ("three", ["/b", "--home", str(home)]),
                            ("four", ["/b", "--home", str(home / "x"), "--key-file", "/k4"])):
            install.write_adapter(home, install.ADAPTER_PREFIX + label, argv, True, agents)
        (agents / "com.synthetics.worker.z.plist").write_bytes((agents / (install.ADAPTER_PREFIX + "one.plist"))
                                                               .read_bytes())
        found = channeltest.adapter_plists(agents, home)
        self.assertEqual([(label, key) for label, _, key in found], [(install.ADAPTER_PREFIX + "one", "/k1")])
        self.assertEqual(channeltest.adapter_plists(self.tmp / "missing", home), [])


class ReferenceAdapterTests(unittest.TestCase):
    def test_imports_only_the_standard_library(self):
        tree = ast.parse(REFERENCE.read_text())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                names.add((node.module or "").split(".")[0])
        self.assertEqual(names, {"argparse", "json", "os", "subprocess", "sys", "time", "uuid"})

    def test_short_enough_to_read(self):
        self.assertLessEqual(len(REFERENCE.read_text().splitlines()), 80)

    def test_once_feeds_the_owner_and_delivers_a_reply(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(os.path.realpath(raw))
            home, key = tmp / "home", write_key(tmp / "acme.key")
            with Store(home) as store:
                store.initialize("h", "tester")
                store.channel_register("acme", Store.credential_hash(KEY.encode()), ["acme:"], "test", routes=["alex"])
                sent = store.message_send("alex", "reply to alex", key="r1")
                store.message_send("someone-else", "not routed", key="r2")
            inbox, outbox = tmp / "in", tmp / "out"
            inbox.mkdir()
            (inbox / "001.txt").write_text("hello from the owner\n")
            (inbox / "skip.json").write_text("{}")
            argv = [sys.executable, "-B", str(REFERENCE), "--inbox", inbox, "--outbox", outbox, "--owner", "alex",
                    "--source", "acme:file", "--home", home, "--key-file", key, "--once",
                    "--synthetics", "%s -B -m synthetics" % sys.executable]
            old_umask = os.umask(0o022)  # a permissive umask, so the 0600 below is the adapter's own doing
            try:
                done = subprocess.run([str(a) for a in argv], cwd=str(tmp), env=cli_env(), capture_output=True,
                                      text=True, timeout=300, stdin=subprocess.DEVNULL)
            finally:
                os.umask(old_umask)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(sorted(p.name for p in inbox.iterdir()), ["001.txt.done", "skip.json"])
            self.assertEqual(sorted(p.name for p in outbox.iterdir()), [sent["id"] + ".json"])
            self.assertEqual(stat.S_IMODE((outbox / (sent["id"] + ".json")).stat().st_mode), 0o600)
            self.assertEqual(json.loads((outbox / (sent["id"] + ".json")).read_text())["body"], "reply to alex")
            with Store(home) as store:
                events = [e for e in store._all("events") if (e.get("source") or "").startswith("acme:")]
                self.assertEqual([(e["sender"], e["source"], e["body"]) for e in events],
                                 [("alex", "acme:file", "hello from the owner")])
                delivery = {m["id"]: m["delivery"] for m in store.outbox_list()}
                self.assertEqual(delivery[sent["id"]], "delivered")
            # a second pass is a no-op: the file is done and the message delivered
            done = subprocess.run([str(a) for a in argv], cwd=str(tmp), env=cli_env(), capture_output=True,
                                  text=True, timeout=300, stdin=subprocess.DEVNULL)
            self.assertEqual(done.returncode, 0, done.stderr)
            with Store(home) as store:
                self.assertEqual(len([e for e in store._all("events")
                                      if (e.get("source") or "").startswith("acme:")]), 1)

    def test_a_symlinked_outbox_tmp_is_refused_and_its_target_untouched(self):
        # Codex L2 event-540f653d: people copy this adapter, so the .tmp is opened with O_NOFOLLOW.
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(os.path.realpath(raw))
            home, key = tmp / "home", write_key(tmp / "acme.key")
            with Store(home) as store:
                store.initialize("h", "tester")
                store.channel_register("acme", Store.credential_hash(KEY.encode()), ["acme:"], "test", routes=["alex"])
                sent = store.message_send("alex", "reply to alex", key="r1")
            inbox, outbox, target = tmp / "in", tmp / "out", tmp / "target.txt"
            inbox.mkdir()
            outbox.mkdir()
            target.write_text("untouched\n")
            os.symlink(str(target), str(outbox / (sent["id"] + ".json.tmp")))
            argv = [sys.executable, "-B", str(REFERENCE), "--inbox", inbox, "--outbox", outbox, "--owner", "alex",
                    "--source", "acme:file", "--home", home, "--key-file", key, "--once",
                    "--synthetics", "%s -B -m synthetics" % sys.executable]
            done = subprocess.run([str(a) for a in argv], cwd=str(tmp), env=cli_env(), capture_output=True,
                                  text=True, timeout=300, stdin=subprocess.DEVNULL)
            self.assertNotEqual(done.returncode, 0)
            self.assertEqual(target.read_text(), "untouched\n")
            self.assertFalse((outbox / (sent["id"] + ".json")).exists())
            with Store(home) as store:
                self.assertNotEqual({m["id"]: m["delivery"] for m in store.outbox_list()}[sent["id"]], "delivered")

    def test_refuses_to_start_without_contract_v1(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            fake = tmp / "fake"
            fake.write_text('#!/bin/sh\necho \'{"v": 2, "supported": [2]}\'\n')
            fake.chmod(0o700)
            done = subprocess.run([sys.executable, "-B", str(REFERENCE), "--inbox", str(tmp / "i"), "--outbox",
                                   str(tmp / "o"), "--owner", "a", "--source", "x:", "--home", str(tmp), "--key-file",
                                   "/k", "--once", "--synthetics", str(fake)], capture_output=True, text=True,
                                  timeout=60, stdin=subprocess.DEVNULL)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("contract v1", done.stderr)
            self.assertFalse((tmp / "i").exists())


if __name__ == "__main__":
    unittest.main()
