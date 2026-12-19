"""Transactional Desk attachment send; fixtures use only disposable homes."""
import hashlib
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from synthetics import channel, desk_stage
from synthetics.store import ChannelError, Store
from tests import test_desk_credential as fixture


class Bind(unittest.TestCase):
    enable = fixture.Dedicated.enable

    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o022))
        fixture.Dedicated.setUp(self)
        self.session = "f"*64
        m = self.member
        fields = [str(m.home), m.employee, "human", self.gen, m.slot, self.session]
        scope = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
        self.handle = desk_stage.stage(self.s, lambda: None, scope, "id", "x", "text/plain", b"hello")["handle"]
        self.media = dict(self.request, attachment_handle=self.handle, attachment_session=self.session)

    def send(self, **changes):
        return channel.chat_send(*self.args, dict(self.media, **changes), binding=self.binding)

    def denied(self, code, **changes):
        with self.assertRaises(ChannelError) as error:
            self.send(**changes)
        self.assertEqual(error.exception.code, code)

    def test_captionless(self):
        with patch("synthetics.capture.enqueue", return_value=False) as capture:
            result = self.send(text="")
        self.assertEqual(result["receipt"], "accepted")
        event, = self.s.event_pending()
        self.assertEqual(event["body"], "")
        self.assertEqual(self.s.db.execute("SELECT event FROM desk_upload").fetchone()[0], event["id"])
        for private in (self.handle, self.session, "attachment", "desk-media"):
            self.assertNotIn(private, json.dumps(event))
            self.assertNotIn(private, str(capture.call_args))
        self.assertEqual(self.send(text=""), result)

    def test_replay(self):
        result = self.send()
        self.assertEqual(self.send(), result)
        self.denied("conflict", attachment_handle="a"*64)
        self.denied("conflict", attachment_session="c"*64)
        with self.assertRaises(ChannelError) as error:
            channel.chat_send(*self.args, self.request, binding=self.binding)
        self.assertEqual(error.exception.code, "conflict")
        self.enable(compose=False)
        self.denied("not_routed")
        self.assertEqual(len(self.s.event_pending()), 1)

    def test_reverse_conflict(self):
        channel.chat_send(*self.args, self.request, binding=self.binding)
        self.denied("conflict")
        self.assertEqual(self.s.db.execute("SELECT state FROM desk_upload").fetchone()[0], "ready")

    def test_scope(self):
        before = list(self.s.db.iterdump())
        self.denied("unknown_message", attachment_session="c"*64)
        self.denied("unknown_message", attachment_handle="e"*64)
        self.assertEqual(before, list(self.s.db.iterdump()))
        self.send(text=" yes ")
        event, = self.s.event_pending()
        self.assertEqual(event["body"], " yes ")
        self.assertIsNone(event["reply_to"])

    def test_expired_at_bind(self):
        before = list(self.s.db.iterdump())
        with patch.object(desk_stage, "_now", return_value=1e12):
            self.denied("unknown_message")
        self.assertEqual(before, list(self.s.db.iterdump()))

    def test_rollback(self):
        before = list(self.s.db.iterdump())
        def fail(*args):
            self.assertEqual(self.s.db.execute("SELECT state FROM desk_upload").fetchone()[0], "bound")
            raise RuntimeError("capture failed")
        with patch("synthetics.capture.enqueue", side_effect=fail), self.assertRaises(RuntimeError):
            self.send()
        self.assertEqual(before, list(self.s.db.iterdump()))
        self.send()

    def test_compete(self):
        gate = Barrier(2, timeout=5)
        def submit(i):
            with Store(self.s.home) as store:
                gate.wait()
                request = dict(self.media, request_id=self.request["request_id"][:-1]+i)
                try:
                    return channel.chat_send(store, self.key, "human", request, binding=self.binding)["receipt"]
                except ChannelError as e:
                    return e.code
        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(submit, "01"), ["accepted", "unknown_message"])
        self.assertEqual(len(self.s.event_pending()), 1)
