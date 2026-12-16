"""Offline only: replace open itself and exercise both sides of private FIFOs."""
import json
import sys
from pathlib import Path
from unittest import mock

from synthetics import click, glance
from tests.test_click import ClickBase, prepared, FIRED

OPEN = r"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(args[args.index("-a")+1])
def log(value):
    with (root / "events").open("a") as f:
        print(json.dumps(value), file=f)
def answer(command):
    log(command)
    return json.loads((root / ("fire" if "--fire" in command else "read")).read_text())
command = args[args.index("--args")+1:]
if command != ["--session"]:
    log("single")
    Path(args[args.index("-o")+1]).write_text(json.dumps(answer(command)))
    sys.exit()
assert args == ["-n", "-g", "-W", "-a", str(root), "--stdin", args[6],
                "--stdout", args[8], "--stderr", os.devnull, "--args", "--session"]

def stop(reason):
    # Only the test observer sees the marker. No terminal object on stdout.
    with open(args[args.index("--stderr")+1], "w") as err:
        print(reason, file=err)
    log(reason)
    sys.exit(15)


log("session")
with open(args[args.index("--stdin")+1]) as source, open(args[args.index("--stdout")+1], "w") as out:
    for number, line in enumerate(source, 1):
        command = json.loads(line)
        report = answer(command)
        mode = (root / "mode").read_text()
        if any(a in ("--ensure", "--session") or a.endswith("-stdin") for a in command):
            print('{"exit":2}', file=out, flush=True)
            continue
        if mode == "signal":
            stop("signal")
        if mode == "hang":
            import time
            time.sleep(30)
        if mode == "duplicate":
            text = json.dumps(report)
            print(text + "\n" + text, file=out, flush=True)
            continue
        if mode == "keys":
            print('{"exit":6,"exit":0,"pressed":true,"ok":true}', file=out, flush=True)
            continue
        if mode == "cut" and "--fire" in command:
            sys.exit(77)
        if mode == "partial" and "--fire" in command:
            out.write(json.dumps(report))
            sys.exit(77)
        if mode == "read_cut":
            sys.exit(77)
        print(json.dumps(report), file=out, flush=True)
        if mode == "bound" or (mode == "cap" and number == 50):
            stop(mode)
