import json
import tempfile
import unittest
from pathlib import Path

from synthetics import capture, channel
from synthetics.store import ChannelError, Store


class History(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Store(Path(tmp.name) / "home")
        self.addCleanup(self.s.close)
        self.s.initialize("Fern", "maintainer")
        self.keys = {"desk": b"d"*64, "mail": b"m"*64}
        for name, key in self.keys.items():
            self.s.channel_register(name, Store.credential_hash(key), ["chat:"], "test")
        capture.write_humans(self.s.home, dict(default_human="human", senders=["human"]))
        self.policy = dict(employee=self.s.identity()["id"], human="human", reader="desk",
                           connectors={"desk": "Desk", "mail": "Mail"})
        self.path = self.s.home / "desk-chat.json"
        self.enable()

    def enable(self, **changes):
        self.path.write_text(json.dumps(dict(self.policy, **changes)))

    def history(self, key="desk", human="human"):
        return channel.chat_history(self.s, self.keys[key], human)

    def incoming(self, body, name="desk", **changes):
        return self.s.feed(**dict(dict(sender="human", body=body, thread="secret7", source="chat:1",
                                      credential=self.keys[name], direct_chat=True), **changes))

    def test_missing(self):
        self.path.unlink()
        with self.assertRaises(ChannelError):
            self.history()

    def test_reader(self):
        with self.assertRaises(ChannelError):
            self.history("mail")

    def test_owner(self):
        with self.assertRaises(ChannelError):
            self.history(human="other")

    def test_identity(self):
        self.enable(employee="other")
        with self.assertRaises(ChannelError):
            self.history()

    def test_policy_human(self):
        self.enable(human="other")
        with self.assertRaises(ChannelError):
            self.history()

    def test_default(self):
        capture.write_humans(self.s.home, dict(default_human="other", senders=["other"]))
        with self.assertRaises(ChannelError):
            self.history()

    def test_session(self):
        self.s.run_id = "run-test"
        with self.assertRaises(ChannelError):
            self.history()

    def test_filter_before_grouping(self):
        self.incoming("ok")
        before = self.history()
        self.incoming("group", direct_chat=False)
        self.incoming("other", sender="other")
        self.s.message_send("other", "peer", key="p", thread="secret7")
        self.s.feed("human", "unverified", thread="secret7")
        self.assertEqual(self.history(), before)
        self.assertNotIn("secret7", json.dumps(before))

    def test_connector_revoke(self):
        self.incoming("ok", "mail")
        self.enable(connectors={"desk": "Desk"})
        self.assertEqual(self.history()["threads"], [])

    def test_collision_and_link(self):
        root = self.incoming("ok")
        self.incoming("different", "mail")
        self.s.message_send("human", "reply", key="r", thread="secret7", in_reply_to=root["id"])
        result = self.history()
        self.assertEqual(len(result["threads"]), 2)
        rows = result["messages"][result["threads"][0]["id"]]
        self.assertEqual([m["text"] for m in rows], ["reply", "ok"])
        self.assertEqual(rows[0]["parent"], rows[1]["id"])
        self.assertEqual(rows[0]["receipt"], "unavailable")
        self.assertEqual(rows[1]["receipt"], "accepted")

    def test_no_thread(self):
        self.incoming("a", thread=None)
        self.incoming("b", thread=None)
        self.assertEqual(len(self.history()["threads"]), 2)

    def test_hidden_parent(self):
        hidden = self.incoming("hidden", sender="other")
        self.incoming("ok", in_reply_to=hidden["id"])
        result = self.history()
        self.assertIsNone(next(iter(result["messages"].values()))[0]["parent"])
        self.assertNotIn(hidden["id"], json.dumps(result))

    def test_route(self):
        msg = self.s.message_send("human", "pending", key="m")
        self.s.channel_register("mail", Store.credential_hash(self.keys["mail"]), ["chat:"], "test",
                                routes=["human"])
        self.assertEqual(self.history()["route"], "configured")
        self.assertEqual(next(iter(self.history()["messages"].values()))[0]["receipt"], "pending")
        self.s.delivery_record(msg["id"], self.keys["mail"])
        self.assertEqual(next(iter(self.history()["messages"].values()))[0]["receipt"], "delivered")
