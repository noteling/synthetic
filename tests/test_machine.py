"""Machine time (docs/machine.md): the waiting line for work that must run alone. Real processes with short made-up
commands, and a separate lock folder, marker and database for every test."""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from synthetics import machine
from synthetics.store import Store

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "synthetics" / "machine.py"
# The same commands, output and exit codes as the screen kits' lock.sh.
LOCK = r'''#!/bin/bash
L=$(cd "$(dirname "$0")" && pwd)/screen.lock
state() { [ -e "$L" ] || { echo FREE; return; }; i=$(cat "$L/info" 2>/dev/null); p=$(echo "$i" | awk '{print $2}')
  if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then echo "HELD $i"; else echo "STALE ${i:-no-info}"; fi; }
case "$1" in
take) if mkdir "$L" 2>/dev/null; then echo "$2 $3 now" > "$L/info"; exit 0; fi
  case "$(state)" in HELD*) exit 3;; *) exit 4;; esac;;
drop) [ -e "$L" ] || exit 0; [ "$(awk '{print $2}' "$L/info")" = "$2" ] || exit 3; rm -f "$L/info"; rmdir "$L";;
check) state;;
esac
'''


# One per test, in a session of its own. It reads the pids the test started until its input closes, which also happens
# when the test run is killed halfway. Then it stops the test's processes. A process counts as the test's only when
# its working folder is the test's own temporary folder, so a reused pid is never signalled.
WATCHER = r"""
import os, shutil, signal, sqlite3, subprocess, sys, time
folder = sys.argv[1]
signal.signal(signal.SIGINT, signal.SIG_IGN)
words = sys.stdin.read().split()

def ours():
    pids, groups = {w for w in words if w != "done"}, set()
    try:
        db = sqlite3.connect("file:%s/mt/bookings.sqlite3?mode=ro" % folder, uri=True, timeout=5)
        for runner, child in db.execute("SELECT runner_pid, child_pid FROM bookings"):
            pids.add(str(runner or ""))
            groups.add(str(child or ""))
        db.close()
    except sqlite3.Error:
        pass
    found = set()
    for option, numbers in (("-p", pids - {""}), ("-g", groups - {""})):
        if numbers:
            out = subprocess.run(["/usr/sbin/lsof", "-nPw", "-a", "-d", "cwd", option, ",".join(sorted(numbers)),
                                  "-Fpn"], stdout=subprocess.PIPE, universal_newlines=True).stdout
            pid = None
            for line in out.splitlines():
                if line[0] == "p":
                    pid = int(line[1:])
                elif line[0] == "n" and (line[1:] + "/").startswith(folder + "/"):
                    found.add(pid)
    return found

end, clear = time.time() + 15, 0
while clear < 2 and time.time() < end:
    left = ours()
    clear = 0 if left else clear + 1
    for pid in left:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    time.sleep(0.1)
if "done" not in words:
    shutil.rmtree(folder, ignore_errors=True)
sys.exit(0 if clear == 2 else "test processes still running: %s" % ours())
"""


def wait_for(predicate, timeout=25.0):
    end = time.time() + timeout
    while time.time() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    return predicate()


def running(pid):
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], stdout=subprocess.PIPE, universal_newlines=True).stdout
    return bool(out.strip()) and not out.strip().startswith("Z")


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name).resolve()
        (self.dir / "lock.sh").write_text(LOCK)
        self.lock, self.marker = self.dir / "screen.lock", self.dir / "QUIET"
        self.line = machine.Line.create(self.dir / "mt", self.dir / "lock.sh", self.marker, "employee-boss")
        self.configure(poll=0.1, grace=1.0, calm_cpu=1e9, calm_wait=0)
        self.started = []
        self.watcher = subprocess.Popen([sys.executable, "-c", WATCHER, str(self.dir)], cwd="/", stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL, start_new_session=True, universal_newlines=True)
        self.addCleanup(self.reap)
        self.homes = {}

    def reap(self):
        for process in self.started:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()
        self.watcher.communicate("done\n")
        self.assertEqual(self.watcher.returncode, 0)

    def configure(self, **settings):
        with self.line.open() as db:
            for name, value in settings.items():
                db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (name, json.dumps(value)))
        self.line = machine.Line(self.dir / "mt")

    def rows(self):
        with self.line.open() as db:
            return [dict(r) for r in db.execute("SELECT * FROM bookings ORDER BY created_at")]

    def row(self, booking):
        return next(r for r in self.rows() if r["id"] == booking)

    def session(self, name):
        """The environment of a running session of a made-up employee."""
        if name not in self.homes:
            home = self.dir / name
            with Store(home) as store:
                store.initialize(name, "Tester")
                self.homes[name] = dict(os.environ, SYNTHETICS_HOME=str(home),
                                        SYNTHETICS_SESSION_RUN=store.run_begin()["id"])
        return self.homes[name]

    def start(self, name, command, *options, minutes="5"):
        """A booking in the background; command None means `place`. Returns (process, booking id)."""
        before = {r["id"] for r in self.rows()}
        args = ["--minutes", minutes, "--why", "timing"] if minutes else []
        kind, last = ("place", []) if command is None else ("run", ["--", "/bin/sh", "-c", command])
        process = subprocess.Popen([sys.executable, str(TOOL), "--root", str(self.dir / "mt"), kind] + args +
                                   list(options) + last, env=self.session(name),
                                   cwd=str(self.dir), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, universal_newlines=True)
        self.started.append(process)
        self.watcher.stdin.write("%d\n" % process.pid)
        self.watcher.stdin.flush()
        if "--rejoin" in options:
            return process, options[options.index("--rejoin") + 1]
        new = wait_for(lambda: {r["id"] for r in self.rows()} - before or process.poll() is not None)
        self.assertNotEqual(new, True, "ended without a booking")
        return process, new.pop()

    def tool(self, name, *args, booking=""):
        return subprocess.run([sys.executable, str(TOOL), "--root", str(self.dir / "mt")] + list(args),
                              env=dict(self.session(name) if name else dict(os.environ, SYNTHETICS_SESSION_RUN=""),
                                       SYNTHETICS_MACHINE_BOOKING=booking),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=60)

    def until(self, booking, state):
        self.assertTrue(wait_for(lambda: self.row(booking)["state"] == state), self.row(booking))
        return self.row(booking)

    def until_command(self, booking):
        self.assertTrue(wait_for(lambda: self.row(booking)["started_at"]), self.row(booking))
        return self.row(booking)

    def crash(self, process):
        process.kill()
        process.wait()

    def text(self, name):
        path = self.dir / name
        return path.read_text() if path.exists() else ""


