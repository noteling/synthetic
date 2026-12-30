"""The running service follows the employees' folder: who appears, who goes, and which logins survive it. Real HTTP and
real homes; no launchd."""
import json
import os
import shutil
import threading
import time
import unittest
from http.client import HTTPConnection
from unittest.mock import patch

from synthetics import answer_desk as desk, desk_enrollment, desk_follow, desk_setup, roster, sharedstatus
from synthetics.store import SEALED_FILE, Store
from tests.test_desk_setup import Case


class Follow(Case):
    def setUp(self):
        super().setUp()
        for home in (self.ada, self.bo):
            self.begin(home)
        self.setup_desk()
        self.said = []
        fast = patch.object(desk_follow, "EVERY", .05)
        fast.start()
        self.addCleanup(fast.stop)

    def begin(self, home):
        with Store(home) as store:
            self.assertTrue(sharedstatus.write(store))
            return store.identity()["id"]

    def new(self, folder="cy", name="Cy", **more):
        home = self.hire(folder, name, **more)
        return home, self.begin(home)

    def serve(self):
        ready, servers = threading.Event(), []

        def up(server):
            servers.append(server)
            ready.set()
        self.follower = desk_follow.Follower(self.root, lambda *said: self.said.append(said))
        thread = threading.Thread(target=desk.serve, args=(self.root, self.state / desk_setup.NO_KEY, self.port),
                                  kwargs=dict(ready=up, manifest=desk_setup.pin(self.root), follow=self.follower.run))
        thread.start()

        def stop():
            if thread.is_alive():
                servers[0].shutdown()
                thread.join()
        self.addCleanup(stop)
        self.assertTrue(ready.wait(10))
        return stop

    def get(self, path, cookie):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request("GET", "/api/v1/" + path, headers={"Cookie": "desk=" + cookie})
            reply = connection.getresponse()
            return reply.status, json.loads(reply.read())
        finally:
            connection.close()

    def names(self, cookie):
        status, page = self.get("chat/employees", cookie)
        self.assertEqual(status, 200)
        return sorted(row["name"] for row in page["rows"])

    def rows(self):
        return desk._read_private(self.state / "enrollment.json")["homes"]

    def listed(self):
        return [row["home"] for row in self.rows()]

    def keys(self):
        return {p.name for p in self.state.iterdir() if len(p.name) == 32}

    def until(self, check, seconds=15):
        deadline = time.monotonic() + seconds
        while not check():
            self.assertLess(time.monotonic(), deadline, "it never happened; said %s" % self.said)
            time.sleep(.02)

    def looks(self, count=4):
        """Let the running service look at the folder this many times."""
        seen, real = [], self.follower.look

        def look():
            seen.append(1)
            return real()
        with patch.object(self.follower, "look", look):
            self.until(lambda: len(seen) > count)

    def test_a_new_employee_appears_and_the_login_stays(self):
        stop = self.serve()
        cookie = self.login()
        self.assertEqual(self.names(cookie), ["Ada", "Bo"])
        before = self.rows()
        home, employee = self.new()
        self.until(lambda: "cy" in self.listed())
        self.assertEqual(self.names(cookie), ["Ada", "Bo", "Cy"])
        self.assertEqual(self.get("chat/%s/timeline" % employee, cookie)[0], 200)
        self.assertEqual(self.rows()[:2], before)  # message IDs hang on the key, so kept rows keep theirs
        self.assertEqual(self.policy(home), dict(self.policy(self.ada), employee=employee,
                                                 enrollment=self.policy(home)["enrollment"]))
        self.assertEqual(desk._read_private(self.state / "setup.json")["homes"], ["ada", "bo", "cy"])
        for path in (home / "desk-chat.json", self.state / self.rows()[2]["slot"], self.state / "enrollment.json"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path)
        self.assertEqual(self.said, [])
        stop()
        self.assertIn("up to date", self.setup_desk("no"))  # setup agrees, so it ends no login either
        self.assertTrue(desk.valid_session(self.root, cookie, manifest=desk_setup.pin(self.root)))

    def test_no_request_fails_while_the_list_changes(self):
        """Three readers without a pause: there is never an idle moment, so new requests have to wait for a while."""
        self.serve()
        for name, value in (("IDLE", .1), ("HOLD", 30)):  # on a Mac this busy one request can take more than 2 seconds
            busy = patch.object(desk_follow, name, value)
            busy.start()
            self.addCleanup(busy.stop)
        cookie, stop, seen = self.login(), threading.Event(), []

        def poll():
            while not stop.is_set():
                seen.append(self.get("chat/employees", cookie)[0])
        polls = [threading.Thread(target=poll) for _ in range(3)]
        for thread in polls:
            thread.start()
        try:
            for name in ("cy", "di", "ed"):
                self.new(name, name.title())
                self.until(lambda: name in self.listed(), 60)
            shutil.rmtree(self.root / "di")
            self.until(lambda: "di" not in self.listed(), 60)
        finally:
            stop.set()
            for thread in polls:
                thread.join()
        self.assertEqual(set(seen), {200})
        self.assertEqual(self.names(cookie), ["Ada", "Bo", "Cy", "Ed"])

    def test_the_approvals_choice_is_followed(self):
        for choice in (True, False):
            with self.subTest(choice=choice):
                self.setup_desk(approvals=choice)
                stop = self.serve()
                self.login()
                home, _ = self.new("n%s" % str(choice).lower())
                self.until(lambda: home.name in self.listed())
                self.assertIs(self.policy(home)["owner_approvals"], choice)
                stop()

    def test_after_an_older_setup_nobody_new_gets_more_than_the_others(self):
        for home, missing in ((self.ada, ["owner_approvals", "owner_answers"]), (self.bo, ["owner_approvals"])):
            desk._write_private(home / "desk-chat.json",
                                {k: v for k, v in self.policy(home).items() if k not in missing})
        record = desk._read_private(self.state / "setup.json")
        del record["approvals"]
        desk._write_private(self.state / "setup.json", record)
        stop = self.serve()
        self.login()
        home, _ = self.new()
        self.until(lambda: "cy" in self.listed())
        policy = self.policy(home)
        self.assertEqual([policy[name] for name in desk_follow.ABILITIES], [True, True, False, False])
        self.assertNotIn("approvals", desk._read_private(self.state / "setup.json"))
        for other in (self.ada, self.bo, home):  # settings that allow it are no choice the owner made
            desk._write_private(other / "desk-chat.json", dict(self.policy(other), owner_approvals=True))
        late, _ = self.new("di", "Di")
        self.until(lambda: "di" in self.listed())
        self.assertIs(self.policy(late)["owner_approvals"], False)
        for other in (self.ada, self.bo, home):
            desk._write_private(other / "desk-chat.json", dict(self.policy(other), owner_approvals=False))
        stop()
        asked = len(self.asked)
        self.assertIn("approve or decline", self.setup_desk("no"))  # the owner is still asked
        self.assertEqual(len(self.asked), asked + 1)

    def test_who_is_never_added(self):
        self.serve()
        cookie = self.login()
        self.new("kim", owner="kim")
        both, _ = self.new("both")
        shutil.copytree(both, self.root / "both2")
        desk_setup.capture.write_humans(self.root / "both2", dict(default_human="kim", senders=["kim"]))
        broken, _ = self.new("broken")
        (broken / "humans.json").write_text("{")
        foreign, _ = self.new("foreign")
        (foreign / "desk-chat.json").write_text("{}")
        sealed, _ = self.new("sealed")
        (sealed / SEALED_FILE).write_text("{}")
        self.hire("notyet", "Notyet")
        shutil.copytree(self.ada, self.root / "copy")
        (self.root / "copy" / "desk-chat.json").unlink()
        twin, _ = self.new("twin")
        shutil.copytree(twin, self.root / "twin2")
        (self.root / "link").symlink_to(self.new("../elsewhere")[0])
        self.new("zed", "Zed")  # none of them holds up the others
        self.until(lambda: "zed" in self.listed())
        self.looks()
        self.assertEqual(self.listed(), ["ada", "bo", "zed"])
        self.assertEqual((foreign / "desk-chat.json").read_text(), "{}")
        self.assertEqual({home: code for home, code in self.said if home},
                         {"both": "same_employee_twice", "foreign": "other_settings", "copy": "same_employee_twice", "twin": "same_employee_twice",
                          "twin2": "same_employee_twice"})
        self.assertEqual(self.names(cookie), ["Ada", "Bo", "Zed"])
        self.begin(self.root / "notyet")
        self.until(lambda: "notyet" in self.listed())

    def test_nobody_is_added_without_a_login(self):
        self.serve()
        self.new()
        self.looks()
        self.assertEqual(self.listed(), ["ada", "bo"])
        cookie = self.login()
        self.until(lambda: "cy" in self.listed())
        desk.revoke(self.root, cookie)  # Disconnect
        self.new("di", "Di")
        self.looks()
        self.assertEqual(self.listed(), ["ada", "bo", "cy"])
        self.assertEqual(self.get("chat/employees", cookie)[0], 401)

    def retire(self, employee):
        """A real company log. Returns its path and its two lines."""
        log = self.root / roster.COMPANY / "log.jsonl"
        log.parent.mkdir(exist_ok=True)
        lines = [json.dumps(dict(id="co-%032x" % n, seq=n, kind=kind, author="operator:x", at="2026-12-30T00:00:00Z",
                                 created_at="2026-12-30T00:00:00Z", source="x", body=dict(body, id=employee))) + "\n"
                 for n, (kind, body) in enumerate((("person", dict(kind="employee", name="Bo")),
                                                   ("retire", dict(reason="left"))), 1)]
        log.write_text("".join(lines))
        return log, lines

    def leave(self, how):
        bo = self.rows()[1]
        if how == "retired":
            self.retire(bo["employee"])
        elif how == "deleted":
            shutil.rmtree(self.bo)
        elif how == "moved, with a link in its place":
            self.bo.rename(self.base / "bo")
            self.bo.symlink_to(self.base / "bo")
        elif how == "only its logs are left":
            shutil.rmtree(self.bo)
            (self.bo / "logs").mkdir(parents=True)
        elif how == "sealed":
            (self.bo / SEALED_FILE).write_text("{}")
        elif how == "another owner":
            desk_setup.capture.write_humans(self.bo, dict(default_human="kim", senders=["kim"]))

    def test_who_leaves_and_the_others_and_the_login_stay(self):
        for how in ("retired", "deleted", "moved, with a link in its place", "only its logs are left", "sealed",
                    "another owner"):
            for connected in (True, False):  # without a login they would keep the owner from connecting
                with self.subTest(how, connected=connected):
                    self.doCleanups()
                    self.setUp()
                    self.serve()
                    cookie = self.login() if connected else None
                    key = self.state / self.rows()[1]["slot"]
                    self.leave(how)
                    self.until(lambda: self.listed() == ["ada"])
                    self.until(lambda: not key.exists())
                    self.assertFalse((self.bo / "desk-chat.json").is_file() and not self.bo.is_symlink())
                    self.assertEqual(self.names(cookie or self.login()), ["Ada"])

    def test_a_damaged_company_log_brings_nobody_back(self):
        """Any line of it that can't be read: nobody comes and nobody goes until it is whole again."""
        self.serve()
        self.login()
        log, (person, retire) = self.retire(self.rows()[1]["employee"])
        self.until(lambda: self.listed() == ["ada"])
        self.new()
        self.until(lambda: self.listed() == ["ada", "cy"])
        good = (person + retire).encode()
        for name, raw in (("half a line", good + b'{"seq":3,"ki'), ("not UTF-8", good + b"\xff\xfe\n"),
                          ("no body", good + b'{"seq":3,"kind":"person","id":"co-3"}\n'),
                          ("the line itself", good.replace(b'"retire"', b'"retire'))):
            with self.subTest(name):
                self.said.clear()
                log.write_bytes(raw)
                self.until(lambda: self.said.count((None, "DamagedCompanyLog")) > 4)
                self.assertEqual(self.listed(), ["ada", "cy"])
                log.write_bytes(good)
                self.looks()
                self.assertEqual(self.listed(), ["ada", "cy"])

    def test_a_deleted_folder_never_hides_the_others(self):
        cookie = self.login()
        shutil.rmtree(self.bo)
        with patch.object(desk_follow.Follower, "look", return_value=False):  # before the service has looked
            stop = self.serve()  # and it still starts
            self.assertEqual(self.names(cookie), ["Ada"])
            stop()

    def test_trouble_reading_takes_nobody_away(self):
        self.serve()
        cookie = self.login()
        before = self.files()
        text = (self.bo / "humans.json").read_text()
        (self.bo / "humans.json").write_text("{")
        self.looks()
        (self.bo / "humans.json").unlink()
        self.looks()
        (self.bo / "humans.json").write_text(text)
        self.root.chmod(0o300)  # nobody can list it
        self.looks()
        self.root.chmod(0o700)
        self.bo.chmod(0)
        self.addCleanup(self.bo.chmod, 0o700)
        self.new("di", "Di")  # someone else can still come
        self.until(lambda: "di" in self.listed())
        self.looks()
        self.bo.chmod(0o700)
        self.assertEqual(self.names(cookie), ["Ada", "Bo", "Di"])
        before = self.files()
        away = self.base / "bo"
        real, seen = self.follower._wanted, []

        def once(*args):  # gone in one look only
            if not seen:
                self.bo.rename(away)
            try:
                return real(*args)
            finally:
                if not seen:
                    away.rename(self.bo)
                    seen.append(1)
        with patch.object(self.follower, "_wanted", once):
            self.looks()
        log = self.root / roster.COMPANY / "log.jsonl"
        log.parent.mkdir(exist_ok=True)
        log.mkdir()  # can't be read: nobody knows who is retired
        self.new()
        self.looks()
        self.assertEqual(self.listed(), ["ada", "bo", "di"])
        self.assertIn((None, "DamagedCompanyLog"), self.said)
        log.rmdir()
        self.assertEqual({k: v for k, v in self.files().items() if k in before}, before)
        self.assertEqual(self.names(cookie)[:2], ["Ada", "Bo"])

    def test_leaving_takes_two_looks(self):
        self.leave("deleted")
        follower, pin = desk_follow.Follower(self.root), desk_setup.pin(self.root)
        self.assertEqual(follower.change(pin), pin)
        self.assertEqual([follower.look(), follower.look()], [False, True])
        self.assertNotEqual(follower.change(pin), pin)

    def test_the_last_one_stays_on_the_list(self):
        self.serve()
        self.login()
        for home in (self.ada, self.bo):
            shutil.rmtree(home)
        self.looks()
        self.assertEqual(self.listed(), ["ada", "bo"])
        self.assertEqual(self.said, [])

    def test_it_keeps_out_of_other_work(self):
        def held():
            fd = os.open(self.state / "setup.lock", os.O_RDWR | os.O_CREAT, 0o600)
            desk.fcntl.flock(fd, desk.fcntl.LOCK_EX)
            return lambda: os.close(fd)

        def marker():
            (self.state / "maintenance").touch()
            return (self.state / "maintenance").unlink

        def groups():
            (self.state / "groups.json").write_text("{}")
            return (self.state / "groups.json").unlink

        def code():
            desk.pair(self.root, human="sam", manifest=desk_setup.pin(self.root))
            return (self.state / "pairing.json").unlink
        for n, busy in enumerate((held, marker, groups, code)):
            with self.subTest(busy.__name__):
                stop = self.serve()
                self.login()
                done = busy()
                home, _ = self.new("n%d" % n)
                self.looks()
                self.assertNotIn(home.name, self.listed())
                done()
                self.until(lambda: home.name in self.listed())
                stop()

    def test_a_list_someone_else_wrote_ends_the_login(self):
        self.serve()
        cookie = self.login()
        value = desk._read_private(self.state / "enrollment.json")
        value["homes"].reverse()
        desk._write_private(self.state / "enrollment.json", value)
        self.new()
        shutil.rmtree(self.bo)
        self.looks()
        self.assertEqual(self.listed(), ["bo", "ada"])
        self.assertEqual(self.get("chat/employees", cookie)[0], 503)
        self.assertFalse(desk.valid_session(self.root, cookie, manifest=desk_setup.pin(self.root)))

    def test_stopped_at_any_write_the_login_survives(self):
        """Killed before each write in turn; then the service starts again with whatever is on disk."""
        class Killed(BaseException):
            pass
        for at in range(1, 30):
            self.doCleanups()
            self.setUp()
            cookie = self.login()
            self.new()
            shutil.rmtree(self.bo)
            follower, count = desk_follow.Follower(self.root), []
            follower.leaving = {"bo"}

            def step(real):
                def write(*args):
                    count.append(1)
                    if len(count) >= at:  # nothing after the kill runs either
                        raise Killed
                    return real(*args)
                return write
            with patch.object(desk, "_write_private", step(desk._write_private)), \
                    patch.object(desk_setup, "_write_text", step(desk_setup._write_text)), \
                    patch.object(desk_setup, "_drop_keys", step(desk_setup._drop_keys)):
                try:
                    follower.change(desk_setup.pin(self.root))
                except Killed:
                    pass
            with self.subTest(at=at):
                stop = self.serve()
                self.until(lambda: self.listed() == ["ada", "cy"])
                self.assertEqual(self.names(cookie), ["Ada", "Cy"])
                self.until(lambda: self.keys() == {row["slot"] for row in self.rows()})
                self.until(lambda: desk._read_private(self.state / "setup.json")["homes"] == ["ada", "cy"])
                self.until(lambda: "next" not in (self.state / "sessions.json").read_text())
                stop()
            if len(count) < at:
                self.assertGreater(at, 7)
                return
        self.fail("it never ran to its end")

    def test_a_login_that_names_two_lists_is_settled_after_a_restart(self):
        cookie = self.login()
        self.new()
        follower = desk_follow.Follower(self.root)
        self.assertTrue(follower.look())
        with patch.object(desk, "settle_logins", side_effect=OSError):
            follower.change(desk_setup.pin(self.root))
        self.assertIn("next", (self.state / "sessions.json").read_text())
        self.serve()
        self.until(lambda: "next" not in (self.state / "sessions.json").read_text())
        self.assertEqual(self.names(cookie), ["Ada", "Bo", "Cy"])

    def test_a_failed_write_leaves_the_list_as_it_was(self):
        self.serve()
        cookie = self.login()
        real = desk._write_private

        def full(path, value):
            if path.name == "enrollment.json":
                raise OSError(28, "No space left on device")
            return real(path, value)
        with patch.object(desk, "_write_private", full):
            self.new()
            self.until(lambda: self.said.count((None, "OSError")) > 5)
            self.assertLess(len(self.keys()), 4)  # not one more for each try
            self.assertEqual(self.names(cookie), ["Ada", "Bo"])
        self.until(lambda: "cy" in self.listed())
        self.assertEqual(self.names(cookie), ["Ada", "Bo", "Cy"])
        self.assertEqual(len(self.keys()), 3)

    def test_whatever_fails_after_the_switch_the_new_list_counts(self):
        def late(*args):
            real(*args)
            if args[0].name == "enrollment.json":
                raise RuntimeError
        real = desk._write_private
        self.serve()
        cookie = self.login()
        with patch.object(desk, "_write_private", late):
            self.new()
            self.until(lambda: "cy" in self.listed())
            self.assertEqual(self.names(cookie), ["Ada", "Bo", "Cy"])
        with patch.object(desk, "settle_logins", side_effect=desk.Unavailable):
            self.new("di", "Di")
            self.until(lambda: "di" in self.listed())
            self.assertEqual(self.names(cookie), ["Ada", "Bo", "Cy", "Di"])

    def test_logins_that_cannot_be_read_change_nothing(self):
        self.serve()
        cookie = self.login()
        saved = (self.state / "sessions.json").read_text()
        (self.state / "sessions.json").write_text("{")
        self.new()
        shutil.rmtree(self.bo)
        self.looks()
        self.assertEqual(self.listed(), ["ada", "bo"])
        (self.state / "sessions.json").write_text(saved)
        self.until(lambda: self.listed() == ["ada", "cy"])
        self.assertEqual(self.names(cookie), ["Ada", "Cy"])

    def test_only_logins_of_the_list_move(self):
        self.serve()
        cookie = self.login()
        sessions = desk._read_private(self.state / "sessions.json")
        sessions["sessions"]["f" * 64] = dict(human="sam", manifest="e" * 64, expires=time.time() + 999)
        desk._write_private(self.state / "sessions.json", sessions)
        self.new()
        self.until(lambda: "cy" in self.listed())
        self.assertEqual(self.names(cookie), ["Ada", "Bo", "Cy"])
        after = desk._read_private(self.state / "sessions.json")["sessions"]
        self.assertEqual(after["f" * 64], sessions["sessions"]["f" * 64])
        self.assertEqual({row["manifest"] for row in after.values()}, {"e" * 64, desk_setup.pin(self.root)})

    def test_an_expired_code_is_no_open_code(self):
        self.serve()
        self.login()
        desk.pair(self.root, now=time.time() - 999, human="sam", manifest=desk_setup.pin(self.root))
        self.new()
        self.until(lambda: "cy" in self.listed())

    def test_connect_while_the_list_changes(self):
        self.agent.running = True
        old = desk_setup.pin(self.root)
        value = desk._read_private(self.state / "enrollment.json")
        value["homes"].reverse()
        desk._write_private(self.state / "enrollment.json", value)
        for pins, works in (([old, None, None], True), ([old, old], False)):
            pins = [value or desk_setup.pin(self.root) for value in pins]
            read, write = os.pipe()
            try:
                with patch.object(desk_setup, "pin", side_effect=pins):
                    if works:
                        self.assertTrue(desk_setup.connect(self.root, stdout=write))
                        self.assertRegex(json.loads(os.read(read, 999))["code"], "^[a-z0-9-]{23}$")
                    else:
                        self.assertRaises(SystemExit, desk_setup.connect, self.root, stdout=write)
            finally:
                os.close(read)
                os.close(write)

    def test_a_hanging_home_and_an_app_that_keeps_asking(self):
        """Like the app: the people list and the inbox, each again after a rest as long as its read."""
        real = desk.Scope.read_by

        def hang(scope, deadline, binding, *args):
            if binding.home.name == "bo":
                time.sleep(max(0, deadline - time.monotonic()))
                raise desk.Refused(503, "Chat unavailable.")
            return real(scope, deadline, binding, *args)
        self.serve()
        cookie, stop, seen = self.login(), threading.Event(), []

        def poll(path):
            while not stop.is_set():
                start = time.monotonic()
                seen.append((self.get(path, cookie)[0], time.monotonic() - start))
                stop.wait(seen[-1][1])
        with patch.object(desk, "PEOPLE_LIMIT", 1), patch.object(desk_follow, "HOLD", .2), \
                patch.object(desk.Scope, "read_by", hang):
            polls = [threading.Thread(target=poll, args=(path,)) for path in ("chat/employees", "inbox")]
            for thread in polls:
                thread.start()
            try:
                self.new()
                self.until(lambda: "cy" in self.listed(), 30)
            finally:
                stop.set()
                for thread in polls:
                    thread.join()
        self.assertEqual({status for status, _ in seen}, {200})

    def test_a_moment_without_requests_is_enough(self):
        gate, running, done = desk.Gate(), threading.Event(), threading.Event()

        def request():
            with gate.request():
                running.set()
                done.wait(10)
        first = threading.Thread(target=request)
        first.start()
        running.wait(10)
        got = []

        def change():
            with gate.alone(10, 0) as quiet:
                got.append(quiet)
        waiting = threading.Thread(target=change)
        waiting.start()
        with gate.request():  # it doesn't hold anyone up while it looks out
            self.assertEqual(got, [])
        done.set()
        first.join()
        waiting.join()
        self.assertEqual(got, [True])

    def test_a_slow_request_delays_the_change_and_is_not_cut(self):
        self.serve()
        cookie = self.login()
        started, go, got = threading.Event(), threading.Event(), []
        real = desk.Scope.chat_rows

        def slow(scope, parts):
            started.set()
            go.wait(20)
            return real(scope, parts)
        with patch.object(desk_follow, "IDLE", .1), patch.object(desk_follow, "HOLD", .1), \
                patch.object(desk.Scope, "chat_rows", slow):
            reader = threading.Thread(target=lambda: got.append(self.get("chat/employees", cookie)))
            reader.start()
            self.assertTrue(started.wait(10))
            self.new()
            self.looks()
            self.assertEqual(self.listed(), ["ada", "bo"])
            self.assertEqual(self.get("nothing", cookie)[0], 404)  # others are held up only for HOLD
            go.set()
            reader.join()
        self.assertEqual((got[0][0], len(got[0][1]["rows"])), (200, 2))
        self.until(lambda: "cy" in self.listed())


class Pins(unittest.TestCase):
    def test_a_login_moving_between_lists_is_no_login_without_a_list(self):
        record = dict(manifest="a", next="b")
        self.assertTrue(desk._pinned_to(record, "a") and desk._pinned_to(record, "b"))
        for pinned, manifest in ((record, "c"), (record, None), (dict(manifest="a"), None), (dict(manifest="a"), "b")):
            self.assertFalse(desk._pinned_to(pinned, manifest), (pinned, manifest))


if __name__ == "__main__":
    unittest.main()
