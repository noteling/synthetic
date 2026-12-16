import json
import socket
import threading
import unittest
from pathlib import Path

from synthetics.floorsay import Speech
from synthetics.saybridge import Bridge, request


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.results = []
        self.started = threading.Event()
        self.finished = threading.Event()
        def mic(action):
            self.calls.append(action)
            return True
        def send(obj):
            self.started.set()
            self.lane.done(dict(type="say_done", v=1, id=obj["id"], outcome="played", played_s=1))
        def report(result):
            self.results.append(result)
            self.finished.set()
        self.lane = Speech("meeting", mic, send)
        self.lane.settle = 0
        self.bridge = Bridge(self.lane, report)
        self.addCleanup(self.bridge.close)
        self.path = self.bridge.path

    def test_one_use_and_expiry(self):
        old = self.bridge.issue()
        self.bridge.revoke()
        ticket = self.bridge.issue()
        for stale in (old, "", "unknown"):
            self.assertEqual(request(self.path, stale, "hi"), dict(outcome="unavailable"))
        self.assertFalse(self.calls)
        self.assertEqual(request(self.path, ticket, "hi"), dict(outcome="played", mic="muted"))
        self.assertEqual(request(self.path, ticket, "hi"), dict(outcome="unavailable"))
        self.assertEqual(self.calls, ["unmute", "mute"])
        self.assertEqual(self.results, [dict(outcome="played", mic="muted")])
        self.bridge.close()
        self.assertFalse(Path(self.path).exists())
        self.assertIsNone(self.bridge.issue())

    def pending(self):
        self.lane.send = lambda obj: self.started.set()
        client = socket.socket(socket.AF_UNIX)
        self.addCleanup(client.close)
        client.settimeout(1)
        client.connect(self.path)
        client.sendall((json.dumps([self.bridge.issue(), "hi"]) + "\n").encode())
        self.assertTrue(self.started.wait(1))
        self.assertIsNone(self.bridge.issue())
        return client

    def cancelled(self):
        self.assertTrue(self.finished.wait(1))
        self.assertEqual(self.calls, ["unmute", "mute"])
        self.assertEqual(self.results, [dict(outcome="cancelled", mic="muted")])

    def test_peer_loss(self):
        self.pending().close()
        self.cancelled()

    def test_end_drains(self):
        self.pending()
        self.bridge.close()
        self.cancelled()

    def test_revoke(self):
        self.pending()
        self.bridge.revoke()
        self.cancelled()