class TheTestsThemselves(unittest.TestCase):
    def test_a_test_run_killed_halfway_leaves_no_process_and_no_folder(self):
        code = ("import time, unittest\nfrom tests.test_machine import Base, wait_for\n"
                "class Halfway(Base):\n"
                "    def runTest(self):\n"
                "        process, booking = self.start('ann', 'sleep 40 & echo $! > inner; wait')\n"
                "        inner = wait_for(lambda: self.text('inner').strip())\n"
                "        print(self.dir, process.pid, self.row(booking)['child_pid'], inner, flush=True)\n"
                "        time.sleep(40)\n"
                "unittest.TextTestRunner().run(Halfway())\n")
        run = subprocess.Popen([sys.executable, "-c", code], cwd=str(ROOT), stdout=subprocess.PIPE,
                               universal_newlines=True)
        self.addCleanup(run.stdout.close)
        self.addCleanup(run.wait)
        self.addCleanup(run.kill)
        folder, *pids = run.stdout.readline().split()
        self.assertEqual([running(int(pid)) for pid in pids], [True] * 3)
        run.kill()
        self.assertTrue(wait_for(lambda: not any(running(int(pid)) for pid in pids), 15), pids)
        self.assertTrue(wait_for(lambda: not Path(folder).exists(), 15), folder)


