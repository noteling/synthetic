"""`synthetics desk setup | plan | apply | connect | remove` on throwaway homes. No launchd: the agent here is a stand-in that
starts the same `desk serve` command as a child process, or nothing at all."""
import contextlib
import fcntl
import io
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import (answer_desk as desk, capture, cli, desk_enrollment, desk_setup, roster, service,
                        sharedstatus)
from synthetics.store import SESSION_ENV, Store

REPO = str(Path(__file__).resolve().parents[1])
CODE = re.compile(r"[a-z0-9]{5}(-[a-z0-9]{5}){3}")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Agent:
    """Counts starts and stops; writes no plist."""

    def __init__(self):
        self.running, self.starts, self.deleted = False, 0, 0
        self.logs, self.label, self.path = Path("/logs"), "test", Path("/logs/test.plist")

    def loaded(self):
        return self.running

    def stop(self):
        self.running = False

    def start(self):
        self.running = True
        self.starts += 1

    def delete(self):
        self.stop()
        self.deleted += 1


class RealService(Agent):
    def __init__(self, root):
        super().__init__()
        self.root, self.process, self.errors = root, None, root.parent / "service.log"

    def start(self):
        super().start()
        env = {k: v for k, v in os.environ.items() if k != SESSION_ENV}
        with open(self.errors, "ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "synthetics", "desk", "serve", "--root", str(self.root)], cwd="/",
                env=dict(env, PYTHONPATH=REPO), stdin=subprocess.DEVNULL, stdout=log, stderr=log)

    def stop(self):
        super().stop()
        if self.process:
            self.process.send_signal(signal.SIGTERM)
            self.process.wait(30)
            self.process = None


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "homes"
        self.root.mkdir()
        self.state = self.root / "answer-desk"
        self.app = self.base / "app"
        self.connection = desk_setup.Connection(self.app)
        self.agent = Agent()
        self.port = free_port()
        self.asked = []
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(SESSION_ENV, None)
        self.ada = self.hire("ada", "Ada")
        self.bo = self.hire("bo", "Bo")
        self.answering = patch.object(desk_setup, "answering", side_effect=lambda port: self.agent.running)
        self.answering.start()
        self.addCleanup(self.answering.stop)

    def hire(self, folder, name, owner="sam"):
        home = self.root / folder
        with Store(home) as store:
            store.initialize(name, "engineer")
        capture.write_humans(home, dict(default_human=owner, senders=[owner]))
        return home

    def setup_desk(self, reply="yes", **more):
        out = io.StringIO()

        def ask(prompt):
            self.asked.append(prompt)
            return reply
        more = dict(dict(agent=self.agent, connection=self.connection, port=self.port), **more)
        self.done = desk_setup.setup(self.root, ask=ask, out=out, **more)
        return out.getvalue()

    def remove_desk(self, **more):
        out = io.StringIO()
        desk_setup.remove(self.root, out=out, **dict(dict(agent=self.agent, connection=self.connection), **more))
        return out.getvalue()

    def files(self):
        """Every file with its bytes and mode, without the databases (reading them can touch their side files)."""
        return {str(p.relative_to(self.base)): (p.stat().st_mode, p.read_bytes())
                for p in sorted(self.base.rglob("*"))
                if p.is_file() and not p.is_symlink() and "sqlite3" not in p.name and not p.name.endswith("lock")}

    def refused(self, words, call=None, **more):
        before = self.files()
        with self.assertRaisesRegex(desk_setup.SetupError, words):
            (call or self.setup_desk)(**more)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.agent.starts, 0)

    def policy(self, home):
        return desk._read_private(home / "desk-chat.json")

    def login(self):
        pin = desk_setup.pin(self.root)
        cookie = desk.redeem(self.root, desk.pair(self.root, human="sam", manifest=pin), manifest=pin, keep=True)
        self.assertTrue(desk.valid_session(self.root, cookie, manifest=pin))
        return cookie


