"""A native Desk session that lasts across app restarts: asked for at pairing, renewed by use, ended by
disconnect, disuse or logout-all."""
import json
import threading
import time
from unittest import mock

from synthetics import answer_desk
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
