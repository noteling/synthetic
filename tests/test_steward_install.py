"""Offline release and installer. Never use the host's service manager."""
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless((ROOT / "scripts").is_dir(), "receiver fixture excludes build scripts")
class Distribution(unittest.TestCase):
    def setUp(self):
        from scripts import steward_release
        self.release = steward_release
        self.sources = {}
        for name in self.release.INVENTORY:
            path = ROOT / name
            self.assertFalse(path.is_symlink())
            self.sources[name] = path.read_bytes()

    def test_inventory_covers_engine(self):
        # Independent of both git and the allowlist: also runs in source archives.
        modules = sorted(p.relative_to(ROOT).as_posix()
                         for p in (ROOT / "synthetics").rglob("*.py") if p.is_file())
        self.assertListEqual(self.release.INVENTORY, modules)

    def test_reproducible_and_isolated(self):
        data = self.release.pack(self.sources)
        self.assertEqual(data, self.release.pack(dict(reversed(list(self.sources.items())))))
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(archive.namelist(), sorted(self.sources))
            for item in archive.infolist():
                self.assertEqual(item.external_attr >> 16, 0o100400)
                self.assertEqual(item.compress_type, zipfile.ZIP_STORED)
                self.assertEqual(item.date_time, (1980, 1, 1, 0, 0, 0))
                self.assertEqual(archive.read(item), self.sources[item.filename])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "release.zip"
            path.write_bytes(data)
            code = ("import sys; sys.path.insert(0, sys.argv[1]); "
                    "from synthetics import steward_service as svc; "
                    "from synthetics import cli, mcp, cli_parser, browser_tools, "
                    "browser_host, browser_driver; "
                    "print(svc.__file__)")
            result = subprocess.run([sys.executable, "-ISB", "-c", code, str(path)],
                                    cwd=tmp, capture_output=True, timeout=20, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(path) + "/synthetics/steward_service.py")

    def test_inventory_closed(self):
        for extra in ("synthetics/plugin.py", "../file", "synthetics/data.json"):
            with self.assertRaises(ValueError):
                self.release.pack({**self.sources, extra: b""})
        del self.sources["synthetics/__init__.py"]
        with self.assertRaises(ValueError):
            self.release.pack(self.sources)