class TheLine(Base):
    def test_one_at_a_time_in_order_with_the_lock_held(self):
        note = "cat screen.lock/info >> who; echo start-%s >> log; sleep 0.6; echo end-%s >> log"
        first, a = self.start("ann", note % ("a", "a"))
        second, b = self.start("ben", note % ("b", "b"))
        third, c = self.start("cy", note % ("c", "c"))
        for process in (first, second, third):
            self.assertEqual(process.wait(timeout=40), 0)
        self.assertEqual(self.text("log").split(), ["start-a", "end-a", "start-b", "end-b", "start-c", "end-c"])
        self.assertEqual([line.split()[0] for line in self.text("who").splitlines()],
                         ["ann." + a, "ben." + b, "cy." + c])
        self.assertFalse(self.lock.exists())
        self.assertEqual([r["state"] for r in self.rows()], ["done"] * 3)

    def test_the_commands_exit_code_is_returned(self):
        process, booking = self.start("ann", "exit 7")
        self.assertEqual(process.wait(timeout=30), 7)
        self.assertEqual((self.row(booking)["state"], self.row(booking)["rc"]), ("done", 7))
        process, booking = self.start("ann", "kill -9 $$")
        self.assertEqual(process.wait(timeout=30), 137)

    def test_waits_for_a_lock_or_marker_from_outside_and_never_clears_them(self):
        self.lock.mkdir()
        (self.lock / "info").write_text("kit %d now\n" % os.getpid())
        self.marker.write_text("someone else's\n")
        process, booking = self.start("ann", "echo ran > ran")
        time.sleep(1)
        self.assertEqual(self.row(booking)["state"], "waiting")
        (self.lock / "info").unlink()
        self.lock.rmdir()
        time.sleep(1)
        self.assertEqual((self.row(booking)["state"], self.text("ran")), ("waiting", ""))
        self.assertEqual(self.marker.read_text(), "someone else's\n")
        self.marker.unlink()
        self.assertEqual(process.wait(timeout=30), 0)
        self.assertEqual(self.text("ran"), "ran\n")

    def test_a_stale_lock_of_someone_else_stays_and_is_shown(self):
        self.lock.mkdir()
        (self.lock / "info").write_text("kit 999999 now\n")
        process, booking = self.start("ann", "echo ran > ran")
        time.sleep(1)
        self.assertEqual(self.row(booking)["state"], "waiting")
        self.assertTrue(self.lock.exists())
        self.assertIn("STALE kit 999999", self.tool(None, "list").stdout)

    def test_quiet_marker_is_up_during_the_run_only(self):
        process, booking = self.start("ann", "cat QUIET > seen", "--quiet-marker")
        self.assertEqual(process.wait(timeout=30), 0)
        self.assertTrue(self.text("seen").startswith("ann.%s " % booking))
        self.assertFalse(self.marker.exists())

    def test_own_lock_leaves_the_lock_to_the_command_and_reports_one_left_behind(self):
        process, booking = self.start("ann", "bash lock.sh check > seen; bash lock.sh take kit $$ /dev/null",
                                      "--own-lock")
        self.assertEqual(process.wait(timeout=30), 0)
        self.assertEqual(self.text("seen"), "FREE\n")
        self.assertIn("left the screen lock behind", self.row(booking)["detail"])
        self.assertTrue(self.lock.exists())

    def test_the_line_itself_keeps_a_second_booking_out_when_no_lock_is_held(self):
        first, a = self.start("ann", "sleep 2; echo a >> log", "--own-lock")  # never takes the lock
        self.until_command(a)
        second, b = self.start("ben", "echo b >> log", "--own-lock")
        self.assertEqual((first.wait(timeout=30), second.wait(timeout=30)), (0, 0))
        self.assertEqual(self.text("log").split(), ["a", "b"])

    def test_own_lock_still_waits_for_a_lock_from_outside(self):
        self.lock.mkdir()
        (self.lock / "info").write_text("kit %d now\n" % os.getpid())
        process, booking = self.start("ann", "echo ran > ran", "--own-lock")
        time.sleep(1)
        self.assertEqual((self.row(booking)["state"], self.text("ran")), ("waiting", ""))
        self.assertEqual(self.tool(None, "clear").returncode, 1)
        (self.lock / "info").unlink()
        self.lock.rmdir()
        self.assertEqual(process.wait(timeout=30), 0)

    def test_a_marker_someone_else_put_up_during_the_run_stays(self):
        for options in ((), ("--quiet-marker",)):
            process, booking = self.start("ann", "echo kit > QUIET", *options)
            self.assertEqual(process.wait(timeout=30), 0)
            self.assertEqual((self.row(booking)["state"], self.text("QUIET")), ("done", "kit\n"))
            self.marker.unlink()

    def test_a_busy_computer_is_waited_for_then_marked_not_alone(self):
        self.configure(calm_cpu=-1.0, calm_wait=1)
        process, booking = self.start("ann", "true")
        self.assertEqual(process.wait(timeout=30), 0)
        row = self.row(booking)
        self.assertEqual((row["state"], row["alone"]), ("done", 0))
        self.assertIn("not alone", row["detail"])
        self.configure(calm_cpu=1e9)
        process, booking = self.start("ann", "true")
        self.assertEqual(process.wait(timeout=30), 0)
        self.assertEqual(self.row(booking)["alone"], 1)

    def test_a_screen_booking_starts_on_a_busy_computer_and_claims_nothing_about_it(self):
        self.configure(calm_cpu=-1.0, calm_wait=20)
        process, booking = self.start("ann", "true", "--why", "screen")
        self.assertEqual(process.wait(timeout=60), 0)
        row = self.row(booking)
        self.assertEqual((row["state"], row["alone"], row["detail"]), ("done", None, "finished"))
        self.assertLess(row["started_at"] - row["created_at"], 15)


