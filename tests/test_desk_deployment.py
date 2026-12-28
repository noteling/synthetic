"""The parts every deployment addition to Desk shares: its config file, its commands, the owner's log."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from synthetics import desk_deployment as deployment


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve()
        self.path = self.state / "deployment.json"

    def write(self, text, mode=0o600):
        self.path.write_text(text)
        self.path.chmod(mode)


class Config(Base):
    def test_nothing_registered(self):
        self.assertEqual(deployment.load(self.state), {})

    def test_each_reader_finds_its_own_key(self):
        self.write('{"v": 1, "tabs": [1], "actions": [2]}')
        self.assertEqual(deployment.load(self.state)["actions"], [2])

    def test_refused_files(self):
        for text in ("{", "[]", "{}", '{"v": 2}', '{"v": true}', '{"v": 1, "v": 1}', '{"v": 1, "x": NaN}'):
            with self.subTest(text):
                self.write(text)
                with self.assertRaises(deployment.Invalid):
                    deployment.load(self.state)

    def test_others_can_write_it(self):
        self.write('{"v": 1}', 0o620)
        with self.assertRaises(deployment.Invalid):
            deployment.load(self.state)

    def test_a_link_is_refused(self):
        real = self.state / "real.json"
        real.write_text('{"v": 1}')
        for link in (os.symlink, os.link):
            with self.subTest(link.__name__):
                link(real, self.path)
                with self.assertRaises(deployment.Invalid):
                    deployment.load(self.state)
                self.path.unlink()

    def test_command(self):
        self.assertEqual(deployment.command(["/bin/echo", "a b"]), ("/bin/echo", "a b"))
        for bad in ("/bin/echo a", [], ["echo"], ["/bin/echo", 1], ["/bin/echo", "a\0b"], None):
            with self.subTest(bad), self.assertRaises(deployment.Invalid):
                deployment.command(bad)


class Run(Base):
    def run_code(self, code, request=None, **kwargs):
        return deployment.run([sys.executable, "-c", code], request or {}, **kwargs)

    def test_json_in_and_out(self):
        code = "import json,sys; print(json.dumps({'got': json.load(sys.stdin)}))"
        self.assertEqual(self.run_code(code, {"name": "Zoë $(id)"}), {"got": {"name": "Zoë $(id)"}})

    def test_no_usable_answer(self):
        for code in ("", "print('x')", "print('[]')", "print('{}{}')", "print('{}'); raise SystemExit(1)"):
            with self.subTest(code), self.assertRaises(deployment.HookFailed):
                self.run_code(code)
        with self.assertRaises(deployment.HookFailed):
            deployment.run(["/nonexistent/hook"], {})

    def test_a_command_that_reads_nothing(self):
        self.assertEqual(self.run_code("print('{}')", {"x": "y" * 1000000}), {})

    def test_time_limit_stops_its_helpers_too(self):
        mark = self.state / "late"
        helper = "import time,pathlib; time.sleep(2); pathlib.Path(%r).touch()" % str(mark)
        code = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',%r]); time.sleep(30)" % helper
        started = time.monotonic()
        with self.assertRaises(deployment.HookFailed):
            self.run_code(code, timeout=1)
        self.assertLess(time.monotonic() - started, 5)
        time.sleep(2.5)
        self.assertFalse(mark.exists())


class Log(Base):
    def test_lines(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        deployment.record(self.state, "david", "settings.save", home="rowan")
        deployment.record(self.state, "david", "worker.restart", home="fern")
        path = self.state / "owner-actions.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual([(r["human"], r["action"], r["home"]) for r in rows],
                         [("david", "settings.save", "rowan"), ("david", "worker.restart", "fern")])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_a_linked_log_is_refused(self):
        other = self.state / "other"
        other.touch()
        (self.state / "owner-actions.jsonl").symlink_to(other)
        with self.assertRaises(OSError):
            deployment.record(self.state, "david", "x")
        self.assertEqual(other.read_text(), "")


if __name__ == "__main__":
    unittest.main()