class Setup(Case):
    def test_first_run_takes_the_owner_and_homes_from_disk(self):
        said = self.setup_desk()
        self.assertTrue(self.done)
        self.assertIn("Owner: sam", said)
        self.assertIn("Ada, Bo", said)
        self.assertIn("choose Connect", said)
        before_yes = said.split("Desk is ready")[0]
        self.assertIn("start an employee that has stopped", before_yes)
        self.assertIn("raise an employee's daily limit", before_yes)
        self.assertNotRegex(said, CODE)
        self.assertFalse((self.state / "pairing.json").exists())
        scope = desk_enrollment.load(self.root, desk_setup.pin(self.root))
        self.assertEqual(scope.human, "sam")
        self.assertEqual([m.home for m in scope.members], [self.ada, self.bo])
        for member in scope.members:
            self.assertEqual(self.policy(member.home)["enrollment"]["digest"], member.digest)
        for path in [self.connection.path, self.ada / "desk-chat.json", *self.state.glob("*.json")]:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path)
        self.assertEqual(json.loads(self.connection.path.read_text()),
                         dict(v=1, python=str(Path(sys.executable).absolute()), package=REPO, root=str(self.root),
                              port=self.port))
        self.assertEqual(self.app.stat().st_mode & 0o777, 0o700)

    def approvals(self):
        return [self.policy(home).get("owner_approvals") for home in (self.ada, self.bo)]

    def test_approvals_are_on_until_the_owner_says_off(self):
        said = self.setup_desk()
        self.assertIn("Every approval needs Touch ID or your Mac password", said)
        self.assertRegex(said, r"To leave approvals out: .* setup --approvals off")
        self.assertEqual(self.approvals(), [True, True])
        self.login()
        said = self.setup_desk(approvals=False)
        self.assertIn("Approving in Desk is off", said)
        self.assertIn("choose Connect", said)
        self.assertEqual(self.approvals(), [False, False])
        self.assertIn("up to date", self.setup_desk("no"))  # a plain run keeps his choice
        self.hire("cy", "Cy")
        self.setup_desk()
        self.assertEqual(self.approvals() + [self.policy(self.root / "cy").get("owner_approvals")], [False] * 3)
        self.setup_desk("no", approvals=True)  # he read it and said no
        self.assertEqual(self.approvals(), [False, False])
        self.setup_desk(approvals=True)
        self.assertEqual(self.approvals(), [True, True])

    def test_its_commands_work_when_python3_is_another_python(self):
        other = self.base / "bin" / "python3"  # like Homebrew's: first on the PATH, without Synthetics
        other.parent.mkdir()
        other.write_text("#!/bin/sh\necho No module named synthetics >&2; exit 1\n")
        other.chmod(0o755)
        said = self.setup_desk()
        for printed in (r"To leave approvals out: (.*)", r"To undo this later: (.*)"):
            line = re.search(printed, said).group(1)
            done = subprocess.run(["/bin/sh", "-c", line + " --help"], cwd=REPO, capture_output=True, text=True,
                                  env=dict(os.environ, PATH="%s:/usr/bin:/bin" % other.parent))
            self.assertEqual((line, done.returncode, done.stderr), (line, 0, ""))

    def test_an_older_setup_asks_before_it_turns_approvals_on(self):
        self.setup_desk()
        for home in (self.ada, self.bo):
            old = self.policy(home)
            old.pop("owner_approvals", None)
            desk._write_private(home / "desk-chat.json", old)
        record = desk._read_private(self.state / desk_setup.RECORD)
        record.pop("approvals", None)
        desk._write_private(self.state / desk_setup.RECORD, record)
        asked = len(self.asked)
        said = self.setup_desk("no")
        self.assertIn("approve or decline what an employee asks to do", said)
        self.assertEqual((len(self.asked), self.approvals()), (asked + 1, [None, None]))
        self.setup_desk()
        self.assertEqual(self.approvals(), [True, True])

    def test_says_who_is_missing_until_a_first_start(self):
        with Store(self.ada) as store:
            self.assertTrue(sharedstatus.write(store))
        said = self.setup_desk()
        self.assertIn("Not in Desk until they have started once: Bo\n", said)
        self.assertRegex(said, r"To start one, run .*synthetics --home FOLDER setup .* by itself\.\n")
        with Store(self.bo) as store:
            self.assertTrue(sharedstatus.write(store))
        self.assertNotIn("started once", self.setup_desk())

    def test_no_changes_without_a_yes(self):
        before = self.files()
        for reply in ("", "no", "\n", None):
            self.assertIn("Nothing was changed.", self.setup_desk(reply))
            self.assertFalse(self.done)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.agent.starts, 0)

    def test_second_run_asks_nothing_and_keeps_the_login(self):
        self.setup_desk()
        cookie, before = self.login(), self.files()
        said = self.setup_desk("no", port=None)
        self.assertTrue(self.done)
        self.assertIn("up to date", said)
        self.assertEqual((len(self.asked), self.agent.starts), (1, 2))
        self.assertEqual(self.files(), before)
        self.assertTrue(desk.valid_session(self.root, cookie, manifest=desk_setup.pin(self.root)))

    def test_another_order_of_the_same_people_is_no_change(self):
        self.setup_desk()
        path = self.state / "enrollment.json"
        value = json.loads(path.read_text())
        desk._write_private(path, dict(value, homes=value["homes"][::-1]))
        cookie, before = self.login(), self.files()
        self.assertIn("up to date", self.setup_desk("no"))
        self.assertEqual(self.files(), before)
        self.assertTrue(desk.valid_session(self.root, cookie, manifest=desk_setup.pin(self.root)))
        desk._write_private(path, dict(value, homes=value["homes"][:1]))
        self.assertIn("New: Bo", self.setup_desk())

    def test_people_added_and_gone(self):
        self.setup_desk()
        cookie, key = self.login(), self.policy(self.ada)["enrollment"]
        cy = self.hire("cy", "Cy")
        shutil.rmtree(self.bo)
        said = self.setup_desk()
        self.assertIn("New: Cy", said)
        self.assertIn("No longer in Desk: bo", said)
        self.assertIn("choose Connect in the Desk app again", said)
        pin = desk_setup.pin(self.root)
        self.assertEqual([m.home for m in desk_enrollment.load(self.root, pin).members], [self.ada, cy])
        self.assertEqual(self.policy(self.ada)["enrollment"], key)
        self.assertFalse(desk.valid_session(self.root, cookie, manifest=pin))
        self.assertEqual(len([p for p in self.state.iterdir() if re.fullmatch("[0-9a-f]{32}", p.name)]), 2)

    def test_an_employee_with_another_owner_is_left_out(self):
        self.hire("cy", "Cy", owner="kim")
        self.refused("different owners: kim, sam")
        said = self.setup_desk(human="sam")
        self.assertIn("Left out: cy (its owner is kim)", said)
        self.assertFalse((self.root / "cy" / "desk-chat.json").exists())
        capture.write_humans(self.bo, dict(default_human="kim", senders=["kim"]))
        self.setup_desk()
        self.assertFalse((self.bo / "desk-chat.json").exists())
        self.assertEqual(desk_enrollment.load(self.root, desk_setup.pin(self.root)).human, "sam")

    def left_out(self, folder, why):
        said = self.setup_desk()
        self.assertIn("Left out: %s (%s)" % (folder, why), said)
        self.assertFalse((self.root / folder / "desk-chat.json").exists())
        self.assertEqual([m.home for m in desk_enrollment.load(self.root, desk_setup.pin(self.root)).members],
                         [self.ada])

    def test_a_retired_employee_is_left_out(self):
        with Store(self.bo) as store:
            employee = store.identity()["id"]
        log = self.root / roster.COMPANY / "log.jsonl"
        log.parent.mkdir()
        entries = [dict(kind="person", body=dict(id=employee, kind="employee", name="Bo")),
                   dict(kind="retire", body=dict(id=employee, reason="left"))]
        log.write_text("".join(json.dumps(dict(entry, id="co-%d" % n, seq=n, author="operator:sam", at="2026-12-29"))
                               + "\n" for n, entry in enumerate(entries, 1)))
        self.left_out("bo", "retired")

    def test_a_moved_employee_is_left_out(self):
        (self.bo / "SEALED.json").write_text("{}")
        self.left_out("bo", "moved away")

    def test_an_employee_moved_after_setup_is_taken_out_by_the_next_one(self):
        self.setup_desk()
        (self.bo / "SEALED.json").write_text("{}")
        said = self.setup_desk()
        self.assertIn("No longer in Desk: bo", said)
        self.assertIn("Left out: bo (moved away)", said)
        self.assertFalse((self.bo / "desk-chat.json").exists())
        self.assertEqual([p.name for p in desk_setup.people(self.root)[0]], ["Ada"])

    def test_a_moved_home_beside_its_new_copy(self):
        shutil.copytree(self.bo, self.root / "bo2")
        with self.assertRaisesRegex(desk_setup.SetupError, "same employee"):
            self.setup_desk()
        (self.bo / "SEALED.json").write_text("{}")
        self.setup_desk()
        self.assertEqual([m.home.name for m in desk_enrollment.load(self.root, desk_setup.pin(self.root)).members],
                         ["ada", "bo2"])

    def test_an_owner_who_may_not_write_to_the_employee_is_left_out(self):
        capture.write_humans(self.bo, dict(default_human="sam", senders=["kim"]))
        self.left_out("bo", "its humans.json doesn't name an owner")

    def test_employees_changed_while_the_owner_was_reading(self):
        def ask(prompt):
            self.hire("cy", "Cy")
            return "yes"
        with self.assertRaisesRegex(desk_setup.SetupError, "changed while you were reading"):
            desk_setup.setup(self.root, agent=self.agent, connection=self.connection, port=self.port, ask=ask,
                             out=io.StringIO())
        self.assertEqual(self.agent.starts, 0)
        self.assertFalse((self.ada / "desk-chat.json").exists())
        self.assertFalse((self.state / "setup.json").exists())

    def test_anything_shown_changed_while_the_owner_was_reading(self):
        """Not only the employees Desk gets: here someone it would have named as left out."""
        def ask(prompt):
            self.hire("cy", "Cy", owner="kim")
            return "yes"
        with self.assertRaisesRegex(desk_setup.SetupError, "changed while you were reading"):
            desk_setup.setup(self.root, human="sam", agent=self.agent, connection=self.connection, port=self.port,
                             ask=ask, out=io.StringIO())
        self.assertEqual(self.agent.starts, 0)

    def test_one_setup_at_a_time(self):
        with open(desk.state_dir(self.root) / "setup.lock", "w") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            self.refused("Another Desk setup is running")
        self.setup_desk()
        with open(self.state / "setup.lock", "w") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            before = self.files()
            with self.assertRaisesRegex(desk_setup.SetupError, "Another Desk setup is running"):
                self.remove_desk()
        self.assertEqual(self.files(), before)
        self.assertTrue(self.agent.running)

    def test_the_yes_must_come_from_a_terminal(self):
        before = self.files()
        with patch.object(sys, "stdin", io.StringIO("yes\n")), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(desk_setup.SetupError, "your own Terminal"):
                desk_setup.setup(self.root, agent=self.agent, connection=self.connection, port=self.port)
        self.assertEqual(self.files(), before)
        self.assertEqual(self.agent.starts, 0)

    def test_the_owner_of_everyone_changed(self):
        self.setup_desk()
        for home in (self.ada, self.bo):
            capture.write_humans(home, dict(default_human="kim", senders=["kim"]))
        self.setup_desk()
        self.assertEqual(desk_enrollment.load(self.root, desk_setup.pin(self.root)).human, "kim")
        self.assertEqual(self.policy(self.ada)["human"], "kim")

    def test_stops_before_changing_anything(self):
        def put(path, text="{}"):
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
            self.addCleanup(lambda: path.unlink(missing_ok=True))
            return path
        for path, words in ((self.ada / "desk-chat.json", "already have Desk settings"),
                            (self.state / "enrollment.json", "another way"),
                            (self.state / "controller.json", "another way"),
                            (self.state / "maintenance", "another way"),
                            (self.state / "sessions.json", "already in use"),
                            (self.state / "pairing.json", "already in use"),
                            (self.state / "setup.json", "can't be read")):
            with self.subTest(path=path.name):
                put(path, "broken" if path.name == "setup.json" else "{}")
                self.refused(words)
                path.unlink()
        with self.subTest("a link"):
            (self.ada / "desk-chat.json").symlink_to("missing")
            self.refused("already have Desk settings")
            (self.ada / "desk-chat.json").unlink()
        with self.subTest("the same employee twice"):
            shutil.copytree(self.ada, self.root / "copy")
            self.refused("same employee: ada, copy")
            shutil.rmtree(self.root / "copy")
        with self.subTest("busy port"), socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", self.port))
            sock.listen()
            self.refused("Port %d is in use" % self.port)
        with self.subTest("the app belongs to another folder"):
            self.connection.write(self.base / "other", 1)
            self.refused("already set up for the employees in .*other")
            put(self.connection.path, "broken")
            self.refused("can't be read")
            self.connection.path.unlink()
        with self.subTest("an employee session"):
            os.environ[SESSION_ENV] = "run-1"
            self.refused("refused inside an employee session")

    def test_settings_replaced_later_are_never_overwritten_or_deleted(self):
        self.setup_desk()
        path = self.ada / "desk-chat.json"
        path.write_text('{"mine": true}')
        with self.assertRaisesRegex(desk_setup.SetupError, "didn't make: Ada"):
            self.setup_desk()
        self.assertEqual(path.read_text(), '{"mine": true}')
        self.remove_desk()
        self.assertEqual(path.read_text(), '{"mine": true}')
        self.assertFalse((self.bo / "desk-chat.json").exists())

    def test_the_app_is_told_only_once_the_service_answers(self):
        with patch.object(desk_setup, "answering", return_value=False), patch.object(desk_setup, "START_WAIT", .1):
            with self.assertRaisesRegex(desk_setup.SetupError, "didn't start"):
                self.setup_desk()
        self.assertFalse(self.connection.path.exists())
        self.assertFalse(self.agent.running)
        self.assertIn("up to date", self.setup_desk("no"))
        self.assertTrue(self.connection.path.exists())

    def test_cut_anywhere_then_run_again(self):
        """Fail at every write and delete in turn: the service must refuse while it is half done, and one more run,
        or a remove, must finish the job."""
        clean = self.files()
        names = ("_write_text", "_take_back", "_drop_keys", "_end_logins")

        class Cut(Exception):
            pass
        for finish in (self.setup_desk, self.remove_desk):
            at, cuts = 0, 0
            while True:
                at += 1
                count = [0]

                def counted(real):
                    def call(*args, **kwargs):
                        count[0] += 1
                        if count[0] == at:
                            raise Cut
                        return real(*args, **kwargs)
                    return call
                with contextlib.ExitStack() as stack:
                    for name in names:
                        stack.enter_context(patch.object(desk_setup, name, counted(getattr(desk_setup, name))))
                    stack.enter_context(patch.object(desk, "_write_private", counted(desk._write_private)))
                    try:
                        self.setup_desk()
                        cut = False
                    except Cut:
                        cut = True
                if cut:
                    cuts += 1
                    if (self.state / "enrollment.json").exists() and (self.state / "maintenance").exists():
                        with self.assertRaises(ValueError):
                            desk_enrollment.load(self.root, desk_setup.pin(self.root))
                if cut and finish == self.remove_desk and not (self.state / "setup.json").exists():
                    with self.assertRaisesRegex(desk_setup.SetupError, "wasn't set up"):
                        finish()
                else:
                    finish()
                    if finish == self.setup_desk:
                        desk_enrollment.load(self.root, desk_setup.pin(self.root))
                        self.remove_desk()
                self.assertEqual(self.files(), clean, "cut %d, then %s" % (at, finish.__name__))
                if not cut:
                    break
            self.assertGreater(cuts, 8)

    def test_a_cut_update_keeps_the_service_refusing(self):
        """The first setup's files are valid, so only the marker stops the service from using a half-updated mix."""
        self.setup_desk()
        self.hire("cy", "Cy")
        for step in ("_end_logins", "_drop_keys"):
            with self.subTest(step), patch.object(desk_setup, step, side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    self.setup_desk()
                with self.assertRaises(ValueError):
                    desk_enrollment.load(self.root, desk_setup.pin(self.root))
        self.setup_desk()
        self.assertEqual(len(desk_enrollment.load(self.root, desk_setup.pin(self.root)).members), 3)

    def test_settings_of_someone_who_left_after_a_cut_setup_are_taken_back(self):
        """Only the record, written before the first settings file, still names a home the next setup doesn't want."""
        real = desk._write_private

        def cut(path, value):
            if path == self.state / "enrollment.json":
                raise KeyboardInterrupt
            return real(path, value)
        with patch.object(desk, "_write_private", cut), self.assertRaises(KeyboardInterrupt):
            self.setup_desk()
        self.assertTrue(self.policy(self.bo))
        capture.write_humans(self.bo, dict(default_human="kim", senders=["kim"]))
        self.setup_desk(human="sam")
        self.assertFalse((self.bo / "desk-chat.json").exists())
        scope = desk_enrollment.load(self.root, desk_setup.pin(self.root))
        self.assertEqual([m.home for m in scope.members], [self.ada])


class Remove(Case):
    def test_leaves_what_setup_did_not_make(self):
        other = self.ada / "relay-slack.json"
        other.write_text('{"slack": 1}')
        before = self.files()
        self.setup_desk()
        self.login()
        self.remove_desk()
        self.assertEqual(self.files(), before)
        self.assertEqual((self.agent.running, self.agent.deleted), (False, 1))
        with self.assertRaisesRegex(desk_setup.SetupError, "wasn't set up here"):
            self.remove_desk()

    def test_a_home_was_deleted_and_an_owner_changed(self):
        self.setup_desk()
        shutil.rmtree(self.bo)
        capture.write_humans(self.ada, dict(default_human="kim", senders=["kim"]))
        self.remove_desk()
        self.assertFalse((self.ada / "desk-chat.json").exists())
        self.assertFalse((self.state / "maintenance").exists())
        self.assertFalse(self.connection.path.exists())

    def test_stops_before_its_first_change_without_a_readable_record(self):
        self.setup_desk()
        record = self.state / "setup.json"
        good = record.read_bytes()

        def refused(words):
            before = self.files()
            with self.assertRaisesRegex(desk_setup.SetupError, words):
                self.remove_desk()
            self.assertEqual(self.files(), before)
            self.assertEqual((self.agent.running, self.agent.deleted), (True, 0))
        for text in ("{broken", "{}", "[]", '{"generation": "a"}', '{"generation": "a", "homes": "ada"}',
                     '{"generation": "a", "homes": ["../ada"]}', '{"homes": ["ada"]}',
                     '{"generation": "", "homes": ["ada"]}', '{"generation": 1, "homes": ["ada"]}'):
            with self.subTest(text):
                record.write_text(text)
                refused("can't be read")
        record.unlink()
        with self.subTest("missing, with the employee list"):
            refused("is missing")
        (self.state / "enrollment.json").rename(self.base / "kept")
        (self.state / "maintenance").touch()
        with self.subTest("missing, with the marker"):
            refused("is missing")
        (self.state / "maintenance").unlink()
        (self.base / "kept").rename(self.state / "enrollment.json")
        record.write_bytes(good)
        self.remove_desk()
        self.assertFalse((self.ada / "desk-chat.json").exists())

    def test_a_folder_renamed_since_setup(self):
        before = {name for name in self.files() if "/bo/" not in name}
        self.setup_desk()
        self.bo.rename(self.root / "bob")
        self.remove_desk()
        self.assertFalse((self.root / "bob" / "desk-chat.json").exists())
        self.assertEqual({name for name in self.files() if "/bob/" not in name}, before)
        self.assertIn("Ada, Bo", self.setup_desk())

    def test_the_whole_folder_is_gone(self):
        self.setup_desk()
        shutil.rmtree(self.root)
        self.assertIn("removed", self.remove_desk())
        self.assertFalse(self.connection.path.exists())
        self.assertEqual(self.agent.deleted, 1)

    def test_cut_anywhere_then_run_again(self):
        clean, at = self.files(), 0
        while True:
            at += 1
            self.setup_desk()
            real, count = Path.unlink, [0]

            def unlink(path, *args, **kwargs):
                count[0] += 1
                if count[0] == at:
                    raise KeyboardInterrupt
                return real(path, *args, **kwargs)
            try:
                with patch.object(Path, "unlink", unlink):
                    self.remove_desk()
                break
            except KeyboardInterrupt:
                self.remove_desk()
            self.assertEqual(self.files(), clean, "cut %d" % at)
        self.assertGreater(at, 8)

    def test_keeps_the_apps_file_for_another_folder(self):
        self.setup_desk()
        self.connection.write(self.base / "other", 1)
        self.remove_desk()
        self.assertEqual(self.connection.root(), self.base / "other")

    def test_refused_in_a_session(self):
        self.setup_desk()
        before = self.files()
        os.environ[SESSION_ENV] = "run-1"
        with self.assertRaisesRegex(desk_setup.SetupError, "refused inside an employee session"):
            self.remove_desk()
        self.assertEqual(self.files(), before)
        self.assertTrue(self.agent.running)


class App(Case):
    """`desk plan` and `desk apply`, which the app runs in place of Terminal."""

    def given(self, **more):
        return dict(dict(agent=self.agent, connection=self.connection, port=self.port), **more)

    def plan(self, **more):
        return desk_setup.app_plan(self.root, **self.given(**more))

    def apply(self, wanted, **more):
        return desk_setup.app_apply(self.root, wanted, **self.given(**more))

    def everything(self):
        """Folders and lock files too."""
        return self.files(), sorted(str(p) for p in self.base.rglob("*") if "sqlite3" not in p.name)

    def assert_refused(self, code, call):
        before, starts, running = self.everything(), self.agent.starts, self.agent.running
        with self.assertRaises(desk_setup.SetupError) as caught:
            call()
        self.assertEqual((caught.exception.code, getattr(caught.exception, "unchanged", True)), (code, True))
        self.assertEqual((self.everything(), self.agent.starts, self.agent.running), (before, starts, running))
        return caught.exception

    def test_the_plan_shows_what_it_covers_and_changes_nothing(self):
        self.hire("cy", "Cy", owner="kim")
        before = self.everything()
        plan = self.plan(human="sam")
        self.assertEqual((self.everything(), self.agent.starts), (before, 0))
        self.assertRegex(plan.pop("id"), "^[0-9a-f]{64}$")
        can = plan.pop("can")
        self.assertTrue(any("Touch ID" in text for text in can))
        with Store(self.ada) as ada, Store(self.bo) as bo:
            ids = ada.identity()["id"], bo.identity()["id"]
        self.assertEqual(plan, dict(
            engine=desk_setup.__version__, python=str(Path(sys.executable).absolute()), package=REPO,
            root=str(self.root), port=self.port, human="sam",
            employees=[dict(id=ids[0], name="Ada", home=str(self.ada), new=True),
                       dict(id=ids[1], name="Bo", home=str(self.bo), new=True)],
            left_out=[dict(home=str(self.root / "cy"), why="its owner is kim")], no_longer=[], approvals=True,
            first=True, changes=True, signs_out=False))
        said = " ".join(self.setup_desk("no", human="sam").split())
        for text in can:
            self.assertIn(text, said)
        self.assertFalse(any("Touch ID" in text for text in self.plan(human="sam", approvals=False)["can"]))

    def test_apply_does_the_whole_setup(self):
        with Store(self.ada) as store:
            self.assertTrue(sharedstatus.write(store))
        first = self.plan()
        self.assertEqual(first["id"], self.plan()["id"])
        done = self.apply(first["id"])
        self.assertEqual([(e["name"], e["started"]) for e in done["employees"]], [("Ada", True), ("Bo", False)])
        self.assertEqual((done["root"], done["port"], self.agent.starts), (str(self.root), self.port, 1))
        self.assertEqual(json.loads(self.connection.path.read_text())["port"], self.port)
        cookie = self.login()
        again = self.plan()
        self.assertEqual((again["first"], again["changes"], again["signs_out"]), (False, False, False))
        self.apply(again["id"])
        self.assertTrue(desk.valid_session(self.root, cookie, manifest=desk_setup.pin(self.root)))
        self.hire("cy", "Ada")  # the same name, another folder
        shutil.rmtree(self.bo)
        update = self.plan()
        self.assertEqual([e["new"] for e in update["employees"]], [False, True])
        self.assertEqual((update["no_longer"], update["changes"], update["signs_out"]), (["bo"], True, True))
        self.apply(update["id"])
        self.assertFalse(desk.valid_session(self.root, cookie, manifest=desk_setup.pin(self.root)))
        self.assertEqual(len(desk_enrollment.load(self.root, desk_setup.pin(self.root)).members), 2)

    def rename(self, home, name):
        with contextlib.closing(sqlite3.connect(home / "state.sqlite3")) as db, db:
            (raw,), = db.execute("SELECT data FROM identity")
            db.execute("UPDATE identity SET data=?", (json.dumps(dict(json.loads(raw), name=name)),))

    def changes(self):
        """(name, change) for things that can change after the plan was shown."""
        def humans(**value):
            return lambda: capture.write_humans(self.bo, value)

        def text(path, value):
            return lambda: path.write_text(value)
        record = self.state / "setup.json"
        yield "someone new", lambda: self.hire("cy", "Cy")
        yield "someone new who is left out", lambda: self.hire("cy", "Cy", owner="kim")
        yield "someone gone", lambda: shutil.rmtree(self.bo)
        yield "someone moved away", lambda: (self.bo / "SEALED.json").write_text("{}")
        yield "another name", lambda: self.rename(self.bo, "Bob")
        yield "the launch agent", text(self.agent.path, "another")
        yield "another owner", humans(default_human="kim", senders=["kim"])
        if record.exists():
            value = json.loads(record.read_text())
            yield "approvals switched", text(record, json.dumps(dict(value, approvals=False)))
            yield "our record", text(record, json.dumps(dict(value, more=1)))
            manifest = json.loads((self.state / "enrollment.json").read_text())
            yield "the list of employees", text(self.state / "enrollment.json", json.dumps(dict(manifest, more=1)))
            yield "a cut setup", (self.state / "maintenance").touch
            yield "a key gone", lambda: next(p for p in self.state.iterdir() if len(p.name) == 32).unlink()
            yield "settings of ours edited", lambda: desk._write_private(
                self.ada / "desk-chat.json", dict(self.policy(self.ada), owner_answers=False))
            yield "the app's file", text(self.connection.path, json.dumps(dict(root=str(self.root), port=1)))

    def test_refuses_when_anything_changed_since_the_plan(self):
        kept = self.base.parent / (self.base.name + "-kept")
        self.addCleanup(shutil.rmtree, kept, True)
        agent_file = self.base / "agent.plist"
        self.agent.path = agent_file
        for setup_first in (False, True):
            if setup_first:
                self.setup_desk()
            shutil.copytree(self.base, kept, symlinks=True)
            for at, (name, _) in enumerate(list(self.changes())):
                with self.subTest(name, setup_first=setup_first):
                    shown = self.plan(human="sam")
                    list(self.changes())[at][1]()
                    self.assert_refused("plan_changed", lambda: self.apply(shown["id"], human="sam"))
                    self.apply(self.plan(human="sam")["id"], human="sam")  # a new plan goes through
                shutil.rmtree(self.base)
                shutil.copytree(kept, self.base, symlinks=True)
                self.agent.__init__()
                self.agent.running, self.agent.path = setup_first, agent_file
            shutil.rmtree(kept)

    def test_refuses_other_options_another_id_and_another_engine(self):
        shown = self.plan()["id"]
        for wanted, more in (("", {}), ("0" * 64, {}), (shown, dict(approvals=False)), (shown, dict(port=free_port()))):
            with self.subTest(wanted=wanted[:4], more=more):
                self.assert_refused("plan_changed", lambda: self.apply(wanted, **more))
        for target, name, value in ((desk_setup, "__version__", "9"), (sys, "executable", "/other/python3"),
                                    (desk, "PACKAGE_ROOT", "/other"),
                                    (desk_setup, "abilities", lambda plan: ["more"])):
            with self.subTest(name), patch.object(target, name, value):
                self.assert_refused("plan_changed", lambda: self.apply(shown))
        for name in ("agent", "connection"):  # another place for the same file, with nothing there yet
            other = Agent() if name == "agent" else desk_setup.Connection(self.base / "app2")
            if name == "agent":
                other.path = Path("/logs/other.plist")
            with self.subTest(name):
                self.assert_refused("plan_changed", lambda: self.apply(shown, **{name: other}))
        self.apply(shown)
        self.assert_refused("plan_changed", lambda: self.apply(shown))  # good for one use

    def test_checks_again_once_no_other_setup_can_run(self):
        """A change between the first check and the lock."""
        shown, real = self.plan()["id"], desk_setup._one_at_a_time

        @contextlib.contextmanager
        def slow(root):
            self.hire("cy", "Cy")
            with real(root):
                yield
        with patch.object(desk_setup, "_one_at_a_time", slow), self.assertRaises(desk_setup.SetupError) as caught:
            self.apply(shown)
        self.assertEqual((caught.exception.code, self.agent.starts), ("plan_changed", 0))
        self.assertFalse((self.ada / "desk-chat.json").exists())

    def test_every_refusal_has_its_code(self):
        shown = self.plan()["id"]

        def both(code, **more):
            self.assert_refused(code, lambda: self.plan(**more))
            return self.assert_refused(code, lambda: self.apply(shown, **more))
        with patch.dict(os.environ, {SESSION_ENV: "run-1"}):
            both("in_session")
        both("unknown_owner", human="kim")
        for path in (self.ada / "desk-chat.json", self.state / "enrollment.json", self.state / "sessions.json"):
            path.parent.mkdir(exist_ok=True)
            path.write_text("{}")
            both("other_setup")
            path.unlink()
        (self.state / "setup.json").write_text("broken")
        both("unreadable")
        (self.state / "setup.json").unlink()
        self.connection.write(self.base / "other", 1)
        self.assertEqual(both("other_folder").facts, dict(root=str(self.base / "other")))
        self.connection.path.write_text("broken")
        both("unreadable")
        self.connection.path.unlink()
        shutil.copytree(self.ada, self.root / "copy")
        both("same_employee_twice")
        shutil.rmtree(self.root / "copy")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            both("port_in_use", port=sock.getsockname()[1])
        with open(self.state / "setup.lock", "w") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            self.assert_refused("busy", lambda: self.apply(shown))
        self.hire("cy", "Cy", owner="kim")
        self.assertEqual(both("several_owners").facts, dict(owners=["kim", "sam"]))
        for home in (self.ada, self.bo, self.root / "cy"):
            shutil.rmtree(home)
        both("no_employees")

    def run_main(self, *args, loaded=None):
        """The command line, without a real launchctl."""
        loaded, out = [False] if loaded is None else loaded, io.StringIO()

        def launchctl(*call):
            if call[0] == "print":
                return 0 if loaded[0] else 113
            loaded[0] = call[0] == "bootstrap"
            return 0
        with patch.object(desk_setup.Agent, "_launchctl", staticmethod(launchctl)), contextlib.redirect_stdout(out), \
                patch.object(desk_setup, "answering", side_effect=lambda port: loaded[0]):
            status = cli.main(["desk", *args, "--root", str(self.root), "--port", str(self.port), "--launch-agents",
                               str(self.base / "agents"), "--app-folder", str(self.app)])
        line, = out.getvalue().splitlines()
        return status, json.loads(line)

    @unittest.skipUnless(sys.platform == "darwin", "Desk needs a Mac")
    def test_the_command_line_from_plan_to_done(self):
        status, reply = self.run_main("plan", "--approvals", "off")
        self.assertEqual((status, set(reply), reply["v"], reply["plan"]["approvals"]), (0, {"v", "plan"}, 1, False))
        status, refused = self.run_main("apply", "--plan", reply["plan"]["id"])
        self.assertEqual((status, set(refused)), (1, {"v", "error"}))
        self.assertEqual((refused["error"]["code"], refused["error"]["unchanged"]), ("plan_changed", True))
        status, done = self.run_main("apply", "--approvals", "off", "--plan", reply["plan"]["id"])
        self.assertEqual((status, set(done), done["done"]["port"]), (0, {"v", "done"}, self.port))
        self.assertIs(self.policy(self.ada)["owner_approvals"], False)
        self.assertEqual(len(list((self.base / "agents").glob("*.plist"))), 1)

    @unittest.skipUnless(sys.platform == "darwin", "Desk needs a Mac")
    def test_a_failure_halfway_says_so_and_a_new_plan_finishes(self):
        shown = self.run_main("plan")[1]["plan"]["id"]
        for step, error in (("_write_text", OSError(28, "No space left")), ("_start", OSError(28, "No space left")),
                            ("_start", SystemExit("stopped"))):
            with self.subTest(step, error=error), patch.object(desk_setup, step, side_effect=error):
                status, reply = self.run_main("apply", "--plan", shown)
                self.assertEqual((status, reply["error"]["code"], reply["error"]["unchanged"]), (1, "failed", False))
            shown = self.run_main("plan")[1]["plan"]["id"]
        self.assertEqual(self.run_main("apply", "--plan", shown)[0], 0)
        desk_enrollment.load(self.root, desk_setup.pin(self.root))

    def test_every_failure_is_one_line_of_json(self):
        for error, code in ((SystemExit("Use protected Desk."), "failed"), (ValueError(), "failed"),
                            (desk_setup.SetupError("x", "busy"), "busy")):
            out = io.StringIO()
            with patch.object(sys, "platform", "darwin"):
                self.assertEqual(desk_setup.for_app("plan", unittest.mock.Mock(side_effect=error), out), 1)
            self.assertEqual(json.loads(out.getvalue())["error"]["code"], code)
            self.assertTrue(json.loads(out.getvalue())["error"]["message"])
        out = io.StringIO()
        with patch.object(sys, "platform", "linux"):
            desk_setup.for_app("plan", self.fail, out)
        self.assertEqual(json.loads(out.getvalue())["error"]["code"], "not_mac")

    def test_as_the_app_runs_it(self):
        def run(*args, **env):
            base = {k: v for k, v in os.environ.items() if k != SESSION_ENV}
            return subprocess.run([sys.executable, "-m", "synthetics", "desk", *args, "--root", str(self.root)],
                                  cwd="/", env=dict(base, PYTHONPATH=REPO, **env), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        before = self.everything()
        for args in (["plan"], ["apply", "--plan", "0" * 64]):
            run_it = run(*args, **{SESSION_ENV: "run-1"})
            error = json.loads(run_it.stdout)["error"]
            self.assertEqual((run_it.returncode, error["unchanged"]), (1, True))
            self.assertEqual(error["code"], "in_session" if sys.platform == "darwin" else "not_mac")
        old = run("no-such-command")  # how a Synthetics without these commands answers
        self.assertEqual((old.returncode, old.stdout), (2, b""))
        self.assertEqual(self.everything(), before)


class Connect(Case):
    """The command the app runs, as a real child process."""

    def setUp(self):
        super().setUp()
        self.answering.stop()  # the real service answers here
        self.agent = RealService(self.root)
        self.addCleanup(self.agent.stop)
        self.setup_desk()
        self.pairing = self.state / "pairing.json"

    def run_connect(self, stdout=subprocess.PIPE, **env):
        base = {k: v for k, v in os.environ.items() if k != SESSION_ENV}
        return subprocess.run([sys.executable, "-m", "synthetics", "desk", "connect", "--root", str(self.root)],
                              cwd="/", env=dict(base, PYTHONPATH=REPO, **env), stdin=subprocess.DEVNULL,
                              stdout=stdout, stderr=subprocess.PIPE, timeout=60)

    def assert_no_code(self, run):
        self.assertNotEqual(run.returncode, 0)
        self.assertFalse(run.stdout)
        self.assertNotRegex(run.stderr.decode(), CODE)
        self.assertFalse(self.pairing.exists())

    def post(self, code):
        import http.client
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.addCleanup(connection.close)
        connection.request("POST", "/pair", "code=%s&keep=1" % code,
                           {"Origin": "http://127.0.0.1:%d" % self.port,
                            "Content-Type": "application/x-www-form-urlencoded"})
        reply = connection.getresponse()
        reply.read()
        return reply

    def test_one_code_one_login_and_no_trace(self):
        before = time.time()
        run = self.run_connect()
        self.assertEqual((run.returncode, run.stderr), (0, b""))
        line = json.loads(run.stdout)
        self.assertEqual((set(line), line["v"], line["port"]), ({"v", "port", "code"}, 1, self.port))
        self.assertRegex(line["code"], "^%s$" % CODE.pattern)
        self.assertLessEqual(json.loads(self.pairing.read_text())["expires"], time.time() + 30)
        self.assertGreater(json.loads(self.pairing.read_text())["expires"], before + 25)
        self.assertEqual(self.post(line["code"]).status, 303)
        self.assertEqual(self.post(line["code"]).status, 401)
        for path in [p for p in self.base.rglob("*") if p.is_file()]:
            self.assertNotIn(line["code"].encode(), path.read_bytes(), path)

    def test_expires_after_thirty_seconds_and_a_typed_code_after_five_minutes(self):
        pin = desk_setup.pin(self.root)
        code = json.loads(self.run_connect().stdout)["code"]
        self.assertIsNone(desk.redeem(self.root, code, time.time() + 31, manifest=pin))
        code = desk.pair(self.root, 0, human="sam", manifest=pin)
        self.assertTrue(desk.redeem(self.root, code, 299, manifest=pin))

    def test_only_a_pipe_gets_the_code(self):
        with open(self.base / "out", "wb") as out:
            self.assert_no_code(self.run_connect(out))
        self.assertEqual((self.base / "out").read_bytes(), b"")
        main, terminal = os.openpty()
        try:
            self.assert_no_code(self.run_connect(terminal))
        finally:
            os.close(main)
            os.close(terminal)

    def test_refused_in_a_session_and_during_setup_and_without_the_service(self):
        run = self.run_connect(**{SESSION_ENV: "run-1"})
        self.assert_no_code(run)
        self.assertIn(b"refused inside an employee session", run.stderr)
        marker = self.state / "maintenance"
        marker.touch()
        self.assert_no_code(self.run_connect())
        marker.unlink()
        self.agent.stop()
        self.assert_no_code(self.run_connect())

    def test_an_owner_change_stops_connect(self):
        capture.write_humans(self.ada, dict(default_human="kim", senders=["kim"]))
        self.assert_no_code(self.run_connect())

    def test_the_log_names_an_employee_missing_from_the_people_list(self):
        import http.client
        for home in (self.ada, self.bo):
            with Store(home) as store:
                sharedstatus.write(store)
        cookie = self.post(json.loads(self.run_connect().stdout)["code"]).getheader("Set-Cookie").split(";")[0]

        def names():
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
            self.addCleanup(connection.close)
            connection.request("GET", "/api/v1/chat/employees", headers={"Cookie": cookie})
            reply = connection.getresponse()
            return reply.status, [row["name"] for row in json.loads(reply.read()).get("rows", [])]
        self.assertEqual(names()[0], 200)
        self.assertEqual(self.agent.errors.read_bytes(), b"")
        (self.bo / "SEALED.json").write_text("{}")
        for _ in range(3):
            self.assertEqual(names(), (200, ["Ada"]))
        self.assertRegex(self.agent.errors.read_text(),
                         r"\A\d{4}-\d\d-\d\dT[\d:]{8}Z bo is left out of the people list: sealed\n\Z")

    def test_trouble_is_logged_again_after_an_hour(self):
        read, write = os.pipe()
        self.addCleanup(os.close, read)
        report = desk_setup._trouble(write)
        with patch.object(desk_setup.time, "monotonic") as now:
            for now.return_value, home, code in ((5, "bo", "sealed"), (6, "bo", "sealed"), (7, "ada", "no_response"),
                                                 (3604, "bo", "sealed"), (3606, "bo", "sealed")):
                report(home, code)
            os.close(write)
            report("cy", "sealed")  # a log that can't be written is no reason to fail the request
        self.assertEqual([line.split(" ", 1)[1] for line in os.read(read, 4096).decode().splitlines()],
                         ["bo is left out of the people list: sealed",
                          "ada is unavailable in the people list: no_response",
                          "bo is left out of the people list: sealed"])

    def test_stops_cleanly_and_logs_nothing(self):
        process = self.agent.process
        self.remove_desk()
        self.assertEqual(process.returncode, 0)
        self.assertEqual(self.agent.errors.read_bytes(), b"")


class Login(Case):
    """The launch agent's file and commands, without a real launchctl."""

    def test_file_names_this_python_and_is_deleted_with_the_service(self):
        folder, calls, loaded = self.base / "agents", [], [False]

        def launchctl(*args):
            calls.append(args[0])
            if args[0] == "print":
                return 0 if loaded[0] else 113
            loaded[0] = args[0] == "bootstrap"
            return 0
        with patch.object(desk_setup.Agent, "_launchctl", staticmethod(launchctl)):
            agent = desk_setup.Agent(self.root, folder)
            desk.state_dir(self.root)
            agent.start()
            info = service._managed_plist(agent.path)
            self.assertEqual(info["ProgramArguments"], [str(Path(sys.executable).absolute()), "-m", "synthetics",
                                                        "desk", "serve", "--root", str(self.root)])
            self.assertEqual(info["EnvironmentVariables"]["PYTHONPATH"], REPO)
            self.assertEqual(desk_setup.installed_roots(folder), [self.root])
            agent.delete()
            self.assertEqual((loaded[0], agent.path.exists()), (False, False))
            agent.delete()  # again after a cut run
        self.assertEqual(calls, ["bootstrap", "print", "bootout", "print", "print"])

    def test_which_folder(self):
        home, agents = self.root / "manager", self.base / "agents"
        agents.mkdir()
        self.assertEqual(desk_setup.find_root(None, home, agents, self.connection), self.root)
        self.assertEqual(desk_setup.find_root("/named", home, agents, self.connection), Path("/named"))
        self.connection.write(self.base / "other", 1)
        self.assertEqual(desk_setup.find_root(None, home, agents, self.connection), self.base / "other")


if __name__ == "__main__":
    unittest.main()
