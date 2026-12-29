"""`synthetics desk setup | connect | remove` on throwaway homes. No launchd: the agent here is a stand-in that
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
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import answer_desk as desk, capture, desk_enrollment, desk_setup, roster, service, sharedstatus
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
        self.logs, self.label = Path("/logs"), "test"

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
