import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from synthetics import capture, channel
from synthetics.desk_enrollment import Member
from synthetics.store import ChannelError, Store


class Dedicated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        s = self.s = Store(Path(tmp.name) / "home")
        self.addCleanup(s.close)
        s.initialize("Fern", "maintainer")
        capture.write_humans(s.home, dict(default_human="human", senders=["human"]))
        self.key = b"d"*64
        self.member = Member(s.home, s.identity()["id"], "a"*32, Store.credential_hash(self.key))
        self.gen = "b"*32
        self.args = (s, self.key, "human")
        self.binding = (self.gen, self.member)
        self.request = dict(employee=self.member.employee, thread=None, text="hello",
                            request_id="de4728a9-7937-4518-8015-be2350338255")
        self.path = s.home / "desk-chat.json"
        self.enable()

    def enable(self, **changes):
        policy = dict(employee=self.member.employee, human="human", reader="desk-owner-v1",
                      compose=True, connectors={"desk-owner-v1": "Desk"},
                      enrollment=dict(slot=self.member.slot, generation=self.gen, digest=self.member.digest))
        self.path.write_text(json.dumps(dict(policy, **changes)))
        self.path.chmod(0o600)

    def test_register(self):
        with self.assertRaises(ValueError):
            self.s.channel_register("other", self.member.digest, ["chat:"], "test")

    def test_reserved(self):
        with self.assertRaises(ValueError):
            self.s.channel_register("desk-owner-v1", Store.credential_hash(b"m"*64), ["chat:"], "test")

    def test_dedicated(self):
        def send():
            return channel.chat_send(*self.args, self.request, binding=self.binding)
        accepted = send()
        self.assertEqual(accepted, send())
        root, = self.s.event_pending()
        self.assertEqual(root["auth"]["channel"], "desk-owner-v1")
        self.s.message_send("human", "reply", key="reply", thread=root["thread"])
        h = channel.chat_history(*self.args, binding=self.binding)
        ack = dict(employee=self.member.employee, id=h["latest_reply_id"])
        self.assertEqual(channel.chat_display(*self.args, ack, binding=self.binding)["receipt"], "delivered")
        self.assertEqual(self.s.channel_list(), [])
        self.enable(compose=False)
        with self.assertRaises(ChannelError):
            send()

    def test_fail_closed(self):
        m = self.member
        for binding in [None, ("c"*32, m)] + [(self.gen, replace(m, **change)) for change in
                [dict(home=m.home.parent), dict(employee="other"), dict(slot="c"*32), dict(digest="e"*64)]]:
            with self.subTest(binding=binding), self.assertRaises(ChannelError):
                channel.chat_history(*self.args, binding=binding)
        self.path.chmod(0o644)
        with self.assertRaises(ChannelError):
            channel.chat_history(*self.args, binding=self.binding)
        self.path.unlink()
        self.s.channel_register("legacy", m.digest, ["lookout:chat"], "test")
        self.enable()
        with self.assertRaises(ChannelError):
            channel.chat_history(*self.args, binding=self.binding)
        self.enable(reader="legacy")
        with self.assertRaises(ChannelError):
            channel.chat_history(*self.args)

    def test_no_generic_access(self):
        s, key, human = self.args
        q = s.question_ask(human, "private", key="q")["id"]
        self.assertTrue(channel.chat_history(*self.args, binding=self.binding)["compose"])
        before = list(s.db.iterdump())
        for op in (lambda: s.channel_question(key, q), lambda: s.channel_pending(key),
                   lambda: s.channel_event_status(key, event_id="e"), lambda: s.channel_event_reply(key, "e"),
                   lambda: s.delivery_record("m", key),
                   lambda: s.feed(human, "yes", source="lookout:chat", credential=key),
                   lambda: s.feed(human, "yes", source="lookout:chat", credential=key, reply_to=q)):
            with self.assertRaises(ValueError):
                op()
        self.assertEqual(before, list(s.db.iterdump()))

    def test_envelope(self):
        employee = self.member.employee
        scope = hashlib.sha256(json.dumps([employee, "human"]).encode()).hexdigest()
        valid = self.request["request_id"]
        before = list(self.s.db.iterdump())
        for i, case in enumerate(("external", "thread", "uuid", "size", "nul")):
            rid = "not-uuid" if case == "uuid" else valid[:-1] + str(i)
            external = "desk:" + scope + ":" + rid
            body = {"size": "a"*8193, "nul": "a\0"}.get(case, "hello")
            with self.subTest(case=case), self.assertRaises(ChannelError):
                self.s.feed("human", body, source="lookout:chat", credential=self.key,
                            thread="foreign" if case == "thread" else external,
                            external_id="foreign" if case == "external" else external,
                            direct_chat=True, desk_send=(employee, None, rid, self.binding))
        self.assertEqual(before, list(self.s.db.iterdump()))

    def test_generic_inbound(self):
        q = self.s.question_ask("human", "private", key="q")["id"]
        before = list(self.s.db.iterdump())
        reader = dict(id="desk-owner-v1", source_prefixes=["lookout:chat"])
        for question in (None, q):
            item = dict(external_id="id", sender="human", body="yes",
                        source="lookout:chat", question_id=question)
            with self.assertRaises(ChannelError):
                channel._inbound_one(self.s, reader, self.key, item)
        self.assertEqual(before, list(self.s.db.iterdump()))
