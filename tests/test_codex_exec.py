"""Codex executor A2 (Codex rulings event-afaf7b0b + plan r0 GO event-bafa8f0d): an owner-set executor.sandbox in
brain-config, the requested model and token counts on the run record, usage split by executor, and launchctl's
empty answer read as unknown."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from synthetics import brainconfig, cli, doctor, lookout
from synthetics.brain import ClaudeBrain, executor_capabilities, run_tokens
from synthetics.brainconfig import BrainConfigError, load
from synthetics.codexbrain import CodexBrain
from synthetics.configuredbrain import ConfiguredBrain, capabilities
from synthetics.engine import Engine
from synthetics.store import Store


def write_config(path, adapter="codex-cli", sandbox=None, model=None):
    executor = dict(adapter=adapter, executable=sys.executable)
    if sandbox is not None:
        executor["sandbox"] = sandbox
    protocol = "chatgpt-login" if adapter == "codex-cli" else "claude-login"
    connection = dict(protocol=protocol)
    if model is not None:
        connection["model"] = model
    Path(path).write_text(json.dumps(dict(version=1, executor=executor, connection=connection)), encoding="utf-8")
    return Path(path)


def config_args(command):
    return {command[i + 1].split("=", 1)[0]: command[i + 1].split("=", 1)[1]
            for i, a in enumerate(command) if a == "-c"}


class Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)


class T1BrainConfigSandbox(Temp):
    def test_absent_key_means_workspace_write_and_keeps_the_old_fingerprint(self):
        config = load(write_config(self.dir / "a.json"))
        self.assertEqual(config.sandbox, "workspace-write")
        self.assertNotIn("sandbox", config.to_dict()["executor"])
        # an existing pinned codex config must not need a re-pin: same canonical form as before A2
        canonical = json.dumps(dict(version=1, executor=dict(adapter="codex-cli",
                                    executable=str(Path(sys.executable).resolve())),
                                    connection=dict(protocol="chatgpt-login", model="")),
                               ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
        import hashlib
        self.assertEqual(config.fingerprint, hashlib.sha256(canonical).hexdigest())

    def test_host_account_loads_and_changes_the_fingerprint(self):
        plain = load(write_config(self.dir / "a.json"))
        host = load(write_config(self.dir / "b.json", sandbox="host-account"))
        self.assertEqual(host.sandbox, "host-account")
        self.assertEqual(host.to_dict()["executor"]["sandbox"], "host-account")
        self.assertNotEqual(plain.fingerprint, host.fingerprint)
        explicit = load(write_config(self.dir / "c.json", sandbox="workspace-write"))
        self.assertEqual(explicit.sandbox, "workspace-write")

    def test_unknown_value_is_refused_naming_key_value_and_allowed_values(self):
        for bad in ("root", "danger-full-access", "", 1, "HOST-ACCOUNT"):
            with self.subTest(bad=bad):
                with self.assertRaises(BrainConfigError) as caught:
                    load(write_config(self.dir / "bad.json", sandbox=bad))
                text = str(caught.exception)
                self.assertIn("executor.sandbox", text)
                self.assertIn(json.dumps(bad), text)
                self.assertIn("workspace-write", text)
                self.assertIn("host-account", text)

    def test_json_null_is_refused(self):
        path = self.dir / "null.json"
        path.write_text(json.dumps(dict(version=1, executor=dict(adapter="codex-cli", executable=sys.executable,
                                                                 sandbox=None),
                                        connection=dict(protocol="chatgpt-login"))), encoding="utf-8")
        with self.assertRaisesRegex(BrainConfigError, "executor.sandbox"):
            load(path)

    def test_key_on_claude_cli_is_refused(self):
        for value in ("workspace-write", "host-account"):
            with self.subTest(value=value):
                with self.assertRaises(BrainConfigError) as caught:
                    load(write_config(self.dir / "claude.json", adapter="claude-cli", sandbox=value))
                self.assertIn("executor.sandbox", str(caught.exception))
                self.assertIn("codex-cli", str(caught.exception))
        self.assertIsNone(load(write_config(self.dir / "ok.json", adapter="claude-cli")).sandbox)


class T2CommandMapping(Temp):
    def command(self, **kw):
        write = self.dir / "write"
        write.mkdir(exist_ok=True)
        brain = CodexBrain(self.dir / "home", **kw)
        return brain.command(grants=[{"mode": "write", "path": str(write)}],
                             instructions_file="/private/instructions.md"), write

    def test_default_is_workspace_write_with_network_override(self):
        command, write = self.command()
        self.assertEqual(command[command.index("--sandbox") + 1], "workspace-write")
        self.assertEqual(config_args(command).get("sandbox_workspace_write.network_access"), "true")
        self.assertEqual(command[command.index("--add-dir") + 1], str(write.resolve()))

    def test_host_account_maps_to_danger_full_access_without_network_override(self):
        command, write = self.command(sandbox="host-account")
        self.assertEqual(command[command.index("--sandbox") + 1], "danger-full-access")
        self.assertEqual(command.count("--sandbox"), 1)
        self.assertNotIn("sandbox_workspace_write.network_access", config_args(command))
        self.assertEqual(command[command.index("--add-dir") + 1], str(write.resolve()))

    def test_unknown_value_is_refused_by_the_brain_too(self):
        with self.assertRaises(ValueError):
            CodexBrain(self.dir / "home", sandbox="root")

    def test_configured_brain_passes_the_file_value(self):
        brain = ConfiguredBrain(self.dir / "home", write_config(self.dir / "b.json", sandbox="host-account"))
        self.assertEqual(brain.delegate.sandbox, "host-account")
        plain = ConfiguredBrain(self.dir / "home2", write_config(self.dir / "a.json"))
        self.assertEqual(plain.delegate.sandbox, "workspace-write")


class T3Capabilities(Temp):
    def test_capabilities_show_the_value_in_effect(self):
        self.assertEqual(executor_capabilities("claude")["shell_sandbox"], "host-account")
        self.assertEqual(executor_capabilities("codex")["shell_sandbox"], "workspace-write")
        self.assertEqual(executor_capabilities("codex", sandbox="host-account")["shell_sandbox"], "host-account")
        with self.assertRaises(ValueError):
            executor_capabilities("codex", sandbox="root")
        host = load(write_config(self.dir / "b.json", sandbox="host-account"))
        self.assertEqual(capabilities(host)["shell_sandbox"], "host-account")
        plain = load(write_config(self.dir / "a.json"))
        self.assertEqual(capabilities(plain)["shell_sandbox"], "workspace-write")
        self.assertEqual(CodexBrain(self.dir / "h", sandbox="host-account").capabilities["shell_sandbox"],
                         "host-account")

    def _doctor(self, config):
        home = Path(tempfile.mkdtemp(dir=self.tmp.name)) / "employee"
        with Store(home) as store:
            store.initialize("Example", "developer")
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected process")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected process")):
            return doctor.diagnose(home, brain_config=str(config))

    def test_doctor_shows_the_configured_value(self):
        report = self._doctor(write_config(self.dir / "b.json", sandbox="host-account"))
        self.assertEqual(report["executor"]["shell_sandbox"], "host-account")
        self.assertEqual(report["access"]["mode"], "Full access")
        self.assertEqual(report["access"]["source"], "argument")
        report = self._doctor(write_config(self.dir / "a.json"))
        self.assertEqual(report["access"]["mode"], "Restricted shell only")
        self.assertEqual(report["executor"]["shell_sandbox"], "workspace-write")

    def test_doctor_shows_the_same_refusal_text(self):
        path = write_config(self.dir / "bad.json", sandbox="root")
        with self.assertRaises(BrainConfigError) as caught:
            load(path)
        report = self._doctor(path)
        found = [f for f in report["findings"] if f["code"] == "brain_config_invalid"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["detail"], str(caught.exception))


class T4RunRecord(Temp):
    def test_store_and_brain_token_names_agree(self):
        from synthetics.brain import TOKEN_NAMES
        from synthetics.store import RUN_TOKEN_NAMES
        self.assertEqual(TOKEN_NAMES, RUN_TOKEN_NAMES)

    def test_run_tokens_codex(self):
        raw = dict(provider="codex", usage=dict(input_tokens=120, cached_input_tokens=80, output_tokens=7,
                                                reasoning_output_tokens=3))
        self.assertEqual(run_tokens(raw), dict(input=120, cached_input=80, output=7, reasoning_output=3))

    def test_run_tokens_claude(self):
        raw = dict(type="result", usage=dict(input_tokens=5, cache_read_input_tokens=900,
                                             cache_creation_input_tokens=40, output_tokens=11))
        self.assertEqual(run_tokens(raw), dict(input=5, cached_input=900, cache_write=40, output=11))

    def test_run_tokens_drops_bools_negatives_floats_and_absent_fields(self):
        raw = dict(provider="codex", usage=dict(input_tokens=True, cached_input_tokens=-1, output_tokens=2.5,
                                                reasoning_output_tokens=4))
        self.assertEqual(run_tokens(raw), dict(reasoning_output=4))
        self.assertIsNone(run_tokens(dict(provider="codex", usage={})))
        self.assertIsNone(run_tokens(None))
        self.assertIsNone(run_tokens("not a dict"))
        self.assertIsNone(run_tokens(dict(provider="codex", usage="x")))

    def _home(self):
        home = self.dir / "home"
        with Store(home) as store:
            store.initialize("Morgan", "developer")
            store.feed("owner", "Investigate the assigned project.")
        return home

    def _engine_run(self, brain):
        home = self._home()
        Engine(home, brain).run()
        with Store(home) as store:
            return [r for r in store._all("runs") if r.get("summary") == "done"][0]

    def test_codex_run_record_gets_tokens_and_requested_model(self):
        class Fake:
            backend = "codex"
            model = "gpt-test"
            capabilities = executor_capabilities("codex")

            def run(self, context):
                return SimpleNamespace(summary="done", cost=None, raw=dict(
                    provider="codex", usage=dict(input_tokens=10, cached_input_tokens=4, output_tokens=2,
                                                 reasoning_output_tokens=1)))
        run = self._engine_run(Fake())
        self.assertIsNone(run["cost"])
        self.assertEqual(run["tokens"], dict(input=10, cached_input=4, output=2, reasoning_output=1))
        self.assertEqual(run["model"], dict(requested="gpt-test", source="runtime"))

    def test_codex_cli_default_model_is_recorded_as_such(self):
        class Fake:
            backend = "codex"
            model = ""
            capabilities = executor_capabilities("codex")

            def run(self, context):
                return SimpleNamespace(summary="done", cost=None, raw=dict(provider="codex", usage={}))
        run = self._engine_run(Fake())
        self.assertEqual(run["model"], dict(requested=None, source="cli-default"))
        self.assertNotIn("tokens", run)

    def test_configured_model_source_is_brain_config(self):
        class Fake:
            backend = "configured"
            model = "engineering-default"
            configuration = SimpleNamespace(metadata=lambda: dict(adapter="codex-cli", protocol="chatgpt-login",
                                                                  model="engineering-default",
                                                                  config_sha256="0" * 64))
            capabilities = executor_capabilities("codex")

            def run(self, context):
                return SimpleNamespace(summary="done", cost=None, raw=None)
        run = self._engine_run(Fake())
        self.assertEqual(run["model"], dict(requested="engineering-default", source="brain-config"))
        self.assertNotIn("tokens", run)

    def test_claude_run_keeps_cost_and_gets_tokens(self):
        class Fake:
            backend = "claude"
            model = "claude-opus-5-5"
            capabilities = executor_capabilities("claude")

            def run(self, context):
                return SimpleNamespace(summary="done", cost=1.25, raw=dict(
                    usage=dict(input_tokens=3, cache_read_input_tokens=50, output_tokens=9)))
        run = self._engine_run(Fake())
        self.assertEqual(run["cost"], 1.25)
        self.assertEqual(run["tokens"], dict(input=3, cached_input=50, output=9))
        self.assertEqual(run["model"], dict(requested="claude-opus-5-5", source="runtime"))

    def test_store_drops_invalid_tokens_and_model_without_failing_the_run(self):
        home = self._home()
        with Store(home) as store:
            run = store.run_begin()
            saved = store.run_finish(run["id"], "x", cost=None, tokens=dict(input=-1, output=True, bogus=3),
                                     model=dict(requested="m", source="guessed"))
            self.assertNotIn("tokens", saved)
            self.assertNotIn("model", saved)
            run = store.run_begin()
            saved = store.run_finish(run["id"], "y", cost=None, tokens=dict(input=4, output=1),
                                     model=dict(requested=None, source="cli-default"))
            self.assertEqual(saved["tokens"], dict(input=4, output=1))
            self.assertEqual(saved["model"], dict(requested=None, source="cli-default"))


class T5UsageByExecutor(Temp):
    def test_by_executor_split_and_totals_unchanged(self):
        home = self.dir / "home"
        with Store(home) as store:
            store.initialize("Morgan", "developer")
            run = store.run_begin(executor="claude")
            store.run_finish(run["id"], "c", cost=1.5, tokens=dict(input=10, output=2))
            run = store.run_begin(executor="codex")
            store.run_finish(run["id"], "x", cost=None, tokens=dict(input=100, cached_input=60, output=5,
                                                                    reasoning_output=1))
            run = store.run_begin(executor="configured", executor_config=dict(
                adapter="codex-cli", protocol="chatgpt-login", model="", config_sha256="0" * 64))
            store.run_finish(run["id"], "y", cost=None, tokens=dict(input=1))
            day = store.usage(by_executor=True)["today"]
        # existing fields: the initialize welcome run is not counted here (no run for it yet), so 3 runs
        self.assertEqual(day["runs"], 3)
        self.assertEqual(day["cost_usd"], 1.5)
        self.assertEqual(day["unknown_cost_runs"], 2)
        split = day["by_executor"]
        self.assertEqual(set(split), {"claude", "codex"})
        self.assertEqual(split["claude"]["runs"], 1)
        self.assertEqual(split["claude"]["cost_usd"], 1.5)
        self.assertEqual(split["claude"]["unknown_cost_runs"], 0)
        self.assertEqual(split["claude"]["tokens"], dict(input=10, output=2))
        self.assertEqual(split["codex"]["runs"], 2)
        self.assertEqual(split["codex"]["cost_usd"], 0.0)
        self.assertEqual(split["codex"]["unknown_cost_runs"], 2)
        self.assertEqual(split["codex"]["tokens"], dict(input=101, cached_input=60, output=5, reasoning_output=1))
        # h1: one set of field names for every executor
        self.assertEqual(set(split["claude"]), set(split["codex"]))

    def test_a_run_without_executor_counts_as_claude(self):
        home = self.dir / "home"
        with Store(home) as store:
            store.initialize("Morgan", "developer")
            run = store.run_begin()
            store.run_finish(run["id"], "old", cost=0.5)
            split = store.usage(by_executor=True)["today"]["by_executor"]
        self.assertEqual(set(split), {"claude"})
        self.assertEqual(split["claude"]["cost_usd"], 0.5)

    def test_the_session_snapshot_carries_no_split(self):
        # r3: by_executor is for `synthetics usage` only; every session snapshot pays for what it carries
        home = self.dir / "home"
        with Store(home) as store:
            store.initialize("Morgan", "developer")
            run = store.run_begin(executor="codex")
            store.run_finish(run["id"], "x", cost=None, tokens=dict(input=3))
            plain = store.usage()
            usage = store.context()["usage"]
        for entry in [plain["today"]] + plain["recent"] + [usage["today"]] + usage["recent"]:
            self.assertNotIn("by_executor", entry)
        self.assertEqual(usage["today"]["unknown_cost_runs"], 1)

    def test_the_usage_command_shows_the_split(self):
        home = self.dir / "home"
        with Store(home) as store:
            store.initialize("Morgan", "developer")
            run = store.run_begin(executor="codex")
            store.run_finish(run["id"], "x", cost=None, tokens=dict(input=3))
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out):
            rc = cli.main(["--home", str(home), "usage", "--days", "1"])
        self.assertIn(rc, (0, None))
        today = json.loads(out.getvalue())["today"]
        self.assertEqual(today["by_executor"]["codex"]["tokens"], dict(input=3))


class T6LaunchctlUnknown(unittest.TestCase):
    def run_with(self, stdout, rc=0):
        result = SimpleNamespace(stdout=stdout, returncode=rc)
        with mock.patch.object(lookout.subprocess, "run", return_value=result):
            return lookout.launchctl_list()

    def test_empty_output_is_unknown(self):
        agents = self.run_with("")
        self.assertTrue(lookout.agents_unknown(agents))
        self.assertEqual(dict(agents), {})

    def test_liveness_reads_unknown_as_unknown_not_unloaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "runtime.state.json").write_text(json.dumps(dict(label="com.synthetics.worker.x")))
            unknown = lookout.liveness(tmp, self.run_with(""))
            known = lookout.liveness(tmp, self.run_with("PID\tStatus\tLabel\n"))
        self.assertIsNone(unknown["service"]["loaded"])
        self.assertNotIn("mismatch", unknown["service"])
        self.assertIs(known["service"]["loaded"], False)

    def test_no_header_is_unknown(self):
        self.assertTrue(lookout.agents_unknown(self.run_with("123\t0\tcom.example.x\n")))

    def test_header_and_rows_is_known(self):
        agents = self.run_with("PID\tStatus\tLabel\n123\t0\tcom.example.x\n-\t0\tcom.example.y\n")
        self.assertFalse(lookout.agents_unknown(agents))
        self.assertEqual(dict(agents), {"com.example.x": 123, "com.example.y": None})

    def test_header_only_is_known_empty(self):
        self.assertFalse(lookout.agents_unknown(self.run_with("PID\tStatus\tLabel\n")))

    def test_launchctl_failure_is_unknown(self):
        with mock.patch.object(lookout.subprocess, "run", side_effect=OSError("no launchctl")):
            self.assertTrue(lookout.agents_unknown(lookout.launchctl_list()))

    def test_plain_dict_is_known(self):
        self.assertFalse(lookout.agents_unknown({}))

    def test_adapters_section_says_unknown_not_none_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            unknown = "\n".join(lookout._people_and_adapters(tmp, {}, set(), self.run_with(""), []))
            known = "\n".join(lookout._people_and_adapters(tmp, {}, set(), self.run_with("PID\tStatus\tLabel\n"), []))
        self.assertNotIn("none loaded", unknown)
        self.assertIn("unknown", unknown)
        self.assertIn("none loaded", known)
