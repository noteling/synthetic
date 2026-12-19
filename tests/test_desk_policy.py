"""Legacy adapter must stay closed on protected builds, even without any service."""
import os
from unittest.mock import patch

from synthetics import answer_desk as desk
from tests.test_i25_answer_desk import DeskBase


class Closed(DeskBase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o022))
        super().setUp()
        _, self.cookie = self.paired()
        self.code = desk.pair(self.root)
        directory = desk.state_dir(self.root)
        self.snapshot = lambda: {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
        self.before = self.snapshot()
        gate = patch("synthetics.DESK_RUNTIME", "protected", create=True)
        gate.start()
        self.addCleanup(gate.stop)

    def test_issue(self):
        with self.assertRaisesRegex(SystemExit, "Use protected Desk"):
            desk.pair(self.root)
        self.assertEqual(self.before, self.snapshot())

    def test_redeem(self):
        self.assertIsNone(desk.redeem(self.root, self.code))
        self.assertEqual(self.before, self.snapshot())

    def test_cookie(self):
        self.assertFalse(desk.valid_session(self.root, self.cookie))

    def test_unknown_runtime(self):
        for value in (None, False, {}, "legacy ", ""):
            with self.subTest(value=value), patch("synthetics.DESK_RUNTIME", value):
                self.assertFalse(desk.valid_session(self.root, self.cookie))

    def test_http(self):
        for method, path, fields in (("GET", "/", None), ("POST", "/pair", {"code": self.code}),
                                     ("GET", "/api/v1/chats", None)):
            with self.subTest(path=path):
                status, _, body = self.request(method, path, fields, cookie=self.cookie)
                self.assertEqual(status, 403)
                self.assertIn("Use protected Desk", body)
        self.assertEqual(self.before, self.snapshot())

    def test_startup_before_key_access(self):
        with self.assertRaisesRegex(SystemExit, "Use protected Desk"):
            desk.serve(self.root, self.root / "absent", port=0)

    def test_logout(self):
        with self.assertRaisesRegex(SystemExit, "Use protected Desk"):
            desk.logout_all(self.root)
        self.assertEqual(self.before, self.snapshot())
