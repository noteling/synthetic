"""The owner's `worker restart` also restarts the employee's own Postern, so an update reaches it."""
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from synthetics import desk_fix, install, service
from synthetics.store import Store


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "ada"
        self.agents = self.root / "agents"
        with Store(self.home) as store:
            store.initialize("Ada", "Research", "test")
        self.patch(service, "_agents_directory", lambda value: Path(value or self.agents))

    def patch(self, *args, **kwargs):
        mock = patch.object(*args, **kwargs)
        mock.start()
        self.addCleanup(mock.stop)

    def config(self, name, *homes):
        for part in ("inbox", "outbox"):
            (self.root / name / part).mkdir(parents=True, mode=0o700)
        path = self.root / name / "postern.json"
        path.write_text(json.dumps(dict(v=1, key_file="k", homes=[str(h) for h in homes], inbox="inbox",
                                        outbox="outbox")))
        return path

    def postern(self, label, *homes):
        return install.write_adapter(self.home, label, [
            sys.executable, "-m", "synthetics", "postern", "run", "--config", str(self.config(label, *homes))])

    def worker(self, command="restart"):
        return install.handle(SimpleNamespace(command="worker", worker_command=command, label=None,
                                              launch_agents_dir=None, never_loaded=False), self.home)


class Restart(Base):
    LABEL = "com.synthetics.adapter.postern-a"

    def setUp(self):
        super().setUp()
        self.pids = {}  # label: its process, None: not loaded
        self.calls = []
        self.stuck = self.refuse = False
        self.patch(service, "_launchctl", lambda args: self.calls.append(args[-1].rsplit("/", 1)[-1]))
        self.patch(service, "request_restart", self.request)
        self.patch(desk_fix, "_adapter_job",
                   lambda label, asked=None: ("running", self.pids[label]) if self.pids[label] else ("stopped", None))
        self.patch(desk_fix, "STEADY", 0.1)
        self.patch(install, "CONNECTION_WAIT", 0.8, create=True)
        self.postern(self.LABEL, self.home)
        self.pids[self.LABEL] = 100

    def request(self, label, wait_seconds=10.0):
        self.calls.append(label)
        if self.refuse:
            raise RuntimeError("launchctl kickstart -k exited 1")
        if not self.stuck:
            self.pids[label] += 1

    def adapters(self):
        return [label for label in self.calls if label.startswith(install.ADAPTER_PREFIX)]

    def test_restarts_the_worker_and_then_its_connection(self):
        result = self.worker()
        self.assertEqual(self.calls, [result["label"], self.LABEL])
        self.assertTrue(result["restart_requested"])
        self.assertEqual(result["connections"], [{"label": self.LABEL, "restarted": True}])

    def test_other_worker_commands_leave_it_alone(self):
        with Store(self.home) as store:
            install.write_worker(self.home, install.worker_label(store.identity()), ["/usr/bin/true"])
        for command in ("start", "stop"):
            self.worker(command)
        self.assertEqual(self.adapters(), [])

    def test_a_stopped_connection_stays_stopped(self):
        self.pids[self.LABEL] = None
        self.assertEqual(self.worker().get("connections"),
                         [{"label": self.LABEL, "restarted": False, "why": "it wasn't running"}])
        self.assertEqual(self.adapters(), [])

    def test_only_this_employees_own_postern(self):
        other = self.root / "bob"
        name = "com.synthetics.adapter.x%d"
        self.postern(name % 1, other)
        self.postern(name % 2, self.home, other)
        install.write_adapter(self.home, name % 3, ["/bin/false", "--home", str(self.home)])
        self.pids.update({name % n: 200 for n in (1, 2, 3)})
        self.worker()
        self.assertEqual(self.adapters(), [self.LABEL])

    def test_says_what_to_do_when_it_does_not_come_back(self):
        for trouble in ("refuse", "stuck"):
            with self.subTest(trouble):
                self.refuse, self.stuck = trouble == "refuse", trouble == "stuck"
                with self.assertRaises(RuntimeError) as caught:
                    self.worker()
                said = str(caught.exception)
                for part in ("Ada was restarted, but its message connection didn't", "Run the same command again",
                             "log out of this Mac and log in", self.LABEL + ".stderr.log"):
                    self.assertIn(part, said)


@unittest.skipUnless(sys.platform == "darwin", "macOS launchd integration")
class RealJob(Base):
    """A real launchd job running a copy of postern.py that changes while it runs, as in an update."""

    def test_the_running_connection_gets_the_new_code(self):
        label = "com.synthetics.adapter.restarttest-" + uuid.uuid4().hex[:12]
        code, seen = self.root / "connection.py", self.root / "seen.txt"
        script = "import sys,time\nopen(%r,'a').write('%s\\n')\ntime.sleep(60)\n"
        code.write_text(script % (str(seen), "old"))
        path = install.write_adapter(self.home, label, [sys.executable, str(code), "postern", "run", "--config",
                                                        str(self.config("real", self.home))])
        data = plistlib.loads(path.read_bytes())
        data["ThrottleInterval"] = 1
        path.write_bytes(plistlib.dumps(data).replace(b"<plist version",
                                                      service.MANAGED_MARKER + b"\n<plist version", 1))
        target = "gui/%d/%s" % (os.getuid(), label)
        self.addCleanup(subprocess.run, ["/bin/launchctl", "bootout", target], capture_output=True)
        service.bootstrap_launch_agent(path)
        deadline = time.monotonic() + 10
        while not seen.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        code.write_text(script % (str(seen), "new"))
        with patch.object(service, "restart_launch_agent", lambda label: {"label": label}):  # there is no worker
            result = self.worker()
        self.assertEqual(seen.read_text().split(), ["old", "new"])
        self.assertEqual(result["connections"], [{"label": label, "restarted": True}])


if __name__ == "__main__":
    unittest.main()
