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

    def clock(self):
        from datetime import datetime, timezone, timedelta
        from unittest.mock import patch
        from synthetics.store import timestamp
        base = datetime.now(timezone.utc)
        self.seconds = 0
        clock = patch("synthetics.store.timestamp", side_effect=lambda value=None:
                      timestamp(base + timedelta(seconds=self.seconds) if value is None else value))
        clock.start()
        self.addCleanup(clock.stop)

    def send(self, i=1):
        request = dict(self.request, request_id=self.request["request_id"][:-3] + "%03d" % i)
        return channel.chat_send(*self.args, request, binding=self.binding)

    def signal(self, value=True):
        from synthetics.chat_history import chat_typing
        chat_typing(*self.args, dict(employee=self.member.employee, typing=value), binding=self.binding)

    def test_batch_retry(self):
        self.clock()
        self.send()
        self.seconds = 9
        self.send()
        self.assertFalse(self.s.event_waking())
        self.seconds = 10
        self.assertEqual(len(self.s.event_waking()), 1)

    def test_batch_mixed(self):
        self.clock()
        self.send()
        self.seconds = 9
        self.send(2)
        self.seconds = 11
        self.assertFalse(self.s.event_admissible())
        tg = self.s.feed("human", "urgent", source="telegram", level="urgent")
        self.assertEqual(self.s.event_waking(), [tg])
        run = self.s.run_begin()
        self.assertEqual(run["events"], [tg])
        self.s.run_finish(run["id"], "telegram")
        self.seconds = 19
        run = self.s.run_begin()
        self.assertEqual(len(run["events"]), 2)
        self.seconds = 20
        self.send(3)
        self.s.run_finish(run["id"], "desk")
        self.assertFalse(self.s.event_waking())
        self.seconds = 30
        self.assertEqual(len(self.s.event_capture()), 1)

    def test_batch_limit(self):
        self.clock()
        for i in range(51):
            self.send(i)
        tg = self.s.feed("human", "now", source="telegram")
        ids = [e["id"] for e in self.s.event_pending(limit=100)]
        self.assertEqual(self.s.run_begin(event_ids=ids)["events"], [tg])
        self.seconds = 10
        self.assertEqual(len(self.s.event_capture()), 50)

    def test_batch_cap_and_idle(self):
        self.clock()
        self.send()
        for t in range(8, 120, 8):
            self.seconds = t
            self.signal()
        self.seconds = 119
        self.assertFalse(self.s.event_waking())
        self.seconds = 120
        self.signal()
        self.assertTrue(self.s.event_waking())
        run = self.s.run_begin()
        self.s.run_finish(run["id"], "done")
        before = list(self.s.db.iterdump())
        self.signal()
        self.assertEqual(before, list(self.s.db.iterdump()))

    def test_batch_false(self):
        self.clock()
        self.send()
        self.seconds = 7
        self.signal()
        self.seconds = 10
        self.signal(False)
        self.assertFalse(self.s.event_capture())
        self.seconds = 17
        self.assertTrue(self.s.event_capture())

    def test_signal_denied(self):
        for bad in (1, None, "true"):
            with self.assertRaises(ChannelError):
                self.signal(bad)
        self.enable(compose=False)
        with self.assertRaises(ChannelError):
            self.signal()

    def test_batch_due_typing(self):
        self.clock()
        self.send()
        self.seconds = 10
        ready = self.s.event_waking()
        self.assertEqual(len(ready), 1)
        self.signal()
        self.assertEqual(self.s.event_capture(), ready)

    def test_batch_overdue_typing_after_reopen(self):
        self.clock()
        self.send()
        self.seconds = 7
        self.signal()
        self.s.close()
        self.s = Store(self.member.home)
        self.addCleanup(self.s.close)
        self.args = (self.s, self.key, "human")
        self.seconds = 18
        ready = self.s.event_waking()
        self.assertEqual(len(ready), 1)
        self.signal()
        self.assertEqual(self.s.event_capture(), ready)

    def test_batch_race(self):
        from synthetics.engine import Engine
        from unittest.mock import Mock, patch
        self.clock()
        self.send()
        self.s.feed("peer", "later", level="background")
        self.seconds = 10
        original = Store.run_begin

        def reset(store, **kw):
            self.send(2)
            return original(store, **kw)

        with patch.object(Store, "run_begin", reset):
            brain = Mock(spec=["run"])
            brain.run.side_effect = AssertionError("unexpected run after deadline reset")
            Engine(self.s.home, brain)._step()
            brain.run.assert_not_called()
        self.assertEqual(self.s._all("runs"), [])
        self.assertEqual(self.s.event_pending_count(), 3)

    def test_next_batch(self):
        self.clock()
        self.send()
        self.seconds = 119
        run = self.s.run_begin()
        self.send(2)
        self.s.run_finish(run["id"], "done")
        self.seconds = 120
        self.assertFalse(self.s.event_waking())
        self.seconds = 129
        self.assertTrue(self.s.event_waking())

    def test_same_thread_snapshot(self):
        self.clock()
        self.send()
        held, = self.s.event_pending()
        tg = self.s.feed("peer", "urgent", thread=held["thread"], level="urgent")
        run = self.s.run_begin()
        context = self.s.context(run["id"])
        self.assertEqual([e["id"] for e in context["events"]], [tg["id"]])
        self.assertNotIn(held["id"], json.dumps(context["threads"]))

    def test_limit_race(self):
        from synthetics.engine import Engine
        from unittest.mock import Mock, patch
        self.clock()
        capture.write_humans(self.s.home, dict(default_human="human", senders=["human"],
                             limit_bypass=dict(channel_prefixes=["lookout:"], senders=["human"])))
        self.send()
        self.seconds = 10
        original = Store.run_begin
        selected = []

        def reset(store, **kw):
            selected.extend(kw["event_ids"])
            self.send(2)
            return original(store, **kw)

        brain = Mock(spec=["run"])
        brain.run.side_effect = AssertionError("unexpected limit bypass after deadline reset")
        engine = Engine(self.s.home, brain, limit_allow=["human"])
        with patch.object(Store, "run_begin", reset), patch.object(
                engine, "pause_state", return_value=dict(reason="daily_limit")):
            engine._step()
        self.assertEqual(len(selected), 1)
        self.assertEqual(self.s._all("runs"), [])
        brain.run.assert_not_called()
