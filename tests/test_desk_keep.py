"""A native Desk session that lasts across app restarts: asked for at pairing, renewed by use, ended by
disconnect, disuse or logout-all."""
import json
import os
import threading
import time
from unittest import mock

from synthetics import answer_desk
from tests.test_enrolled_http import EnrolledHTTP
from tests.test_i25_answer_desk import DeskBase

DAY = 86400


class KeptSession(DeskBase):
    def connect(self, **fields):
        status, headers, _ = self.request("POST", "/pair", dict(code=answer_desk.pair(self.root), **fields))
        self.assertEqual(status, 303)
        value, *attributes = headers["Set-Cookie"].split("; ")
        self.age = next(a for a in attributes if a.startswith("Max-Age="))
        return value[5:]

    def inbox(self, cookie, at=None):
        clock = mock.patch.object(answer_desk.time, "time", return_value=at) if at else mock.MagicMock()
        with clock:
            return self.request("GET", "/api/v1/inbox", cookie=cookie)[0]

    def records(self):
        path = self.root / "answer-desk" / "sessions.json"
        return json.loads(path.read_text())["sessions"] if path.exists() else {}

    def disconnect(self, cookie, **headers):
        return self.request("POST", "/api/v1/disconnect", raw=b"", cookie=cookie, headers=headers)

    def test_next_day_then_disuse(self):
        start = time.time()
        cookie = self.connect(keep="1")
        self.assertEqual(self.age, "Max-Age=%d" % (30 * DAY))
        self.assertEqual(self.inbox(cookie, start + 2 * DAY), 200)
        # Day 31 is past the first end: only the use on day 2 carries it here.
        self.assertEqual(self.inbox(cookie, start + 31 * DAY), 200)
        self.assertEqual(self.inbox(cookie, start + 62 * DAY), 401)

    def test_browser_session_still_ends_after_twelve_hours(self):
        for fields in ({}, {"keep": "0"}):
            start = time.time()
            cookie = self.connect(**fields)
            self.assertEqual(self.age, "Max-Age=43200")
            self.assertEqual(self.inbox(cookie, start + 43100), 200)
            self.assertEqual(self.inbox(cookie, start + 43300), 401)

    def test_polling_does_not_rewrite_the_session_file(self):
        cookie = self.connect(keep="1")
        with mock.patch.object(answer_desk, "_write_private") as write:
            self.assertEqual([self.inbox(cookie) for _ in range(3)], [200] * 3)
        write.assert_not_called()

    def test_failed_renewal_does_not_end_a_valid_session(self):
        start = time.time()
        cookie = self.connect(keep="1")
        with mock.patch.object(answer_desk, "_write_private", side_effect=OSError):
            self.assertEqual(self.inbox(cookie, start + 2 * DAY), 200)
        self.assertEqual(self.inbox(cookie, start + 3 * DAY), 200)

    def test_renewal_changes_only_the_end(self):
        cookie = self.connect(keep="1")
        (before,) = self.records().values()
        answer_desk.renew(self.root, cookie, now=before["expires"] - 1)
        (after,) = self.records().values()
        self.assertEqual(after, dict(before, expires=before["expires"] - 1 + 30 * DAY))

    def test_renewal_cannot_restore_a_session_logged_out_meanwhile(self):
        cookie = self.connect(keep="1")
        read, done = answer_desk._sessions, threading.Event()

        def sessions(root, now):
            found = read(root, now)
            if not done.is_set():  # logout-all lands between the first look and the lock
                done.set()
                answer_desk.logout_all(root)
            return found
        with mock.patch.object(answer_desk, "_sessions", side_effect=sessions):
            answer_desk.renew(self.root, cookie, now=time.time() + 2 * DAY)
        self.assertTrue(done.is_set())
        self.assertEqual(self.records(), {})
        self.assertEqual(self.inbox(cookie), 401)

    def test_logout_all_ends_a_kept_session(self):
        cookie = self.connect(keep="1")
        answer_desk.logout_all(self.root)
        self.assertEqual(self.inbox(cookie), 401)

    def test_disconnect_ends_only_this_session(self):
        cookie, other = self.connect(keep="1"), self.connect(keep="1")
        status, _, text = self.disconnect(cookie)
        self.assertEqual((status, json.loads(text)), (200, {"receipt": "disconnected"}))
        self.assertEqual((self.inbox(cookie), self.inbox(other)), (401, 200))
        self.assertEqual(self.disconnect(cookie)[0], 401)

    def test_disconnect_needs_this_origin_and_no_body(self):
        cookie = self.connect(keep="1")
        for headers in ({"Origin": None}, {"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.disconnect(cookie, **headers)[0], 403)
        self.assertEqual(self.request("POST", "/api/v1/disconnect", raw=b"x", cookie=cookie)[0], 400)
        self.assertEqual(self.request("GET", "/api/v1/disconnect", cookie=cookie)[0], 404)
        self.assertEqual(self.inbox(cookie), 200)

    def test_cookie_is_never_on_disk(self):
        cookie = self.connect(keep="1")
        self.inbox(cookie, time.time() + 2 * DAY)
        for path in (self.root / "answer-desk").iterdir():
            self.assertNotIn(cookie, path.read_text())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_disconnect_never_claims_what_it_could_not_do(self):
        cookie = self.connect(keep="1")
        path = self.root / "answer-desk" / "sessions.json"
        read, seen = answer_desk._sessions, []

        def sessions(root, now):
            seen.append(1)
            if len(seen) == 3:  # after the session check and renewal: revoke's own read
                raise answer_desk.Unavailable
            return read(root, now)
        before = path.read_bytes()
        with mock.patch.object(answer_desk, "_sessions", side_effect=sessions):
            status, _, text = self.disconnect(cookie)
        self.assertEqual((status, len(seen)), (503, 3))
        self.assertNotIn("disconnected", text)
        self.assertEqual(path.read_bytes(), before)

    def test_new_code_replaces_an_unreadable_session_file(self):
        self.connect(keep="1")
        (self.root / "answer-desk" / "sessions.json").write_text("{")
        self.assertEqual(self.inbox(self.connect(keep="1")), 200)


class CannotCheck(EnrolledHTTP):
    """503 while the session can't be checked, 401 only once it is over. The app deletes its login on 401."""
    routes = ("/api/v1/inbox", "/api/v1/chat/employees")

    def statuses(self):
        return {self.request("GET", path, cookie=self.cookie)[0] for path in self.routes}

    def check_recovers(self, path, spoil):
        self.assertEqual(self.statuses(), {200})
        held = path.with_name("held")
        existed = path.exists()
        if existed:
            os.replace(path, held)
        spoil()
        self.assertEqual(self.statuses(), {503})
        path.rmdir() if path.is_dir() else path.unlink(missing_ok=True)
        if existed:
            os.replace(held, path)
        self.assertEqual(self.statuses(), {200})

    def test_unreadable_sessions(self):
        path = self.root / "answer-desk" / "sessions.json"
        for text in ("", "{", "[]", "{}", '{"sessions": []}'):
            with self.subTest(text=text):
                self.check_recovers(path, lambda: path.write_text(text))
        with self.subTest("read error"):
            self.check_recovers(path, path.mkdir)

    def test_unreadable_enrollment(self):
        with self.subTest("maintenance"):
            marker = self.manifest.with_name("maintenance")
            self.check_recovers(marker, lambda: marker.write_text("x"))
        with self.subTest("missing"):
            self.check_recovers(self.manifest, lambda: None)
        with self.subTest("changed"):
            self.check_recovers(self.manifest, lambda: self.manifest.write_text("{}"))

    def test_enrollment_lost_between_check_and_scope(self):
        load, seen = answer_desk.desk_enrollment.load, []

        def once(*args):
            seen.append(1)
            if len(seen) == 2:
                raise ValueError
            return load(*args)
        with mock.patch.object(answer_desk.desk_enrollment, "load", side_effect=once):
            self.assertEqual(self.request("GET", self.routes[0], cookie=self.cookie)[0], 503)

    def test_ended_sessions_are_still_401(self):
        path = self.root / "answer-desk" / "sessions.json"
        good, cookie = path.read_text(), self.cookie
        record = json.loads(good)["sessions"][answer_desk._sha(cookie)]
        for name, change in (("expired", dict(expires=1)), ("other setup", dict(manifest="0" * 64)),
                             ("other owner", dict(human="alex"))):
            with self.subTest(name):
                path.write_text(json.dumps({"sessions": {answer_desk._sha(cookie): dict(record, **change)}}))
                self.assertEqual(self.statuses(), {401})
        path.write_text(good)
        self.cookie = "0" * 64
        self.assertEqual(self.statuses(), {401})
        self.cookie = cookie
        self.assertEqual(self.statuses(), {200})
        answer_desk.logout_all(self.root)
        self.assertFalse(path.exists())
        self.assertEqual(self.statuses(), {401})


for _name in dir(EnrolledHTTP):  # the fixture only; its own tests run in their module
    if _name.startswith("test_"):
        setattr(CannotCheck, _name, None)
del EnrolledHTTP