log("eof")
"""


class Session(ClickBase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name)
        opener = self.root / "open"
        opener.write_text("#!" + sys.executable + "\n" + OPEN)
        opener.chmod(0o700)
        self.reader = click.LaunchReader(app=str(self.root), opener=str(opener), timeout=2,
                                         lock=str(self.root / "lock"), processes=lambda: [])
        patch = mock.patch.object(glance, "app_version", return_value=(0, 10, 45))
        self.version = patch.start()
        self.addCleanup(patch.stop)
        (self.root / "read").write_text(json.dumps(prepared()))
        (self.root / "fire").write_text(json.dumps(FIRED))
        (self.root / "mode").write_text("normal")

    def events(self):
        return [json.loads(line) for line in (self.root / "events").read_text().splitlines()]

    def approve(self):
        result = self.ask()
        self.answer(result["question_id"])
        return result["request"]

    def test_ordered_error_then_prepare(self):
        with self.reader.session() as read:
            (self.root / "read").write_text('{"exit":1}')
            self.assertEqual(1, read(glance.arguments("Absent"))["exit"])
            (self.root / "read").write_text(json.dumps(prepared()))
            click.reader = read
            self.assertEqual("asked", self.ask()["state"])
        start, find, prepare, end = self.events()
        self.assertEqual(("session", "eof"), (start, end))
        self.assertIn("--find", find)
        self.assertIn("--prepare", prepare)

    def test_prepare_cut_falls_back(self):
        (self.root / "mode").write_text("read_cut")
        with self.reader.session() as read:
            click.reader = read
            request = self.approve()
            self.assertEqual("done", self.fire(request)["state"])
        self.assertEqual(["session", "single", "single"], [e for e in self.events() if isinstance(e, str)])

    def test_old_version_single(self):
        self.version.return_value = (0, 10, 40)
        with self.reader.session() as read:
            click.reader = read
            self.assertEqual("asked", self.ask()["state"])
        self.assertEqual("single", self.events()[0])

    def interrupted(self, mode):
        (self.root / "mode").write_text(mode)
        request = self.approve()
        with self.reader.session() as read:
            click.reader = read
            self.assertEqual("unknown", self.fire(request)["state"])
            self.assertNotEqual("done", self.fire(request)["state"])
        self.assertEqual(1, sum("--fire" in e for e in self.events()))

    def test_missing_fire(self):
        self.interrupted("cut")

    def test_unterminated_fire_even_if_valid_json(self):
        self.interrupted("partial")

    def test_invalid_fire(self):
        (self.root / "fire").write_text('{"exit":6}')
        self.interrupted("normal")

    def test_pre_spend_only(self):
        request = self.approve()
        with self.reader.session() as read:
            click.reader = read
            report = dict(exit=10, ok=False, reason="user_active", pressed=False)
            (self.root / "fire").write_text(json.dumps(report))
            self.assertEqual("asked", self.fire(request)["state"])
            report.update(exit=6, reason="user_active_after_spend")
            (self.root / "fire").write_text(json.dumps(report))
            self.assertEqual("failed", self.fire(request)["state"])
            self.fire(request)
        self.assertEqual(2, sum("--fire" in e for e in self.events()))

    @mock.patch.object(click, "idle", return_value=600)
    def test_scoped_tools(self, idle):
        from tests.test_zoom_click import native, APP
        click.reader = None
        (self.home / "act-policy.json").unlink()
        (self.home / glance.OPT_IN).write_text('{"enabled": true}')
        (self.root / "read").write_text(json.dumps(native()))
        (self.root / "fire").write_text(json.dumps(native(fired=True)))
        with mock.patch.object(glance, "LaunchReader", side_effect=AssertionError), \
                mock.patch.object(click, "LaunchReader", side_effect=AssertionError):
            with self.reader.session():
                glance.screen_glance(self.bound, find="Mute", app=APP)
                request = self.ask("Mute", app=APP, why="Explicit test task")
                self.assertEqual("done", self.fire(request["request"])["state"])
        start, find, prepare, fire, end = self.events()
        self.assertEqual(("session", "eof"), (start, end))
        self.assertIn("--find", find)
        self.assertIn("--prepare", prepare)
        self.assertIn("--fire", fire)
        self.assertIn("--require-front", fire)
        self.assertIn("--quiet-for", fire)
        self.assertEqual(prepare[prepare.index("--token")+1], fire[fire.index("--token")+1])

    def unlocked(self, *unused):
        import fcntl
        with open(self.reader.lock, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_exception_cleanup(self):
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.reader.session() as read:
                read(glance.arguments("Mute"))
                raise RuntimeError("abort")
        self.unlocked()
        self.assertIsNone(glance.session_reader.get())
        self.assertEqual("eof", self.events()[-1])

    def test_stale_reader(self):
        with self.reader.session() as read:
            pass
        with self.assertRaises(glance.GlanceError):
            read(glance.arguments("Mute"))

    def test_glance_wait_releases(self):
        from tests.test_glance_reason import LIVE
        (self.home / glance.OPT_IN).write_text('{"enabled":true}')
        (self.root / "read").write_text(LIVE)
        with self.reader.session(), mock.patch.object(glance, "sleep", self.unlocked):
            glance.screen_glance(self.bound, find="Mute")
        self.assertEqual(["session", "eof", "single"], [e for e in self.events() if isinstance(e, str)])

    def test_question_releases_even_if_ask_raises(self):
        click.reader = None
        def abort(*args, **kwargs):
            self.unlocked()
            raise RuntimeError("abort")
        with self.reader.session(), mock.patch.object(click.countersign, "ask", abort):
            with self.assertRaisesRegex(RuntimeError, "abort"):
                self.ask()
        self.unlocked()

    def test_prepare_then_single_fire(self):
        click.reader = None
        with self.reader.session():
            result = self.ask()
            self.unlocked()
        self.answer(result["question_id"])
        click.reader = self.reader
        self.assertEqual("done", self.fire(result["request"])["state"])
        start, prepare, end, single, fire = self.events()
        self.assertEqual(("session", "eof", "single"), (start, end, single))
        self.assertEqual(prepare[prepare.index("--token")+1], fire[fire.index("--token")+1])

    def test_copied_context_after_exit(self):
        from contextvars import copy_context
        with self.reader.session() as read:
            inherited = copy_context()
        with self.assertRaises(glance.GlanceError):
            inherited.run(read, glance.arguments("Mute"))

    def test_bound_before_fire(self):
        (self.root / "mode").write_text("bound")
        click.reader = self.reader
        request = self.approve()
        with self.reader.session() as read:
            click.reader = read
            import subprocess
            launch = subprocess.Popen
            def start(*args, **kwargs):
                self.child = launch(*args, **kwargs)
                return self.child
            with mock.patch.object(subprocess, "Popen", start):
                read(glance.arguments("Mute"))
            self.child.wait(timeout=2)  # force the between-command exit
            self.assertEqual("done", self.fire(request)["state"])
        single, prepare, start, find, reason, again, fire = self.events()
        self.assertEqual(("bound", 15), (reason, self.child.returncode))
        self.assertEqual(("single", "session", "single"), (single, start, again))
        self.assertEqual(prepare[prepare.index("--token")+1], fire[fire.index("--token")+1])

    def test_glance_only_old_installation(self):
        self.version.return_value = (0, 10, 15)
        with self.reader.session() as read:
            read(glance.arguments("Mute"))
        self.assertEqual("single", self.events()[0])

    def test_duplicate_lines(self):
        self.interrupted("duplicate")

    def test_duplicate_keys(self):
        self.interrupted("keys")

    def test_hung_fire(self):
        import subprocess
        launch = subprocess.Popen

        def start(*args, **kwargs):
            self.child = launch(*args, **kwargs)
            return self.child

        request = self.approve()
        with self.reader.session() as read, mock.patch.object(subprocess, "Popen", start):
            click.reader = read
            read(glance.arguments("Mute"))
            (self.root / "mode").write_text("hang")
            self.reader.timeout = 0.5
            self.assertEqual("unknown", self.fire(request)["state"])
            self.assertIsNotNone(self.child.poll())
            folder = Path(self.child.args[self.child.args.index("--stdin")+1]).parent
            self.assertFalse(folder.exists())
            self.unlocked()
        self.assertEqual(1, sum("--fire" in e for e in self.events()))

    def test_command_budget_before_fire(self):
        request = self.approve()
        with self.reader.session() as read:
            click.reader = read
            for _ in range(50):
                read(glance.arguments("Mute"))
            self.assertEqual("done", self.fire(request)["state"])
        self.assertEqual(["session", "eof", "single"], [e for e in self.events() if isinstance(e, str)])

    def test_clock_budget_before_fire(self):
        from synthetics import noteling_session
        import time
        for elapsed in ((30,), (24, 48, 72, 96, 120)):
            (self.root / "events").write_text("")
            request = self.approve()
            clock = mock.Mock()
            # A fractional real origin can round elapsed time just below 30 or 120.
            clock.monotonic.return_value = 0.0
            clock.sleep = time.sleep
            with self.reader.session() as read, mock.patch.object(noteling_session, "time", clock):
                click.reader = read
                for seconds in elapsed:
                    read(glance.arguments("Mute"))
                    clock.monotonic.return_value = seconds
                self.assertEqual("done", self.fire(request)["state"])
            self.assertEqual(["session", "eof", "single"], [e for e in self.events() if isinstance(e, str)])
            click.reader = self.fake

    def test_nested_scope_cannot_hide_outer_lock(self):
        with self.reader.session() as read:
            read(glance.arguments("Mute"))
            with self.assertRaises(glance.GlanceError):
                with self.reader.session():
                    pass
            self.assertIs(glance.session_reader.get(), read)
        self.unlocked()

    def test_waiting_on_existing_question_releases(self):
        request = self.ask()["request"]
        with self.reader.session() as read:
            read(glance.arguments("Mute"))
            self.assertEqual("waiting", self.fire(request)["reason"])
            self.unlocked()

    def test_invalid_changed_type(self):
        (self.root / "fire").write_text(json.dumps(dict(FIRED, changed="false")))
        self.interrupted("normal")

    def track_exit(self):
        import subprocess
        launch = subprocess.Popen

        def start(*args, **kwargs):
            self.child = launch(*args, **kwargs)
            return self.child

        return mock.patch.object(subprocess, "Popen", start)

    def test_refusal_only_ends_one_line(self):
        with self.track_exit(), self.reader.session() as read:
            for flag in ("--ensure", "--session", "--text-stdin"):
                self.assertEqual(2, read([flag])["exit"])
            self.assertEqual(prepared(), read(glance.arguments()))
        self.assertEqual(0, self.child.returncode)
        self.assertEqual(["session", ["--ensure"], ["--session"], ["--text-stdin"],
                          ["--read-page", "--json"], "eof"], self.events())

    def test_signal_during_fire(self):
        with self.track_exit():
            self.interrupted("signal")
        self.assertEqual(15, self.child.returncode)
        self.assertEqual(["session", "signal"], [e for e in self.events() if isinstance(e, str)])

    def test_last_receipt_before_cap(self):
        (self.root / "mode").write_text("cap")
        with self.track_exit(), self.reader.session() as read:
            for _ in range(50):
                self.assertEqual(prepared(), read(glance.arguments()))
        self.assertEqual(15, self.child.returncode)
        self.assertEqual(["session"] + [glance.arguments()] * 50 + ["cap"], self.events())