class Rules(Base):
    def test_limits_on_reason_length_and_number(self):
        def refused(*options):
            done = self.tool("ann", "run", *(options + ("--", "true")))
            self.assertEqual(done.returncode, 2, done.stdout)
            return done.stdout
        self.assertIn("screen or timing", refused("--minutes", "5", "--why", "convenience"))
        self.assertIn("between 1 and", refused("--minutes", "0", "--why", "timing"))
        self.assertIn("between 1 and", refused("--minutes", "301", "--why", "timing"))
        self.assertIn("--minutes", refused("--why", "timing"))
        self.assertEqual(self.rows(), [])
        self.marker.write_text("hold\n")
        self.start("ann", "true")
        self.start("ann", "true")
        self.assertIn("2 open bookings", refused("--minutes", "5", "--why", "timing"))
        self.start("ben", "true")  # the limit is per employee

    def test_longer_than_an_hour_waits_for_the_manager_and_lets_others_pass(self):
        long, a = self.start("ann", "echo long >> log", minutes="61")
        short, b = self.start("ben", "echo short >> log", minutes="60")
        self.assertEqual(short.wait(timeout=30), 0)
        self.assertEqual(self.row(a)["state"], "waiting")
        self.assertEqual(self.tool("ann", "allow", a).returncode, 2)
        self.assertEqual(self.row(a)["allowed"], 0)
        self.assertEqual(self.tool(None, "allow", a).returncode, 0)
        self.assertEqual(long.wait(timeout=30), 0)
        self.assertEqual(self.text("log").split(), ["short", "long"])

    def test_only_the_manager_moves_and_only_owner_or_manager_cancels(self):
        self.marker.write_text("hold\n")
        a = self.start("ann", "echo a >> log")
        b = self.start("ben", "echo b >> log")
        c = self.start("cy", "echo c >> log")
        self.assertEqual(self.tool("cy", "move", c[1]).returncode, 2)
        self.assertEqual(self.tool("cy", "cancel", a[1]).returncode, 2)
        self.assertEqual(self.row(a[1])["state"], "waiting")
        self.configure(manager=json.loads(self.tool_identity("dee"))["id"])
        self.assertEqual(self.tool("dee", "move", c[1]).returncode, 0)                    # c a b
        self.assertEqual(self.tool("dee", "move", b[1], "--before", a[1]).returncode, 0)  # c b a
        self.marker.unlink()
        for process, _ in (a, b, c):
            self.assertEqual(process.wait(timeout=40), 0)
        self.assertEqual(self.text("log").split(), ["c", "b", "a"])

    def tool_identity(self, name):
        db = sqlite3.connect(str(Path(self.session(name)["SYNTHETICS_HOME"]) / "state.sqlite3"))
        try:
            return db.execute("SELECT data FROM identity").fetchone()[0]
        finally:
            db.close()

    def test_cancel_waiting_and_running(self):
        running_one, a = self.start("ann", "sleep 60")
        pid = self.until_command(a)["child_pid"]
        waiting, b = self.start("ann", "echo ran > ran")
        self.assertEqual(self.tool("ann", "cancel", b).returncode, 0)
        self.assertEqual(waiting.wait(timeout=30), 76)
        self.assertEqual(self.tool("ann", "cancel", a).returncode, 0)
        self.assertEqual(running_one.wait(timeout=30), 76)
        self.assertFalse(running(pid))
        self.assertEqual((self.text("ran"), self.lock.exists()), ("", False))
        self.assertEqual({self.row(a)["state"], self.row(b)["state"]}, {"cancelled"})

    def test_a_finished_session_cannot_book(self):
        env = dict(self.session("ann"), SYNTHETICS_SESSION_RUN="run-" + "0" * 32)
        self.homes["ann"] = env
        done = self.tool("ann", "run", "--minutes", "5", "--why", "timing", "--", "true")
        self.assertEqual(done.returncode, 2)
        self.assertIn("not running", done.stdout)
        self.assertEqual(self.rows(), [])

    def test_a_booking_inside_a_booking_is_refused_and_clear_lets_its_own_steps_through(self):
        tool = "%s %s --root mt" % (sys.executable, TOOL)
        process, _ = self.start("ann", "%s run --minutes 1 --why timing -- true; echo $? > nested; "
                                       "%s clear; echo $? > own" % (tool, tool))
        self.assertEqual(process.wait(timeout=40), 0)
        self.assertEqual((self.text("nested"), self.text("own")), ("2\n", "0\n"))

    def test_an_ended_bookings_id_opens_and_closes_nothing(self):
        # What a job sees that a booked command started and that outlived the booking.
        first, a = self.start("ann", "true")
        self.assertEqual(first.wait(timeout=30), 0)
        second, b = self.start("ben", "sleep 60")
        self.until_command(b)
        self.assertEqual(self.tool(None, "clear", booking=a).returncode, 1)
        self.assertEqual(self.tool(None, "clear", booking=b).returncode, 0)
        self.assertEqual(self.tool("ben", "cancel", b).returncode, 0)
        self.assertEqual(second.wait(timeout=30), 76)
        done = self.tool("ann", "run", "--minutes", "1", "--why", "timing", "--", "true", booking=a)
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_clear_for_unbooked_work(self):
        self.assertEqual(self.tool(None, "clear").returncode, 0)
        process, booking = self.start("ann", "sleep 1.5")
        self.until_command(booking)
        self.assertEqual(self.tool(None, "clear").returncode, 1)
        self.assertEqual(self.tool(None, "clear", "--wait").returncode, 0)
        self.assertEqual(self.row(booking)["state"], "done")
        self.marker.write_text("up\n")
        self.assertEqual(self.tool(None, "clear").returncode, 1)

    def waiting(self, name, minutes=5):
        """A booking of this process that nobody starts: the moment between two bookings, held still."""
        return self.line.book({"id": "employee-" + name, "name": name, "owner": False}, minutes, "timing", "x")["id"]

    def test_clear_says_busy_while_a_booking_that_may_start_is_waiting(self):
        a = self.waiting("ann")
        done = self.tool(None, "clear")
        self.assertEqual((done.returncode, a in done.stdout), (1, True), done.stdout)
        self.assertEqual(self.tool(None, "cancel", a).returncode, 0)
        self.assertEqual(self.tool(None, "clear").returncode, 0)
        b = self.waiting("ben", 61)  # can't start before the manager's OK, which may take hours
        self.assertEqual(self.tool(None, "clear").returncode, 0)
        self.assertEqual(self.tool(None, "allow", b).returncode, 0)
        self.assertEqual(self.tool(None, "clear").returncode, 1)

    def test_clear_counts_a_kept_place_only_until_its_time_is_over(self):
        a = self.waiting("ann")
        until = time.time() + 3
        with self.line.open() as db:
            db.execute("UPDATE bookings SET runner_pid=NULL, hold_until=? WHERE id=?", (until, a))
        self.assertEqual(self.tool(None, "clear", "--wait").returncode, 0)
        self.assertGreaterEqual(time.time(), until)
        self.assertEqual(self.row(a)["state"], "waiting")  # nobody skipped it; its time alone decided

    def test_setup_never_replaces_an_existing_line(self):
        with self.assertRaisesRegex(machine.MachineError, "already set up"):
            machine.Line.create(self.dir / "mt", self.dir / "lock.sh", self.marker, "employee-other")
        self.assertEqual(machine.Line(self.dir / "mt").settings["manager"], "employee-boss")
        self.assertEqual(sorted(os.listdir(str(self.dir / "mt"))), ["bookings.sqlite3"])
        self.assertEqual((self.dir / "mt" / "bookings.sqlite3").stat().st_mode & 0o777, 0o600)


