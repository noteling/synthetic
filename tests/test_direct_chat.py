"""Channel-attested one-to-one messages, not inferred from thread or provider."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import channel
from synthetics.store import ChannelError, Store


class DirectChatTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "home")
        self.addCleanup(self.store.close)
        self.store.initialize("Fern", "maintainer")
        self.keys = {"desk": b"d" * 64, "mail": b"m" * 64}
        self.channels = {
            name: self.store.channel_register(name, Store.credential_hash(key), ["desk:"], "test")
            for name, key in self.keys.items()
        }
        self.item = dict(sender="human", source="desk:chat", external_id="uuid", direct_chat=True,
                         body="  hello\n")

    def send(self, via="desk", **fields):
        return channel._inbound_one(self.store, self.channels[via], self.keys[via], dict(self.item, **fields))

    def test_feature(self):
        self.assertIn("inbound.direct_chat", channel.FEATURES)
        self.assertIn("direct_chat", channel.INBOUND_FIELDS)

    def test_exact_body(self):
        event = self.store._get("events", self.send()["event_id"])
        self.assertEqual(event["body"], self.item["body"])
        self.assertEqual(self.send()["result"], "duplicate")

    def test_attestation(self):
        event = self.store._get("events", self.send()["event_id"])
        self.assertIs(event.get("direct_chat"), True)

    def test_no_auto_answer(self):
        with patch("synthetics.countersign.uncorrelated_target", return_value=None) as target:
            self.send()
            target.assert_not_called()

    def test_changed_whitespace_conflicts(self):
        self.send()
        with self.assertRaises(ChannelError):
            self.send(body="hello")

    def test_not_upgradeable(self):
        self.store.feed("human", "hello", source="desk:chat", external_id="uuid")
        with self.assertRaises(ChannelError):
            self.send(body="hello")

    def test_other_channel_cannot_replay(self):
        self.send()
        with self.assertRaises(ChannelError):
            self.send("mail")

    def test_not_a_tracked_answer(self):
        q = self.store.question_ask("human", "why?", key="q")
        with self.assertRaises(ChannelError):
            self.send(question_id=q["id"])
        self.assertEqual(self.store._get("questions", q["id"])["status"], "open")

    def test_no_team_leg(self):
        with self.assertRaises(ChannelError):
            self.send(team_ask=dict(project="p", ask="a", asker="human"))

    def test_strict_flag(self):
        for value in (1, "true", False, None):
            with self.subTest(value=value), self.assertRaises(ChannelError):
                self.send(direct_chat=value)