class Bootstrap(unittest.TestCase):
    def test_install_paste_one_line(self):
        import hashlib
        policy = """{"note":"it's $HOME; $(echo unexpected)"}"""
        self.pins.update(policy=policy, config=hashlib.sha256(policy.encode()).hexdigest())
        paste = self.boot.paste(self.pins)
        self.assertEqual(paste.splitlines(), [paste])
        for shell in ("/bin/sh", "/bin/zsh"):
            if not Path(shell).is_file():
                continue
            result = subprocess.run([shell, "-fc", paste], env={}, cwd=self.directory,
                                    timeout=10, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "imported\ninstall " + policy + " [] [] /\n")

    def setUp(self):
        import hashlib
        from synthetics import steward_boot as boot

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.directory = root / ".synthetics-steward"
        self.directory.mkdir(mode=0o700)
        self.archive = self.directory / "release.zip"
        self.config = self.directory / "config.json"
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("synthetics/__init__.py", "print('imported')")
            z.writestr("synthetics/steward_install.py", """
import os, sys
def entry(mode, pins, data):
    print(mode, data.decode(), sys.argv[1:], sorted(os.environ.items()), os.getcwd())
""")
        self.config.write_bytes(b"policy")
        self.config.chmod(0o600)
        self.archive.chmod(0o400)
        self.boot = boot
        exe = Path(sys.executable).resolve()
        sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
        self.pins = dict(executable=str(exe), runtime=sha(exe), archive=str(self.archive),
                         release=sha(self.archive), config=sha(self.config))

    def invoke(self, mode="command", args=(), markers=None, refused=True):
        result = subprocess.run(self.boot.argv(mode, self.pins) + list(args),
                                env={"OTHER": "untrusted", **(markers or {})},
                                cwd=self.directory, timeout=10, capture_output=True, text=True)
        if refused:
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("imported", result.stdout)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_environment(self):
        markers = {"SYNTHETICS_SESSION_RUN": "run-test", "SYNTHETICS_HOME": "/home"}
        self.assertEqual(self.invoke(args=["show"], markers=markers, refused=False),
                         "imported\ncommand policy ['show'] " + repr(sorted(markers.items())) + " /\n")
        self.assertEqual(self.invoke("service", refused=False), "imported\nservice policy [] [] /\n")
        for mode in ("service", "install"):
            for run in ("", "run-test"):
                self.invoke(mode, markers={"SYNTHETICS_SESSION_RUN": run})
            self.invoke(mode, args=["--home", "/test"])
        for key in markers:
            self.invoke(markers={**markers, key: ""})
        self.invoke(markers={"SYNTHETICS_SESSION_RUN": ""})
        self.invoke(markers={"SYNTHETICS_SESSION_RUN": "run-test"})

    def test_drift_before_import(self):
        for key in ("runtime", "config", "release"):
            saved = self.pins[key]
            self.pins[key] = "0" * 64
            self.invoke()
            self.pins[key] = saved
        self.directory.chmod(0o755)
        self.invoke()
        self.directory.chmod(0o700)
        for path, mode in ((self.archive, 0o400), (self.config, 0o600)):
            path.chmod(0o644)
            self.invoke()
            path.chmod(mode)
            alias = path.with_suffix(".alias")
            import os
            os.link(path, alias)
            self.invoke()
            path.unlink()
            path.symlink_to(alias)
            self.invoke()
            path.unlink()
            alias.rename(path)
            path.rename(alias)
            os.mkfifo(path, mode)
            self.invoke()
            path.unlink()
            alias.rename(path)

    def test_install_stages_verified_copy_and_cleans_up(self):
        self.config.unlink()
        self.pins["policy"] = "policy"
        self.assertEqual(self.invoke("install", refused=False), "imported\ninstall policy [] [] /\n")
        self.assertEqual(list(self.directory.iterdir()), [self.archive])
        self.pins["policy"] = "changed"
        self.invoke("install")
        self.pins["policy"] = "policy"
        self.archive.chmod(0o600)
        self.archive.write_bytes(self.archive.read_bytes() + b"drift")
        self.archive.chmod(0o400)
        self.invoke("install")


