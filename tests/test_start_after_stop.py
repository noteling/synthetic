"""`stop` unloads a worker or adapter; `start` must bring it back from its installed file."""
import argparse
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from synthetics import install, service
from synthetics.store import Store


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home, self.agents = self.root / "ada", self.root / "agents"
        with Store(self.home) as store:
            store.initialize("Ada", "Research", "test")
            self.label = install.worker_label(store.identity())
        mock = patch.object(service, "_agents_directory", lambda value: Path(value or self.agents))  # never the real one
        mock.start()
        self.addCleanup(mock.stop)

    def run_command(self, *argv):
        parser = argparse.ArgumentParser()
        install.add_commands(parser.add_subparsers(dest="command"))
        return install.handle(parser.parse_args(argv), self.home)

    def start(self):
        return self.run_command("worker", "start")


class Fake(Base):
    """launchd as probed on macOS 26: bootout returns at once, the job stays as SIGTERMed until its process ends."""

    def setUp(self):
        super().setUp()
        self.calls, self.states = [], ["absent"]  # the last state stays
        for mock in (patch.object(subprocess, "run", self.launchctl), patch.object(time, "sleep")):
            mock.start()
            self.addCleanup(mock.stop)

    def launchctl(self, args, check=False, **kwargs):
        verb, state = args[1], self.states[0]
        if verb == "print":
            if len(self.states) > 1:
                self.states.pop(0)
            code = 113 if state == "absent" else 0
            return subprocess.CompletedProcess(args, code, "state = %s\n" % state, "")
        self.calls.append(" ".join(args[1:-1] if verb != "bootstrap" else args[1:2]))
        if verb == "kickstart" and state == "absent":
            raise subprocess.CalledProcessError(113, args, "", "Could not find service")
        return subprocess.CompletedProcess(args, 0, "", "")

    def write(self):
        return install.write_worker(self.home, self.label, [sys.executable, "-c", "pass"], self.agents)

    def test_start_loads_a_stopped_worker(self):
        self.write()
        self.assertEqual(self.start()["label"], self.label)
        self.assertEqual(self.calls, ["bootstrap"])

    def test_worker_start_takes_the_folder_it_was_installed_to(self):
        other = self.root / "other"
        install.write_worker(self.home, self.label, [sys.executable, "-c", "pass"], other)
        result = self.run_command("worker", "start", "--launch-agents-dir", str(other))
        self.assertEqual(result["plist"], str(other / (self.label + ".plist")))

    def test_start_loads_a_stopped_adapter(self):
        label = "com.synthetics.adapter.mail"
        install.write_adapter(self.home, label, [sys.executable, "-c", "pass"], launch_agents_dir=self.agents)
        self.run_command("adapter", "start", "--label", label, "--launch-agents-dir", str(self.agents))
        self.assertEqual(self.calls, ["bootstrap"])

    def test_start_waits_while_the_old_process_ends(self):
        self.write()
        self.states = ["SIGTERMed", "SIGTERMed", "absent"]
        self.start()
        self.assertEqual(self.calls, ["bootstrap"])

    def test_start_says_so_when_the_old_process_does_not_end(self):
        self.write()
        self.states = ["SIGTERMed"]
        with patch.object(install, "STOPPING_WAIT", 0, create=True), \
                self.assertRaisesRegex(RuntimeError, "still stopping.*same command again"):
            self.start()
        self.assertEqual(self.calls, [])

    def test_start_runs_a_loaded_worker_that_ended_by_itself(self):
        self.states = ["not running"]
        self.start()
        self.assertEqual(self.calls, ["kickstart"])

    def test_start_leaves_a_running_worker_alone(self):
        self.states = ["running"]
        self.assertTrue(self.start()["already_loaded"])
        self.assertEqual(self.calls, [])

    def test_start_without_an_installed_file_names_install(self):
        with self.assertRaisesRegex(ValueError, "isn't installed.*worker install"):
            self.start()
        self.assertEqual(self.calls, [])

    def test_restart_of_a_stopped_one_names_start_and_does_not_load_it(self):
        self.write()
        with self.assertRaisesRegex(RuntimeError, "is stopped.*worker start"):
            self.run_command("worker", "restart")
        with self.assertRaisesRegex(RuntimeError, "is stopped.*adapter start --label com.synthetics.adapter.mail"):
            self.run_command("adapter", "restart", "--label", "com.synthetics.adapter.mail")
        self.assertNotIn("bootstrap", self.calls)


@unittest.skipUnless(sys.platform == "darwin", "macOS launchd integration")
class RealJob(Base):
    def test_stop_and_at_once_start(self):
        """The process takes a second to end, as a worker does."""
        label = "com.synthetics.adapter.starttest-" + uuid.uuid4().hex[:12]
        seen = self.root / "seen.txt"
        code = ("import os,signal,sys,time\n"
                "signal.signal(15, lambda *a: (time.sleep(1), sys.exit(0)))\n"
                "open(%r, 'a').write('%%d\\n' %% os.getpid())\n"
                "while True: time.sleep(.1)\n" % str(seen))
        path = install.write_adapter(self.home, label, [sys.executable, "-c", code], launch_agents_dir=self.agents)
        data = plistlib.loads(path.read_bytes())
        data["ThrottleInterval"] = 1
        path.write_bytes(plistlib.dumps(data).replace(b"<plist version",
                                                      service.MANAGED_MARKER + b"\n<plist version", 1))
        self.addCleanup(subprocess.run, ["/bin/launchctl", "bootout", "gui/%d/%s" % (os.getuid(), label)],
                        capture_output=True)
        service.bootstrap_launch_agent(path)
        self.wait_for(seen, 1)
        where = ("--label", label, "--launch-agents-dir", str(self.agents))
        self.run_command("adapter", "stop", *where)
        self.run_command("adapter", "start", *where)
        first, second = self.wait_for(seen, 2)
        self.assertNotEqual(first, second)
        self.assertEqual(install.service_pid(label), int(second))

    def wait_for(self, seen, count):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            lines = seen.read_text().split() if seen.exists() else []
            if len(lines) >= count:
                return lines
            time.sleep(.05)
        self.fail("the job didn't start %d times" % count)


if __name__ == "__main__":
    unittest.main()
