import threading
import unittest
from unittest import mock

from synthetics.floorsay import Speech, advertised, timeout


class Mic:
    def __init__(self):
        self.calls = []
        self.results = {}

    def act(self, action):
        self.calls.append(action)
        value = self.results.get(action, True)
        if isinstance(value, Exception):
            raise value
        return value


class SpeechTest(unittest.TestCase):
    def setUp(self):
        self.mic = Mic()
        self.sent = []
        self.reply = dict(outcome="played", played_s=1)
        self.lane = Speech("meeting", self.mic.act, self.send)
        self.lane.settle = 0

    def send(self, obj):
        self.sent.append(obj)
        self.assert_reply(obj["id"])

    def assert_reply(self, key):
        self.lane.done(dict(v=1, type="say_done", id=key, **self.reply))

    def test_gate(self):
        for value in (None, "say", {}, ["other"], [True, "say"]):
            self.assertFalse(advertised(dict(accepts=value)))
        self.assertTrue(advertised(dict(accepts=["other", "say"])))
        self.assertEqual(timeout("one  two three"), 10.6)
        self.assertEqual(Speech.settle, .6)

    def test_input(self):
        for text in ("", " ", None, 1, "hi\nthere", "🙂" * 700, "\ud800"):
            self.assertEqual(self.lane.say(text)["outcome"], "invalid")
        self.assertFalse(self.mic.calls)

    def test_roundtrip(self):
        for outcome, fields in [
                ("played", dict(played_s=1)), ("cut", dict(cut_at=.3, reason="note")),
                ("failed", dict(reason="private error")), ("refused", dict(reason="busy"))]:
            self.reply = dict(outcome=outcome, **fields)
            self.assertEqual(self.lane.say("hello"), dict(outcome=outcome, mic="muted"))
            self.assertEqual(self.sent[-1], dict(type="say", id=self.sent[-1]["id"],
                                                 meeting="meeting", text="hello"))
        self.assertEqual(len(set(x["id"] for x in self.sent)), 4)
        self.assertEqual(self.mic.calls, ["unmute", "mute"] * 4)

    def test_unsafe_reply(self):
        for bad in (True, None, -1, float("inf"), float("nan"), 10**400):
            self.setUp()
            self.reply["played_s"] = bad
            self.assertEqual(self.lane.say("hi")["outcome"], "bad_reply")
            self.assertEqual(self.lane.say("hi")["outcome"], "closed")
            self.assertEqual(self.mic.calls, ["unmute", "mute"])

    def test_cleanup(self):
        self.mic.results.update(unmute=RuntimeError(), mute=False, leave=RuntimeError())
        self.assertEqual(self.lane.say("hi"), dict(outcome="unverified", mic="unknown"))
        self.assertEqual(self.mic.calls, ["unmute", "mute", "leave"])
        self.assertFalse(self.sent)
        self.assertEqual(self.lane.say("hi")["outcome"], "closed")

    def test_write_loss(self):
        self.lane.send = lambda obj: 1/0
        self.mic.results["mute"] = RuntimeError()
        self.assertEqual(self.lane.say("hi"), dict(outcome="write_failed", mic="left"))
        self.assertEqual(self.mic.calls, ["unmute", "mute", "leave"])

    def test_cancel_and_stale(self):
        started = threading.Event()
        def send(obj):
            self.assert_reply("stale")
            started.set()
        self.lane.send = send
        result = []
        worker = threading.Thread(target=lambda: result.append(self.lane.say("hi")), daemon=True)
        worker.start()
        self.assertTrue(started.wait(1))
        self.assertEqual(self.lane.say("again")["outcome"], "busy")
        self.lane.close()
        worker.join(1)
        self.assertEqual(result, [dict(outcome="cancelled", mic="muted")])
        self.assertEqual(self.mic.calls, ["unmute", "mute"])

    def test_timeout_includes_send(self):
        with mock.patch("synthetics.floorsay.time.monotonic", side_effect=[0, 11, 11]):
            self.assertEqual(self.lane.say("hello"), dict(outcome="timeout", mic="muted"))
        self.assertEqual(self.lane.say("again")["outcome"], "closed")

    def test_cancel_during_unmute(self):
        def mic(action):
            self.lane.close()
            return self.mic.act(action)
        self.lane.mic = mic
        self.assertEqual(self.lane.say("hello"), dict(outcome="cancelled", mic="muted"))
        self.assertFalse(self.sent)
        self.assertEqual(self.mic.calls, ["unmute", "mute"])
