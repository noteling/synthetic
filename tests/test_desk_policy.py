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


class Channel(DeskBase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o022))
        super().setUp()
        from synthetics.store import Store
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.secret = "d" * 64
        self.event = self.store.feed("david", "historical", source="lookout:desk")
        gate = patch("synthetics.DESK_RUNTIME", "protected", create=True)
        gate.start()
        self.addCleanup(gate.stop)

    def denied(self):
        from synthetics.store import ChannelError
        return self.assertRaisesRegex(ChannelError, "Use protected Desk")

    def test_answer(self):
        from synthetics.channel import _inbound_one
        channel, = self.store.channel_list()
        before = self.stored()
        with self.denied():
            _inbound_one(self.store, channel, self.secret, dict(
                sender="david", source="lookout:desk", external_id="reply",
                body="answer", question_id=self.question["id"]))
        self.assertEqual(before, self.stored())

    def test_plain_feed(self):
        with self.denied():
            self.store.feed("david", "answer", source=" lookout:chat ", reply_to=self.question["id"])

    def test_backfill(self):
        with self.denied():
            self.store.event_auth_backfill(self.event["id"], self.secret, "historical")
        self.assertFalse(self.store._get("events", self.event["id"]).get("auth"))

    def test_question(self):
        with self.denied():
            self.store.channel_question(self.secret, self.question["id"])

    def test_alternate_reader(self):
        import json
        from synthetics.chat_history import chat_history
        secret = "a" * 64
        self.store.channel_register("alternate", self.store.credential_hash(secret), ["relay:"], "test")
        policy = dict(human="david", employee=self.store.identity()["id"], reader="alternate",
                      connectors={"alternate": "Relay"})
        (self.home / "desk-chat.json").write_text(json.dumps(policy))
        with self.denied():
            chat_history(self.store, secret, "david")
        event = self.store.feed("david", "ok", source="relay:message", credential=secret)
        self.assertEqual(event["auth"]["channel"], "alternate")

    def test_enrolled_contract_before_manifest(self):
        from synthetics.desk_contract import execute
        with patch("synthetics.desk_enrollment.load", side_effect=AssertionError("manifest touched")), self.denied():
            execute(dict(root=str(self.root), pin="", employee="", human="david",
                         action="history", request=None))

    def test_adapter_auth(self):
        with self.denied():
            self.store._channel_by_key(self.secret)

    def test_mixed_channel(self):
        secret = "a" * 64
        self.store.channel_register("mixed", self.store.credential_hash(secret), ["lookout:", "other:"], "test")
        with self.denied():
            self.store.feed("david", "answer", source="other:reply", credential=secret)

    def test_broad_prefix(self):
        secret = "b" * 64
        self.store.channel_register("broad", self.store.credential_hash(secret), ["look"], "test")
        with self.denied():
            self.store._channel_by_key(secret)

    def test_disjoint_question(self):
        secret = "a" * 64
        self.store.channel_register("alternate", self.store.credential_hash(secret), ["relay:"], "test")
        with self.denied():
            self.store.channel_question(secret, self.question["id"])

    def test_absent_marker(self):
        import synthetics
        del synthetics.DESK_RUNTIME
        self.addCleanup(setattr, synthetics, "DESK_RUNTIME", "protected")
        with self.denied():
            self.store._channel_by_key(self.secret)

    def test_cli_pair(self):
        from synthetics.cli import main
        with patch("builtins.print"), self.assertRaisesRegex(SystemExit, "Use protected Desk"):
            main(["--home", str(self.home), "answer-desk", "pair", "--root", str(self.root)])