class Stopping(Base):
    def test_the_limit_stops_the_whole_group_even_when_it_ignores_term(self):
        row = self.line.book({"id": "employee-ann", "name": "ann", "owner": False}, 1, "timing", "x")
        with self.line.open() as db:
            self.assertEqual(self.line.try_start(db, row["id"]), (True, ""))
        self.assertTrue(self.lock.exists())
        row["minutes"] = 0.03
        inner = self.dir / "inner"
        script = ("cd %s; trap '' TERM; (trap '' TERM; for i in 1 2 3 4 5 6 7 8 9; do sleep 1; done) & "
                  "echo $! > inner; wait" % self.dir)
        self.assertEqual(machine.Runner(self.line, row, ["/bin/sh", "-c", script]).turn(), 124)
        self.assertFalse(running(int(inner.read_text())))
        self.assertEqual(self.row(row["id"])["state"], "limit")
        self.assertFalse(self.lock.exists())

    def test_a_screen_booking_stopped_or_cancelled_at_its_turn_never_starts_its_command(self):
        for how, code in (("stopped", 143), ("cancelled", 76)):
            row = self.line.book({"id": "employee-ann", "name": "ann", "owner": False}, 1, "screen", "x")
            with self.line.open() as db:
                self.assertEqual(self.line.try_start(db, row["id"]), (True, ""))
                if how == "cancelled":
                    db.execute("UPDATE bookings SET cancel='ann' WHERE id=?", (row["id"],))
            runner = machine.Runner(self.line, row, ["/bin/sh", "-c", "echo ran > %s/ran" % self.dir])
            runner.stopping = how == "stopped"
            self.assertEqual((runner.turn(), self.row(row["id"])["state"], self.text("ran")), (code, how, ""))
            self.assertFalse(self.lock.exists())

    def test_processes_left_by_a_finished_command_are_stopped(self):
        process, booking = self.start("ann", "sleep 60 & echo $! > inner; exit 3")
        self.assertEqual(process.wait(timeout=30), 3)
        self.assertFalse(running(int(self.text("inner"))))
        self.assertIn("were stopped", self.row(booking)["detail"])

    def test_term_while_running_stops_the_command_and_frees_the_lock(self):
        process, booking = self.start("ann", "sleep 60", "--quiet-marker")
        pid = self.until_command(booking)["child_pid"]
        process.terminate()
        self.assertEqual(process.wait(timeout=9), 143)
        self.assertFalse(running(pid))
        self.assertEqual((self.lock.exists(), self.marker.exists()), (False, False))
        self.assertEqual(self.row(booking)["state"], "stopped")

    def test_term_while_waiting_keeps_the_place_for_a_rejoin(self):
        self.marker.write_text("hold\n")
        first, a = self.start("ann", "echo old >> log")
        second, b = self.start("ben", "echo b >> log")
        first.terminate()
        self.assertEqual(first.wait(timeout=30), 75)
        self.marker.unlink()
        time.sleep(1)
        self.assertEqual(self.row(b)["state"], "waiting")  # ben doesn't pass a kept place
        self.assertEqual(self.tool("ben", "run", "--rejoin", a, "--", "true").returncode, 2)
        again, _ = self.start("ann", "echo a >> log", "--rejoin", a, minutes=None)
        self.assertEqual((again.wait(timeout=30), second.wait(timeout=30)), (0, 0))
        self.assertEqual(self.text("log").split(), ["a", "b"])

    def test_a_kept_place_nobody_takes_is_skipped(self):
        self.configure(left_hold=1)
        self.marker.write_text("hold\n")
        first, a = self.start("ann", "echo a >> log")
        second, b = self.start("ben", "echo b >> log")
        first.terminate()
        self.assertEqual(first.wait(timeout=30), 75)
        time.sleep(1.5)
        self.assertEqual(self.row(a)["state"], "waiting")  # it isn't its turn while the marker is up
        self.marker.unlink()
        self.assertEqual(second.wait(timeout=30), 0)
        self.assertEqual((self.row(a)["state"], self.text("log")), ("skipped", "b\n"))

    def test_a_place_whose_owner_never_comes_is_skipped_and_the_next_one_starts_by_itself(self):
        self.configure(left_hold=3)
        place, a = self.start("ann", None)
        self.assertEqual(place.wait(timeout=30), 0)
        until = self.row(a)["hold_until"]
        other, b = self.start("ben", "echo ben >> log")
        self.assertEqual(other.wait(timeout=30), 0)
        self.assertGreaterEqual(self.row(b)["started_at"], until)
        self.assertEqual((self.row(a)["state"], self.text("log")), ("skipped", "ben\n"))
        late = self.tool("ann", "run", "--rejoin", a, "--", "/bin/sh", "-c", "echo ann >> log")
        self.assertEqual((late.returncode, "already skipped" in late.stdout), (2, True), late.stdout)
        self.assertEqual(self.text("log"), "ben\n")

    def test_a_place_waits_for_the_running_booking_and_for_the_managers_ok(self):
        first, a = self.start("ann", "sleep 60")
        self.until_command(a)
        place, b = self.start("ben", None, minutes="61")
        time.sleep(1)
        self.assertEqual((place.poll(), self.row(b)["runner_pid"]), (None, place.pid))
        self.assertEqual(self.tool("ann", "cancel", a).returncode, 0)
        self.assertEqual(first.wait(timeout=30), 76)
        time.sleep(1)
        self.assertEqual((place.poll(), self.row(b)["runner_pid"]), (None, place.pid))
        self.assertEqual(self.tool(None, "allow", b).returncode, 0)
        self.assertEqual(place.wait(timeout=30), 0)