class Policy(unittest.TestCase):
    def setUp(self):
        from synthetics import steward_install as install
        self.install = install
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.ids = ["employee-" + c * 32 for c in "abc"]
        self.homes = {i: str(self.root / i) for i in self.ids}
        for home in self.homes.values():
            Path(home).mkdir()
        self.pins = dict(runtime="d"*64, release="e"*64, executable="/python",
                         archive=str(self.root / ".synthetics-steward/release.zip"))
        self.config = dict(v=1, generation="f"*32, homes=self.homes, manager=self.ids[0],
                           scope=self.ids[1:], **self.pins)

    def load(self, **changes):
        import hashlib
        from synthetics.steward_review import _json
        data = _json(dict(self.config, **changes)).encode("ascii")
        pins = dict(self.pins, config=hashlib.sha256(data).hexdigest())
        return self.install.layout(self.root, pins, data)

    def test_strict(self):
        a, b, c = self.ids
        for change in (dict(v=True), dict(v=1.0), dict(extra=None), dict(manager="alias"),
                       dict(scope=[a]), dict(scope=[b,b]), dict(scope=[a,"employee-"+"0"*32]),
                       dict(scope={a:1,b:1}), dict(generation="g"*32), dict(runtime="0"*64),
                       dict(release="0"*64), dict(archive="/other"), dict(executable="/other"),
                       dict(homes={**self.homes, b:self.homes[c]}),
                       dict(homes={**self.homes, b:self.homes[b]+"/."}),
                       dict(homes={**self.homes, "alias":str(self.root)})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.load(**change)

    def test_reverify(self):
        from unittest.mock import patch
        layout = self.load()
        self.assertEqual(layout.manager, Path(self.homes[self.ids[0]]))
        self.assertEqual(layout.scope, self.ids[1:])
        with patch.object(self.install.boot, "installed", return_value=b"changed") as check:
            with self.assertRaises(ValueError):
                layout.verify_release()
            self.assertEqual(check.call_args.args[0]["config"], layout.config_digest)


from tests.test_steward_live import LiveFixture
from tests.test_steward_review import LISTED, CHECKED


class Commands(LiveFixture):
    consent = "--consent-to-automated-notices"

    def command(self, who, *args):
        import os
        from unittest.mock import patch
        from synthetics import authority, steward_install
        env = {} if who is None else {authority.SESSION_ENV: self.runs[who],
                                      authority.HOME_ENV: str(self.homes[who])}
        with patch.dict(os.environ, env):
            return steward_install.command(self.install, list(args))

    def test_surface(self):
        self.enable()
        for verb in ("install", "enable", "start", "handoff", "finish", "recover",
                     "notify", "pick", "retry", "service", "rotate", "preflight"):
            for tail in ([], ["key", "digest"]):
                self.assertEqual(self.command(None, verb, *tail)["error"], "usage")
        for args in ([], ["stop", "--home", "/"], ["status", "secret"],
                     ["submit", "bundle", self.digest, LISTED, "--consent"],
                     ["approve", "id", "digest", "--reviewed"],
                     ["reconcile", "id", "digest", CHECKED]):
            self.assertEqual(self.command(None, *args)["error"], "usage")
        for action in ("stop", "status"):
            self.assertEqual(self.command("author", action)["error"], "owner_required")
        self.assertEqual(self.command(None, "status")["status"], "enabled")

    def test_flow(self):
        self.enable()
        submit = ["submit", self.data["artifact"], self.digest, LISTED]
        self.assertIn("error", self.command("author", *submit))
        r = self.command("author", *submit, self.consent)
        q = [r["pins"]["id"], r["review_digest"]]
        self.assertEqual(self.command("one", "show", q[0])["review_digest"], q[1])
        self.assertIn("error", self.command("one", "approve", *q))
        self.assertIn("error", self.command(None, "approve", *q, CHECKED))
        self.assertEqual(self.command("one", "approve", *q, CHECKED)["status"], "awaiting_reviews")
        self.assertEqual(self.command("two", "approve", *q, CHECKED)["status"], "quorum")
        self.assertEqual(self.command("author", "queue", *q)["status"], "queued")
        self.assertEqual(self.command("one", "revoke", *q)["status"], "revoked")
        self.assertEqual(self.command(None, "stop")["status"], "stopped")
        self.assertEqual(self.command(None, "reconcile", *q, "--inspected-target-and-audit")["error"],
                         "not_uncertain")

    def test_entry_stop_and_config_drift(self):
        from contextlib import redirect_stdout
        import hashlib
        import json
        from unittest.mock import patch
        from synthetics import steward_install as module, steward_review
        pins = dict(runtime="d"*64, release=self.release, executable="/python",
                    archive=str(self.private / "release.zip"))
        data = steward_review._json(dict(v=1, generation=self.install.generation,
                                         homes={i:str(h) for i,h in self.install.homes.items()},
                                         manager=self.ids["other"], scope=self.scope, **pins)).encode()
        pins["config"] = hashlib.sha256(data).hexdigest()
        self.enable()
        with patch.object(sys, "argv", ["-c", "stop"]):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(module.entry("command", pins, data+b"sentinel"), 1)
            self.assertNotIn("sentinel", out.getvalue())
            self.assertEqual(self.command(None, "status")["status"], "enabled")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(module.entry("command", pins, data), 0)
            self.assertEqual(json.loads(out.getvalue())["status"], "stopped")
            self.assertEqual(self.command(None, "status")["status"], "stopped")


class Preparation(unittest.TestCase):
    setUp = Policy.setUp

    def prepare(self, **changes):
        import hashlib
        from synthetics.steward_review import _json
        policy = {k: self.config[k] for k in ("v", "manager", "homes", "scope")}
        policy.update(changes)
        data = _json(policy).encode("ascii")
        source = dict(self.pins, archive=str(self.root / "source.zip"),
                      policy=data.decode(), config=hashlib.sha256(data).hexdigest())
        return self.install.prepare(self.root, source, data)

    def test_fresh_config(self):
        pins, data, layout = self.prepare()
        self.assertEqual(pins["archive"], self.pins["archive"])
        self.assertEqual(set(pins), set(self.pins) | {"config"})
        self.assertEqual(layout.generation, self.install.layout(self.root, pins, data).generation)
        other, _, second = self.prepare()
        self.assertNotEqual(layout.generation, second.generation)
        self.assertNotEqual(pins["config"], other["config"])
        for change in (dict(generation="a"*32), dict(archive="/tmp"), dict(manager="invalid"),
                       dict(scope=[]), dict(executable="/python")):
            with self.assertRaises(ValueError):
                self.prepare(**change)
        self.assertFalse(Path(pins["archive"]).parent.exists())

    def test_publish_exclusive_or_pinned_rotation(self):
        pins, data, _ = self.prepare()
        path = Path(pins["archive"]).with_name("config.json")
        path.parent.mkdir(mode=0o700)
        publish = self.install.publish
        publish(path, data, 0o600)
        read = self.install.boot.read_pin
        self.assertEqual(read(path, pins["config"], 65536, 0o600), data)
        new, updated, _ = self.prepare()
        with self.assertRaises(FileExistsError):
            publish(path, updated, 0o600)
        with self.assertRaises(ValueError):
            publish(path, updated, 0o600, previous="0"*64)
        publish(path, updated, 0o600, previous=pins["config"])
        self.assertEqual(read(path, new["config"], 65536, 0o600), updated)
        self.assertEqual(list(path.parent.iterdir()), [path])
        alias = path.with_suffix(".alias")
        alias.symlink_to(path)
        with self.assertRaises(ValueError):
            publish(alias, data, 0o600, previous=new["config"])
        self.assertTrue(alias.is_symlink())


class Lifecycle(unittest.TestCase):
    setUp = Policy.setUp
    prepare = Preparation.prepare

    def test_lock_and_interrupted_publication(self):
        pins, _, _ = self.prepare()
        lock = self.install.lifecycle
        with lock(self.root) as journal:
            self.assertIsNone(journal.current)
            with self.assertRaises(BlockingIOError), lock(self.root):
                self.fail("second installer entered")
            journal.mark("publishing", pins)
        with lock(self.root) as journal:
            self.assertEqual(journal.current, dict(v=1, phase="publishing", pins=pins, previous=None))
            with self.assertRaises(ValueError):
                journal.mark("ready", pins)
            with self.assertRaises(ValueError):
                journal.mark("publishing", pins)
        path = Path(pins["archive"]).with_name("lifecycle.json")
        path.write_text("{}")
        with self.assertRaises(ValueError), lock(self.root):
            self.fail("corrupt journal")
        path.unlink()
        with self.assertRaises(ValueError), lock(self.root):
            self.fail("missing journal")

    def test_rotation_and_retirement(self):
        pins, _, _ = self.prepare()
        next_pins, _, _ = self.prepare()
        lock = self.install.lifecycle
        with lock(self.root) as journal:
            for phase in ("publishing", "disabled", "loading", "ready", "unloading", "retired"):
                with self.subTest(phase=phase):
                    journal.mark(phase, pins)
        with lock(self.root) as journal:
            self.assertEqual(journal.current["phase"], "retired")
            with self.assertRaises(ValueError):
                journal.mark("publishing", pins)
            journal.mark("publishing", next_pins)
            self.assertEqual(journal.current["previous"], pins)
            with self.assertRaises(ValueError):
                journal.mark("disabled", pins)

    def test_refuse_orphans_and_session(self):
        import os
        from unittest.mock import patch
        lock = self.install.lifecycle
        directory = Path(self.pins["archive"]).parent
        with patch.dict(os.environ, SYNTHETICS_SESSION_RUN=""):
            with self.assertRaises(ValueError), lock(self.root):
                self.fail("session")
        self.assertFalse(directory.exists())
        directory.mkdir(mode=0o700)
        for name in ("live.sqlite3", "config.json", "release.zip", "lifecycle.json", "steward-live"):
            path = directory / name
            path.symlink_to(directory / "absent")
            with self.assertRaises(ValueError), lock(self.root):
                self.fail(name)
            path.unlink()
            self.assertEqual(list(directory.iterdir()), [])


from tests.test_steward_review import Company


class Stage(Company):
    def setUp(self):
        super().setUp()
        import hashlib
        from unittest.mock import patch
        from synthetics import steward_install as si
        self.si = si
        data = si.review._json(dict(v=1, manager=self.ids["other"], scope=self.scope,
                                  homes={self.ids[k]: str(h) for k, h in self.homes.items()}))
        self.payload = b"release"
        self.source = dict(archive=str(self.root / "source.zip"), policy=data,
                           release=hashlib.sha256(self.payload).hexdigest(),
                           config=hashlib.sha256(data.encode()).hexdigest(),
                           executable="/python", runtime="c"*64)
        # Only bypass isolated interpreter/runtime checks, not installed file pins.
        p = patch.object(si.boot, "verify", side_effect=lambda pins, source=False:
                         si.boot.read_pin(pins["archive"], pins["release"], 16 << 20, 0o400))
        p.start()
        self.addCleanup(p.stop)

    def stage(self, j):
        return self.si.stage(j, self.si.prepare(self.root, self.source,
                                               self.source["policy"].encode()), self.payload)

    def test_disabled_then_rotate(self):
        with self.si.lifecycle(self.root) as j:
            first = self.stage(j)
            self.assertEqual(j.current["phase"], "disabled")
            self.assertEqual(self.si.live.status(first)["status"], "disabled")
            wrapper = self.private / "steward-live"
            original = wrapper.read_bytes()
            self.assertEqual(wrapper.stat().st_mode & 0o777, 0o500)
            with self.assertRaises(ValueError):
                self.stage(j)
            for phase in ("unloading", "retired"):
                j.mark(phase, j.current["pins"])
            with self.assertRaises(ValueError):
                self.stage(j)
            self.assertEqual(j.current["phase"], "retired")
            self.si.live.decide(first, "stop")
            second = self.stage(j)
            self.assertNotEqual(first.generation, second.generation)
            self.assertNotEqual(wrapper.read_bytes(), original)
            self.assertEqual(self.si.live.status(second)["status"], "disabled")
            self.assertEqual(self.si.live.status(first)["error"], "generation_changed")

    def test_refuse_drift_before_replacement(self):
        with self.si.lifecycle(self.root) as j:
            self.payload += b"!"
            with self.assertRaises(ValueError):
                self.stage(j)
            self.assertIsNone(j.current)
            self.payload = b"release"
            first = self.stage(j)
            self.si.live.decide(first, "stop")
            for phase in ("unloading", "retired"):
                j.mark(phase, j.current["pins"])
            wrapper = self.private / "steward-live"
            wrapper.chmod(0o700)
            wrapper.write_bytes(b"foreign")
            wrapper.chmod(0o500)
            with self.assertRaises(ValueError):
                self.stage(j)
            self.assertEqual(j.current["phase"], "retired")
            self.assertEqual(wrapper.read_bytes(), b"foreign")
            self.assertEqual(first.verify_release(), self.source["release"])

    def agent(self):
        import plistlib
        directory = self.root / "Library" / "LaunchAgents"
        directory.mkdir(parents=True, mode=0o755)
        self.calls = []
        self.loaded = None
        self.gui = True
        self.missing = 113
        self.delay = False

        def ctl(verb, target, *args):
            self.calls.append(verb)
            if verb == "print":
                if target == agent.domain:
                    return (0 if self.gui else 1, "")
                self.assertEqual(target, agent.target)
                if self.loaded is None:
                    return self.missing, ""
                return 0, self.loaded
            if verb == "bootstrap":
                self.assertEqual((target, args), (agent.domain, (str(agent.path),)))
                job = plistlib.loads(agent.path.read_bytes())
                self.assertEqual(job["Label"], "com.synthetics.steward.v1")
                self.assertEqual(job["StartInterval"], 30)
                self.assertIs(job["RunAtLoad"], True)
                self.assertNotIn("KeepAlive", job)
                argv = job["ProgramArguments"]
                self.assertIn(self.pin, argv[-1])
                self.assertNotIn("\n", argv[-1])
                self.loaded = (agent.target + " = {\n\tpath = " + str(agent.path)
                               + "\n\tprogram = " + argv[0] + "\n\targuments = {\n\t\t"
                               + "\n\t\t".join(argv) + "\n\t}\n}\n")
            else:
                self.assertEqual((verb, target), ("bootout", agent.target))
                if not self.delay:
                    self.loaded = None
            return 0, ""

        agent = self.si.Agent(self.root, ctl)
        return agent

    def test_agent_refuses_foreign_and_unknown(self):
        agent = self.agent()
        self.gui = False
        with self.assertRaises(ValueError):
            agent.absent()
        self.gui = True
        self.missing = 1
        with self.assertRaises(ValueError):
            agent.absent()
        self.loaded = "foreign"
        with self.assertRaises(ValueError):
            agent.absent()
        self.loaded = None
        self.missing = 113
        agent.absent()
        agent.path.symlink_to("missing")
        with self.assertRaises(ValueError):
            agent.absent()
        self.assertEqual(set(self.calls), {"print"})

    def test_agent_definition_and_removal(self):
        agent = self.agent()
        with self.si.lifecycle(self.root) as j:
            self.stage(j)
            pins = j.current["pins"]
            self.pin = pins["config"]
            agent.load(j)
            self.assertEqual(j.current["phase"], "loading")
            self.assertEqual(agent.path.stat().st_mode & 0o777, 0o600)
            original = self.loaded
            for part in (str(agent.path), "program = /python", self.pin, "-I"):
                self.loaded = original.replace(part, "wrong")
                with self.assertRaises(ValueError):
                    agent.remove(pins)
                self.assertNotIn("bootout", self.calls)
            self.loaded = original
            self.delay = True
            with self.assertRaises(ValueError):
                agent.remove(pins, wait=0)
            self.assertTrue(agent.path.exists())
            self.loaded = None
            raw = agent.path.read_bytes()
            agent.path.write_bytes(b"foreign")
            with self.assertRaises(ValueError):
                agent.remove(pins)
            self.assertEqual(agent.path.read_bytes(), b"foreign")
            agent.path.write_bytes(raw)
            agent.remove(pins)
            agent.absent()

    def automatic(self, limit=2):
        from synthetics import steward_service
        agent = self.agent()
        load = agent.load
        self.generations = []

        def bootstrap(journal):
            pins = journal.current["pins"]
            self.pin = pins["config"]
            load(journal)
            installed = self.si.layout(self.root, pins, self.si.boot.installed(pins))
            self.generations.append(installed)
            if len(self.generations) <= limit:
                self.assertEqual(steward_service.tick(installed)["status"], "canary")
        agent.load = bootstrap
        return agent

    def cycle(self, agent):
        return self.si.verify_cycle(agent, self.source, self.source["policy"].encode(),
                                    self.payload, wait=0)

    def test_cycle_then_uninstall(self):
        agent = self.automatic()
        pins, current = self.cycle(agent)
        self.assertEqual(len(self.generations), 2)
        self.assertEqual(self.calls.count("bootout"), 1)
        self.assertNotEqual(self.generations[0].generation, current.generation)
        state = self.si.live.status(current)
        self.assertEqual((state["status"], state["canary"]), ("disabled", current.generation))
        with self.si.lifecycle(self.root) as j:
            self.assertEqual(j.current["phase"], "ready")
        self.assertEqual(self.si.live.decide(current, "enable")["status"], "enabled")
        self.assertEqual(self.si.uninstall(agent, pins)["status"], "retired")
        agent.absent()
        self.assertEqual(self.si.live.status(current)["status"], "stopped")
        self.assertTrue((self.private / "steward-live").exists())

    def test_second_missing_canary_is_not_ready(self):
        agent = self.automatic(limit=1)
        with self.assertRaises(ValueError):
            self.cycle(agent)
        with self.si.lifecycle(self.root) as j:
            self.assertEqual(j.current["phase"], "loading")
            pins = j.current["pins"]
        new = self.generations[-1]
        self.assertEqual(self.si.live.status(new)["status"], "disabled")
        self.assertEqual(self.si.live.decide(new, "enable")["error"], "canary_required")
        self.si.uninstall(agent, pins)
        agent.absent()

    def test_retire_waits_for_service_and_warns(self):
        from contextlib import ExitStack
        from synthetics import steward_runner
        from unittest.mock import patch
        agent = self.automatic()
        pins, current = self.cycle(agent)
        with ExitStack() as stack:
            steward_runner._service(stack, self.root)
            with self.assertRaises(ValueError):
                self.si.uninstall(agent, pins, wait=0)
            self.assertEqual(self.si.live.status(current)["status"], "stopped")
            agent.verify(pins)
        state = self.si.live.status(current)
        with patch.object(self.si.live, "status", return_value=dict(state, in_flight=["unknown"])):
            with self.assertRaises(ValueError):
                self.si.uninstall(agent, pins, wait=0)
            agent.verify(pins)
        with patch.object(self.si.live, "status", return_value=dict(state, notices=[dict(delivery="pending")])):
            self.assertIn("warning", self.si.uninstall(agent, pins))
        agent.absent()

    def test_foreign_job_before_publication(self):
        agent = self.automatic()
        self.loaded = "other"
        with self.assertRaises(ValueError):
            self.cycle(agent)
        self.assertFalse((self.private / "lifecycle.lock").exists())

    def paste(self, agent, answers, tty=True):
        from contextlib import redirect_stdout
        from unittest.mock import patch
        path = Path(self.source["archive"])
        if not path.exists():
            path.write_bytes(self.payload)
            path.chmod(0o400)
        out = io.StringIO()
        with patch.object(self.si, "Agent", return_value=agent), redirect_stdout(out), \
                patch.object(sys.stdin, "isatty", return_value=tty), \
                patch.object(sys.stdout, "isatty", return_value=tty), \
                patch("builtins.input", side_effect=answers) as ask:
            rc = self.si.entry("install", self.source, self.source["policy"].encode())
        return rc, out.getvalue(), ask.call_count

    def test_terminal_and_preview(self):
        agent = self.automatic()
        self.assertEqual(self.paste(agent, ["INSTALL", "ENABLE"], False)[::2], (1, 0))
        rc, output, prompts = self.paste(agent, ["yes"])
        self.assertEqual((rc, prompts), (1, 1))
        for word in ("same-account", "Root via Board", "meetings.mkdir", agent.label,
                     "30", "submitter", "stop", "uninstall", self.source["release"], *self.scope):
            self.assertIn(word, output)
        self.assertFalse(self.calls)
        self.assertFalse((self.private / "lifecycle.lock").exists())

    def test_cancel_enable_then_uninstall_command(self):
        from contextlib import redirect_stdout
        from unittest.mock import patch
        agent = self.automatic()
        self.assertEqual(self.paste(agent, ["INSTALL", "enable"])[::2], (1, 2))
        current = self.generations[-1]
        self.assertEqual(self.si.live.status(current)["status"], "disabled")
        with self.si.lifecycle(self.root) as j:
            pins = j.current["pins"]
        data = self.si.boot.installed(pins)
        with patch.object(self.si, "Agent", return_value=agent), redirect_stdout(io.StringIO()):
            with patch.object(sys, "argv", ["-c", "uninstall", "--force"]):
                self.assertEqual(self.si.entry("command", pins, data), 1)
            agent.verify(pins)
            with patch.object(sys, "argv", ["-c", "uninstall"]):
                self.assertEqual(self.si.entry("command", pins, data), 0)
        agent.absent()

    def test_reverify_on_confirmation(self):
        agent = self.automatic()
        def change(prompt):
            if not self.generations:
                return "INSTALL"
            self.loaded = "other"
            return "ENABLE"
        self.assertEqual(self.paste(agent, change)[::2], (1, 2))
        self.assertEqual(self.si.live.status(self.generations[-1])["status"], "disabled")

    def test_lost_enable_ack(self):
        from unittest.mock import patch
        agent = self.automatic()
        decide = self.si.live.decide
        def lost(installed, action, **kwargs):
            result = decide(installed, action, **kwargs)
            if action == "enable":
                raise OSError("lost")
            return result
        with patch.object(self.si.live, "decide", side_effect=lost):
            rc, output, count = self.paste(agent, ["INSTALL", "ENABLE"])
        self.assertEqual((rc, count), (1, 2))
        self.assertIn("status", output)
        self.assertEqual(self.si.live.status(self.generations[-1])["status"], "enabled")

    @unittest.skipUnless((ROOT / "scripts").is_dir(), "needs release builder")
    def test_packaged_roundtrip(self):
        import hashlib
        import json
        import sqlite3
        from contextlib import closing
        from scripts import steward_release as release
        from synthetics import authority
        from tests.test_steward import ID

        # Test-only account and clock inside the isolated processes, including
        # the real child. No production override, host launchctl or real home.
        sources = {n: (ROOT / n).read_bytes() for n in release.INVENTORY}
        sources["synthetics/__init__.py"] += f"""
import pwd, types, datetime
pwd.getpwuid = lambda uid: types.SimpleNamespace(pw_dir={str(self.root)!r})
from . import steward_review
steward_review._now = lambda: datetime.datetime(2030,1,1,tzinfo=datetime.timezone.utc)
""".encode()
        self.payload = release.pack(sources)
        exe = Path(sys.executable).resolve()
        self.source.update(executable=str(exe), runtime=hashlib.sha256(exe.read_bytes()).hexdigest(),
                           release=hashlib.sha256(self.payload).hexdigest())
        pins, current = self.cycle(self.automatic())
        self.assertEqual(self.si.live.decide(current, "enable")["status"], "enabled")

        def invoke(actor, *args):
            env = {}
            argv = [str(self.private / "steward-live"), *args]
            if actor:
                env = {authority.SESSION_ENV: self.runs[actor],
                       authority.HOME_ENV: str(self.homes[actor])}
            if not args:
                argv = self.si.boot.argv("service", pins)
            p = subprocess.run(argv, cwd="/", env=env, capture_output=True, timeout=45, text=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            if args:
                return json.loads(p.stdout)

        r = invoke("author", "submit", ID, self.digest, LISTED, Commands.consent)
        q = [r["pins"]["id"], r["review_digest"]]
        for reviewer in ("one", "two"):
            invoke(reviewer, "approve", *q, CHECKED)
        invoke("author", "queue", *q)
        target = self.root / "Synthetics-meetings"
        self.assertFalse(target.exists())
        invoke(None)
        self.assertEqual(invoke(None, "show", q[0])["status"], "created")
        before = target.stat()
        self.assertEqual(before.st_mode & 0o7777, 0o700)
        invoke(None)
        self.assertEqual(before, target.stat())
        with closing(sqlite3.connect(self.private / "live.sqlite3")) as db:
            self.assertCountEqual(list(db.execute("SELECT * FROM receipts")),
                                  [(q[0], self.ids[k], 1) for k in ("author", "other")])
