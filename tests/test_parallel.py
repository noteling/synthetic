"""The parallel runner (tests/parallel.py) on a tiny made-up project, with a fake launchctl and home."""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import parallel

HERE = Path(__file__).resolve().parent
GOOD = "    def test_good(self):\n        pass\n"


class ParallelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.tests = self.root / "project" / "tests"
        self.tests.mkdir(parents=True)
        for name in ("__init__.py", "launchguard.py", "parallel.py"):
            shutil.copy(str(HERE / name), str(self.tests / name))
        self.alone("")
        (self.root / "bin").mkdir()
        self.labels = self.root / "labels"
        self.labels.write_text("")
        launchctl = self.root / "bin" / "launchctl"
        launchctl.write_text("#!/bin/sh\ncat '%s'\n" % self.labels)
        launchctl.chmod(0o700)
        self.env = dict(os.environ, HOME=str(self.root), PATH="%s:/usr/bin:/bin" % (self.root / "bin"),
                        MARK=str(self.root / "mark"), PYTHONDONTWRITEBYTECODE="1")
        self.runs = 0

    def alone(self, text):
        (self.tests / "alone.txt").write_text("# a comment\n" + text)

    def file(self, name, body=GOOD, top=""):
        (self.tests / (name + ".py")).write_text(
            "import os, subprocess, sys, tempfile, time, unittest\nMARK = os.environ['MARK']\n%s\n"
            "class T(unittest.TestCase):\n%s" % (top, body))

    def argv(self, *args):
        self.runs += 1
        self.logs = self.root / ("logs%d" % self.runs)
        return [sys.executable, "-m", "tests.parallel", "--logs", str(self.logs)] + list(args)

    def go(self, *args, code=0):
        done = subprocess.run(self.argv(*args), cwd=str(self.tests.parent), env=self.env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
        self.assertEqual(done.returncode, code, done.stdout)
        summary = self.logs / "summary.json"
        self.summary = json.loads(summary.read_text()) if summary.exists() else None
        return done.stdout

    def test_all_files_pass_each_with_its_own_log_and_temp_folder(self):
        body = ("    def test_tmp(self):\n        open(MARK + __name__, 'w').write(tempfile.mkdtemp())\n"
                "    @unittest.skip('no')\n    def test_skipped(self):\n        pass\n")
        self.file("test_a", body)
        self.file("test_b", body)
        out = self.go()
        self.assertIn("PASSED: found 4 tests, ran 4, skipped 2", out)
        folders = {Path((self.root / ("marktests." + n)).read_text()).parent for n in ("test_a", "test_b")}
        self.assertEqual(len(folders), 2)
        self.assertFalse(any(f.exists() for f in folders))
        self.assertIn("test_tmp", (self.logs / "test_a.log").read_text())

    def test_only_the_named_files_run(self):
        self.file("test_a")
        self.file("test_b", "    def test_bad(self):\n        self.fail()\n")
        for name in ("tests/test_a.py", "test_a", "tests.test_a"):
            self.go(name)
            self.assertEqual(list(self.summary["files"]), ["test_a"])
        for name in ("test_c", "other/test_a.py"):
            self.assertIn("no such test file", self.go(name, code=2))

    def test_a_named_file_without_tests_fails_the_run(self):
        self.file("test_a")
        (self.tests / "test_b.py").write_text("")
        self.assertIn("FAILED: no tests in test_b", self.go("test_a", "test_b", code=1))
        self.assertIn("PASSED: found 1 tests", self.go())

    def test_a_failure_fails_the_run(self):
        self.file("test_a")
        self.file("test_b", "    def test_bad(self):\n        self.fail()\n")
        out = self.go(code=1)
        self.assertIn("FAILED test_b: tests.test_b.T.test_bad", out)
        self.assertEqual(self.summary["files"]["test_b"]["again"]["status"], "failed")

    def test_passed_only_alone_is_listed_and_is_not_a_pass(self):
        self.file("test_a", "    def test_once(self):\n        first = not os.path.exists(MARK)\n"
                            "        open(MARK, 'w').close()\n        self.assertFalse(first)\n")
        out = self.go(code=3)
        self.assertIn("PASSED ONLY ALONE test_a: tests.test_a.T.test_once", out)
        self.assertIn("NOT PASSED", out.splitlines()[-1])
        self.assertEqual(self.summary["passed_only_alone"], ["test_a"])

    def test_a_crash_fails_the_run_even_if_the_rerun_passes(self):
        for how in ("os._exit(0)", "os._exit(1)", "os.kill(os.getpid(), 9)"):
            with self.subTest(how):
                if os.path.exists(self.env["MARK"]):
                    os.unlink(self.env["MARK"])
                self.file("test_a", GOOD + "    def test_crash(self):\n        if not os.path.exists(MARK):\n"
                                           "            open(MARK, 'w').close()\n            %s\n" % how)
                out = self.go(code=1)
                self.assertIn("LOST test_a: crashed", out)
                self.assertEqual(self.summary["failed"], ["test_a"])
                self.assertEqual(self.summary["files"]["test_a"]["again"]["status"], "ok")

    def test_a_crash_after_the_result_was_written_is_a_crash(self):
        self.file("test_a", GOOD, "import atexit\nif '--part' in sys.argv:\n    atexit.register(os._exit, 7)\n")
        self.assertIn("LOST test_a: crashed: exit code 7", self.go(code=1))

    def test_a_test_that_was_found_but_did_not_run_fails_the_run(self):
        self.file("test_a", GOOD + "    if '--part' not in sys.argv:\n        def test_gone(self):\n            pass\n")
        self.assertIn("found 2 tests, but 1 of them didn't run and 0 others did", self.go(code=1))

    def test_a_test_that_ran_but_was_not_found_fails_the_run(self):
        self.file("test_a", GOOD + "    if '--part' in sys.argv:\n        def test_new(self):\n            pass\n")
        self.assertIn("found 1 tests, but 0 of them didn't run and 1 others did", self.go(code=1))

    def test_a_file_that_discover_finds_elsewhere_fails_a_full_run(self):
        self.file("test_a")
        inner = self.tests / "more"
        inner.mkdir()
        (inner / "__init__.py").write_text("")
        shutil.copy(str(self.tests / "test_a.py"), str(inner / "test_b.py"))
        self.assertIn("hold 1 tests, but unittest discover finds 3", self.go(code=1))

    def test_a_file_that_cannot_be_imported_fails_the_run(self):
        self.file("test_a", top="import no_such_module")
        self.assertIn("FAILED test_a", self.go(code=1))

    def test_a_class_or_module_skipped_as_a_whole_is_skipped_not_lost(self):
        skip = "raise unittest.SkipTest('no')"
        self.file("test_a", "    @classmethod\n    def setUpClass(cls):\n        %s\n%s" % (skip, GOOD))
        self.file("test_b", top="def setUpModule():\n    %s\n" % skip)
        self.assertIn("PASSED: found 2 tests, ran 0, skipped 2", self.go())

    def test_a_failed_class_setup_is_a_failure(self):
        self.file("test_a", "    @classmethod\n    def setUpClass(cls):\n        raise ValueError\n" + GOOD)
        self.assertIn("FAILED test_a: setUpClass", self.go(code=1))

    def test_a_file_that_takes_too_long_is_stopped_and_fails(self):
        self.file("test_a", "    def test_slow(self):\n        time.sleep(60)\n")
        self.assertIn("LOST test_a: ran out of time", self.go("--limit", "1", code=1))

    def test_alone_files_run_after_the_others_and_one_at_a_time(self):
        body = ("    def test_note(self):\n        note = lambda w: open(MARK, 'a').write(__name__ + w)\n"
                "        note(' in\\n')\n        time.sleep(0.3)\n        note(' out\\n')\n")
        for name in ("test_a", "test_b", "test_c"):
            self.file(name, body)
        self.alone("test_a.py  why\ntest_b.py  why\n")
        self.go()
        lines = Path(self.env["MARK"]).read_text().split("\n")[:-1]
        self.assertEqual(lines[:2], ["tests.test_c in", "tests.test_c out"])
        self.assertEqual([l.split()[1] for l in lines], ["in", "out"] * 3)
        self.alone("test_gone.py  why\n")
        self.assertIn("alone.txt names test_gone.py", self.go(code=2))

    def test_files_really_run_at_the_same_time(self):
        # Each waits until the other has started, so this can only pass with two at once.
        body = ("    def test_meet(self):\n        open(MARK + __name__[-1], 'w').close()\n"
                "        end = time.monotonic() + 20\n"
                "        while not os.path.exists(MARK + '%s'):\n"
                "            self.assertLess(time.monotonic(), end)\n            time.sleep(0.02)\n")
        self.file("test_a", body % "b")
        self.file("test_b", body % "a")
        self.go("-j", "2")

    def test_a_launchd_job_left_behind_fails_the_run(self):
        for label, code in (("'com.synthetics.worker.new'", 1),
                            ("'com.synthetics.test.x.p%d.ab' % os.getpid()", 1),
                            ("'com.synthetics.test.x.p%d.ab' % 999999", 0)):  # another suite's
            with self.subTest(label):
                self.labels.write_text("")
                self.file("test_a", "    def test_load(self):\n        open(%r, 'w').write('-\\t0\\t' + %s + '\\n')\n"
                          % (str(self.labels), label))
                self.assertEqual("FAILED launchd guard" in self.go(code=code), bool(code))

    def test_a_launchd_file_left_behind_fails_the_run(self):
        agents = self.root / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        (agents / "com.synthetics.worker.old.plist").write_text("")  # there before the run: not counted
        self.file("test_a", "    def test_install(self):\n        open(%r, 'w').close()\n"
                  % str(agents / "com.synthetics.worker.new.plist"))
        out = self.go(code=1)
        self.assertIn("real launchd jobs: com.synthetics.worker.new.plist.", out)

    def test_processes_left_running_are_killed_and_named(self):
        self.file("test_a", "    def test_leave(self):\n        p = subprocess.Popen(['sleep', '60'])\n"
                            "        open(MARK, 'w').write(str(p.pid))\n")
        self.assertIn("test_a left processes running", self.go())
        self.assert_gone()

    def test_stopping_the_run_stops_all_its_tests(self):
        body = ("    def test_slow(self):\n        mark = MARK + __name__[-1]\n"
                "        open(mark + '.new', 'w').write(str(os.getpid()))\n"
                "        os.rename(mark + '.new', mark)\n        time.sleep(60)\n")
        self.file("test_a", body)
        self.file("test_b", body)
        marks = [Path(self.env["MARK"] + n) for n in "ab"]
        stops = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM)
        for number in stops:
            with self.subTest(number):
                for mark in marks:
                    if mark.exists():
                        mark.unlink()
                run = subprocess.Popen(self.argv("-j", "2"), cwd=str(self.tests.parent), env=self.env,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       # under nohup or `&` this process may ignore some of them; the run must not
                                       preexec_fn=lambda: [signal.signal(n, signal.SIG_DFL) for n in stops])
                self.addCleanup(run.wait)
                self.addCleanup(run.kill)
                end = time.monotonic() + 30
                while not all(m.exists() for m in marks) and time.monotonic() < end:
                    time.sleep(0.05)
                run.send_signal(number)
                self.assertEqual(run.wait(timeout=30), 1)
                for mark in marks:
                    self.assert_gone(mark)

    def test_a_stop_while_a_part_is_starting_still_reaches_that_part(self):
        run = parallel.Run(self.root, self.root, 1)
        with mock.patch.object(parallel.signal, "signal"), \
                mock.patch.object(parallel, "Part", side_effect=lambda *_: run.on_stop() or "the part"):
            with self.assertRaises(SystemExit):
                run.start("test_a")
        self.assertEqual(run.active, ["the part"])

    def test_a_stop_does_not_signal_a_part_that_already_finished(self):
        self.file("test_a")
        with mock.patch.object(parallel, "ROOT", self.tests.parent), mock.patch.dict(os.environ, self.env):
            run = parallel.Run(self.root, self.root, 60)
            run.start("test_a", ["tests.test_a.T.test_good"], run)
        part = run.active[0]
        self.addCleanup(part.process.wait)
        self.addCleanup(part.process.kill)
        while not part.finished():
            time.sleep(0.02)
        self.assertEqual(part.status, "ok", part.why)
        with mock.patch.object(parallel.os, "killpg") as killpg:
            run.stop()  # the part is still in `active`, as when a stop arrives while its result is printed
        killpg.assert_not_called()

    def assert_gone(self, mark=None):
        pid = int(Path(mark or self.env["MARK"]).read_text())
        end = time.monotonic() + 10
        while time.monotonic() < end:  # a killed orphan stays visible until launchd has reaped it
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail("process %d is still running" % pid)


class AloneListTests(unittest.TestCase):
    def test_every_file_in_alone_txt_exists_and_has_a_reason(self):
        for name in parallel.alone_files():
            self.assertTrue((HERE / (name + ".py")).exists(), name)
        for line in (HERE / "alone.txt").read_text().splitlines():
            self.assertTrue(line.startswith("#") or len(line.split()) > 2, line)


if __name__ == "__main__":
    unittest.main()