class Crashes(Base):
    def test_after_a_dead_runner_the_next_one_stops_its_command_and_goes_on(self):
        first, a = self.start("ann", "sleep 60", "--quiet-marker")
        pid = self.until_command(a)["child_pid"]
        self.crash(first)
        self.assertTrue(running(pid))
        second, b = self.start("ben", "test ! -e QUIET && echo b >> log")
        self.assertEqual(second.wait(timeout=40), 0)
        self.assertFalse(running(pid))
        self.assertEqual((self.row(a)["state"], self.text("log")), ("interrupted", "b\n"))

    def test_a_reused_pid_is_never_signalled(self):
        first, a = self.start("ann", "sleep 60")
        pid = self.until_command(a)["child_pid"]
        self.crash(first)
        with self.line.open() as db:
            db.execute("UPDATE bookings SET child_start='Thu Jan 1 00:00:00 2026' WHERE id=?", (a,))
        self.line.settle()
        self.assertTrue(running(pid))
        self.assertEqual(self.row(a)["state"], "interrupted")
        os.killpg(pid, signal.SIGKILL)

    def test_a_group_without_its_leader_is_left_alone_and_holds_the_line(self):
        first, a = self.start("ann", "sleep 60 & echo $! > inner; wait")
        pid = self.until_command(a)["child_pid"]
        inner = int(wait_for(lambda: self.text("inner").strip()))
        self.crash(first)
        os.kill(pid, signal.SIGKILL)
        self.assertTrue(wait_for(lambda: not running(pid)))
        second, b = self.start("ben", "echo b >> log")
        time.sleep(1)
        self.assertTrue(running(inner))
        self.assertEqual((self.row(a)["state"], self.row(b)["state"]), ("running", "waiting"))
        self.assertIn("not proved ours: %d" % inner, self.tool(None, "list").stdout)
        done = self.tool("ann", "cancel", a)
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertIn("not proved ours: %d" % inner, done.stdout)
        self.assertTrue(running(inner))
        os.kill(inner, signal.SIGKILL)
        self.assertEqual(second.wait(timeout=40), 0)
        self.assertEqual(self.row(a)["state"], "interrupted")

    def test_unknown_process_state_counts_as_alive(self):
        first, a = self.start("ann", "sleep 60")
        pid = self.until_command(a)["child_pid"]
        second, b = self.start("ben", "true")
        with mock.patch.object(machine, "_ps", return_value=None):
            self.line.settle()
            self.assertEqual(self.row(a)["state"], "running")
            self.assertEqual(self.row(b)["runner_pid"], second.pid)  # still counts as being there
            self.assertIsNone(machine.start_time(pid))
            self.assertIsNone(machine.group_members(pid))
        with mock.patch.object(machine, "_ps", return_value=""):
            self.assertIsNone(machine.start_time(pid))
            self.assertIsNone(machine.group_members(pid))
            self.line.settle()
        self.assertTrue(running(pid))
        self.assertEqual(self.row(a)["state"], "running")

    def test_start_times_do_not_depend_on_the_callers_time_zone(self):
        with mock.patch.dict(os.environ, TZ="Asia/Tokyo", LC_ALL="de_DE.UTF-8"):
            there = machine.start_time(os.getpid())
        with mock.patch.dict(os.environ, TZ="America/New_York"):
            self.assertEqual(machine.start_time(os.getpid()), there)

    def test_after_a_restart_nothing_is_signalled_and_the_line_is_kept(self):
        first, a = self.start("ann", "sleep 60")
        pid = self.until_command(a)["child_pid"]
        self.marker.write_text("hold\n")  # ben's job is really still there, and could start once ann's run is settled
        second, b = self.start("ben", "echo b >> log")
        with mock.patch.object(machine, "boot_id", return_value="another-boot"):
            self.line.settle()
        self.assertTrue(running(pid))
        self.assertEqual((self.row(a)["state"], self.row(b)["state"]), ("interrupted", "waiting"))
        self.assertIsNone(self.row(b)["runner_pid"])

    def test_a_dead_waiting_job_keeps_its_place_first(self):
        self.marker.write_text("hold\n")
        first, a = self.start("ann", "echo a >> log")
        second, b = self.start("ben", "echo b >> log")
        self.crash(first)
        self.marker.unlink()
        time.sleep(1.5)
        self.assertEqual((self.row(a)["state"], self.row(b)["state"]), ("waiting", "waiting"))
        self.assertGreater(self.row(a)["hold_until"], time.time() + 500)

    def test_a_lock_taken_just_before_a_crash_is_given_back(self):
        self.marker.write_text("hold\n")
        first, a = self.start("ann", "echo a >> log")
        self.crash(first)
        row = self.row(a)
        self.lock.mkdir()
        (self.lock / "info").write_text("%s %d now\n" % (machine.tag(row), row["runner_pid"]))
        self.line.settle()
        self.assertFalse(self.lock.exists())
        # The same pid under another name isn't ours.
        self.lock.mkdir()
        (self.lock / "info").write_text("kit %d now\n" % row["runner_pid"])
        self.line.settle()
        self.assertTrue(self.line.release(row))
        self.assertTrue(self.lock.exists())

    def test_the_command_does_not_start_when_the_runner_dies_before_recording_it(self):
        runner = machine.Runner(self.line, dict(id="mt-x", minutes=1), ["/bin/sh", "-c", "echo ran > %s/ran" % self.dir])
        with mock.patch.object(machine, "start_time", return_value=""):
            with self.assertRaises(machine.MachineError):
                runner.command()
        runner.child.stdin.close()  # what the system does when a process dies
        self.assertEqual(runner.child.wait(timeout=10), 125)
        self.assertEqual(self.text("ran"), "")


class InAJob(Base):
    def job(self, name, seconds, *args):
        """Run through the real job wrapper. Returns the job's folder."""
        folder = self.dir / ("job-" + name)
        folder.mkdir()
        (folder / "cmd.json").write_text(json.dumps({"argv": [sys.executable, str(TOOL), "--root",
                                                             str(self.dir / "mt")] + list(args),
                                                    "cwd": str(self.dir), "max_seconds": seconds}))
        subprocess.run([sys.executable, "-m", "synthetics.jobrun", str(folder)], check=True, cwd=str(ROOT),
                       env=dict(self.session(name), PYTHONPATH=str(ROOT)))
        return folder

    def test_a_job_that_ends_too_soon_is_refused_at_booking(self):
        folder = self.job("ann", 120, "run", "--minutes", "5", "--why", "timing", "--", "true")
        self.assertTrue(wait_for(lambda: (folder / "exit.json").exists()))
        self.assertIn("--max-seconds 21600", (folder / "log.txt").read_text())
        self.assertEqual(self.rows(), [])

    def test_only_a_timing_booking_needs_room_for_the_calm_wait_in_its_job(self):
        self.configure(calm_wait=300)
        # 1 minute for the run and 1 to spare fit into 200 seconds; 5 more for the calm wait don't.
        for name, why, code, count in (("ann", "timing", 2, 0), ("ben", "screen", 0, 1)):
            folder = self.job(name, 200, "run", "--minutes", "1", "--why", why, "--", "true")
            self.assertTrue(wait_for(lambda: (folder / "exit.json").exists()))
            log = (folder / "log.txt").read_text()
            rc = json.loads((folder / "exit.json").read_text())["rc"]
            self.assertEqual((rc, len(self.rows())), (code, count), log)

    def test_a_job_leaves_the_line_before_its_own_end(self):
        self.marker.write_text("hold\n")
        folder = self.job("ann", 124, "run", "--minutes", "1", "--why", "timing", "--", "true")
        self.assertTrue(wait_for(lambda: (folder / "exit.json").exists()))
        self.assertEqual(json.loads((folder / "exit.json").read_text())["rc"], 75, (folder / "log.txt").read_text())
        self.assertIn("place kept", self.rows()[0]["detail"])

    def warned(self, name, seconds, minutes="1", kind="run"):
        """Book in a job of that length, cancel once it waits, and return the job's log."""
        folder = self.job(name, seconds, kind, "--minutes", minutes, "--why", "timing",
                          *(["--", "true"] if kind == "run" else []))
        log = folder / "log.txt"
        self.assertTrue(wait_for(lambda: log.exists() and "waits for" in log.read_text()), log.read_text())
        booking = next(r["id"] for r in self.rows() if r["owner_name"] == name)
        self.assertEqual(self.row(booking)["state"], "waiting")  # a warning refuses nothing
        self.assertEqual(self.tool(name, "cancel", booking).returncode, 0)
        self.assertTrue(wait_for(lambda: (folder / "exit.json").exists()))
        return booking, log.read_text()

    def test_a_wait_that_may_outlast_the_job_is_warned_about_at_booking(self):
        _, first = self.start("ben", "sleep 60", minutes="10")
        self.until_command(first)
        self.start("cat", "true", minutes="10")
        # 20 minutes of others, then 1 for the run and 1 to spare: 1320 seconds.
        booking, log = self.warned("ann", 1000)
        self.assertIn("WARNING", log)
        self.assertIn("machine cancel %s" % booking, log)
        self.assertIn("--rejoin %s" % booking, log)
        self.assertLess(log.index("WARNING"), log.index("waits for"))
        self.assertNotIn("WARNING", self.warned("dan", 1500)[1])

    def test_the_warning_counts_only_what_can_run_before_it(self):
        self.marker.write_text("hold\n")
        _, first = self.start("ben", "true", minutes="200")  # needs the manager's OK, so others pass it
        self.assertNotIn("WARNING", self.warned("ann", 1500)[1])
        self.start("cat", "true", minutes="30")
        self.assertIn("WARNING", self.warned("dan", 5000, minutes="61")[1])  # its own missing OK hides nothing
        self.assertLess(self.line.expected_start(first), time.time() + 60)  # cat is behind it

    def test_a_place_wakes_its_owner_at_its_turn_and_a_later_session_runs_in_it(self):
        self.marker.write_text("hold\n")
        folder = self.job("ann", 21600, "place", "--minutes", "5", "--why", "timing", "--label", "helper tests")
        log = folder / "log.txt"
        self.assertTrue(wait_for(lambda: self.rows() or (folder / "exit.json").exists()))
        self.assertEqual(len(self.rows()), 1, log.read_text())
        a = self.rows()[0]["id"]
        other, b = self.start("ben", "echo ben >> log")
        self.assertTrue(wait_for(lambda: "waits for" in log.read_text()), log.read_text())
        self.assertFalse((folder / "exit.json").exists())  # not its turn yet
        self.marker.unlink()
        self.assertTrue(wait_for(lambda: (folder / "exit.json").exists()), log.read_text())
        self.assertEqual(json.loads((folder / "exit.json").read_text())["rc"], 0, log.read_text())
        self.assertIn("run --rejoin %s" % a, log.read_text())
        # While the place is kept: the Mac is free, but nobody else gets it.
        time.sleep(1)
        kept = self.row(a)
        self.assertEqual((kept["state"], kept["runner_pid"], self.row(b)["state"]), ("waiting", None, "waiting"))
        self.assertAlmostEqual(kept["hold_until"], time.time() + 900, delta=60)
        self.assertEqual((self.lock.exists(), self.marker.exists()), (False, False))
        done = self.tool("cy", "clear")
        self.assertEqual((done.returncode, a in done.stdout), (1, True), done.stdout)
        # The session that booked has ended; the one the job woke is another run.
        env = self.session("ann")
        with Store(Path(env["SYNTHETICS_HOME"])) as store:
            store.run_finish(env["SYNTHETICS_SESSION_RUN"], "booked")
            self.homes["ann"] = dict(env, SYNTHETICS_SESSION_RUN=store.run_begin()["id"])
        again, _ = self.start("ann", "cat screen.lock/info > held; echo ann >> log; exit 4", "--rejoin", a,
                              minutes=None)
        self.assertEqual((again.wait(timeout=30), other.wait(timeout=30)), (4, 0))
        self.assertEqual(self.text("log").split(), ["ann", "ben"])
        self.assertTrue(self.text("held").startswith("ann.%s " % a))
        row = self.row(a)
        self.assertEqual((row["state"], row["rc"], row["label"]), ("done", 4, "helper tests"))

    def test_a_place_counts_only_its_own_wait_against_the_job(self):
        # 60 minutes don't fit in this job, but they run outside it.
        self.marker.write_text("hold\n")
        folder = self.job("ann", 68, "place", "--minutes", "60", "--why", "timing")
        log = folder / "log.txt"
        self.assertTrue(wait_for(lambda: (folder / "exit.json").exists()))
        self.assertEqual(json.loads((folder / "exit.json").read_text())["rc"], 75, log.read_text())
        self.assertNotIn("WARNING", log.read_text())
        a = self.rows()[0]["id"]
        self.assertIn("place --rejoin %s" % a, log.read_text())
        again, _ = self.start("ann", None, "--rejoin", a, minutes=None)
        self.assertTrue(wait_for(lambda: self.row(a)["runner_pid"] == again.pid))
        self.marker.unlink()
        self.assertEqual(again.wait(timeout=30), 0)

    def test_a_place_is_warned_about_a_wait_that_may_outlast_its_job(self):
        _, first = self.start("ben", "sleep 60", minutes="10")
        self.until_command(first)
        booking, log = self.warned("ann", 500, "60", "place")
        self.assertIn("WARNING", log)
        self.assertIn("place --rejoin %s" % booking, log)
        self.assertNotIn("WARNING", self.warned("dan", 1000, "60", "place")[1])

    def test_the_installed_command_reaches_the_same_line(self):
        env = dict(self.session("ann"), PYTHONPATH=str(ROOT), SYNTHETICS_MACHINE_DIR=str(self.dir / "mt"))
        done = subprocess.run([sys.executable, "-m", "synthetics", "machine", "run", "--minutes", "1", "--why",
                               "screen", "--", "/bin/sh", "-c", "exit 5"], env=env, cwd=str(self.dir),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, timeout=60)
        self.assertEqual(done.returncode, 5, done.stdout)
        self.assertEqual(self.rows()[0]["owner_name"], "ann")


if __name__ == "__main__":
    unittest.main()
