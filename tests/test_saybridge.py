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

    def test_revoke_during_unmute_drains_without_sending(self):
        entered, release = threading.Event(), threading.Event()
        def mic(action):
            self.calls.append(action)
            if action == "unmute":
                entered.set()
                return release.wait(2)
            return True
        self.lane.mic = mic
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(1)
            peer.connect(self.path)
            peer.sendall((json.dumps([self.bridge.issue(), "hi"]) + "\n").encode())
            try:
                self.assertTrue(entered.wait(1))
                self.bridge.revoke()
            finally:
                release.set()
            self.cancelled()
            self.assertFalse(self.started.is_set())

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


class GrantsTest(unittest.TestCase):
    def test_old_rejection_cannot_revoke_restarted_lookup(self):
        from unittest.mock import Mock, patch
        from synthetics.floorsession import MeetingSession
        bridge = Bridge(Mock(), Mock())
        self.addCleanup(bridge.close)
        error = Mock()
        session = MeetingSession(bridge.directory.name, "run-x", "m", "", Mock(),
                                 speech=bridge, on_error=error)
        session.generation = 1
        session.inflight = dict(id="old")
        bridge.issue()
        def restart(text):
            # Simulate a cancellation/restart while formatting a provider error.
            session.generation += 1
            session.inflight = dict(id="new")
            self.new_ticket = bridge.issue()
            return "old error"
        process = Mock(stdout=['{"type":"result","is_error":true,"result":"error"}'])
        with patch("synthetics.floorsession.provider_error_message", restart):
            session._read_results(process, 1)
        self.assertIsNotNone(self.new_ticket)
        self.assertEqual(bridge.ticket, self.new_ticket)
        error.assert_not_called()
        session.on_answer.assert_not_called()

    def test_grant_only_for_lookup_fenced_by_process_generation(self):
        import io
        from unittest.mock import Mock
        from synthetics.floorsession import MeetingSession
        bridge = Bridge(Mock(), Mock())
        self.addCleanup(bridge.close)
        from synthetics.store import Store
        with Store(bridge.directory.name) as store:
            store.initialize("Vesper", "maintainer")
        session = MeetingSession(bridge.directory.name, "run-x", "m", "", Mock(), speech=bridge)
        session.process = Mock(stdin=io.StringIO())
        session.generation = 1
        command = session.command()
        self.assertIn("mcp__synthetics__say", command[command.index("--allowedTools") + 1])
        config = json.loads(command[command.index("--mcp-config") + 1])
        path = Path(config["mcpServers"]["synthetics"]["env"]["SYNTHETICS_SAY_GRANT"])
        for purpose in ("sheet", "unknown", None):
            ask = dict(id="a", rev=0, question="what?")
            if purpose:
                ask["purpose"] = purpose
            session.submit(ask)
            if purpose:
                self.assertFalse(path.exists())
            else:
                self.assertEqual(json.loads(path.read_text()), [bridge.path, bridge.ticket, "run-x", "m"])
                self.assertNotIn(bridge.ticket, str(command))
            process = Mock(stdout=['{"type":"result","result":"ok"}'])
            session._read_results(process, 1)
            self.assertIsNone(bridge.ticket)
            self.assertFalse(path.exists())
        session.submit(ask)
        with unittest.mock.patch("synthetics.floorsession.ClaudeBrain._stop_group") as stop:
            stop.side_effect = lambda _: self.assertIsNone(bridge.ticket)
            session._end_process()
            stop.assert_called_once()
        self.assertFalse(path.exists())
        self.assertNotIn(str(path), str(session.command()))


class MeetingMCP(unittest.TestCase):
    def setUp(self):
        import os
        from unittest.mock import Mock, patch
        from synthetics import mcp
        self.lane = Mock()
        self.lane.say.return_value = dict(outcome="played", mic="muted")
        self.bridge = Bridge(self.lane, Mock())
        self.addCleanup(self.bridge.close)
        home = Path(self.bridge.directory.name)
        self.path = home / "grant"
        self.row = dict(status="running", meeting="fixture", kind="meeting")
        self.store = Mock(home=home, resolved={})
        self.store.run_get.return_value = self.row
        self.store.meeting_pending.return_value = None
        self.log = home / "runs/run-x.mcp.jsonl"
        env = patch.dict(os.environ, SYNTHETICS_SAY_GRANT=str(self.path))
        env.start()
        self.addCleanup(env.stop)
        self.server = mcp.Server(self.store, "run-x")
        self.text = "private canary"

    def grant(self, run="run-x", meeting="fixture"):
        self.path.write_text(json.dumps([self.bridge.path, self.bridge.issue(), run, meeting]))

    def test_lookup_only_private(self):
        self.assertIn("say", {t["name"] for t in self.server.tools()})
        self.assertEqual(self.server.call("say", dict(text=self.text)), dict(outcome="unavailable"))
        self.grant()
        for args in ({}, dict(text=42), dict(text=self.text, mic=True)):
            with self.assertRaises(ValueError):
                self.server.call("say", args)
        self.assertEqual(self.server.call("say", dict(text=self.text)), self.lane.say.return_value)
        self.assertEqual(self.server.call("say", dict(text=self.text)), dict(outcome="unavailable"))
        self.lane.say.assert_called_once_with(self.text)
        self.assertNotIn(self.text, self.log.read_text())

    def test_fence(self):
        for run, meeting, state in [("run-y", "fixture", "running"), ("run-x", "wrong", "running"),
                                    ("run-x", "fixture", "finished")]:
            self.grant(run, meeting)
            self.row["status"] = state
            self.assertEqual(self.server.call("say", dict(text=self.text)), dict(outcome="unavailable"))
        self.lane.say.assert_not_called()

    def test_legacy_and_ordinary(self):
        import os
        from synthetics import mcp
        self.grant()
        self.store.run_get.return_value = dict(kind="ordinary", status="running")
        ordinary = mcp.Server(self.store, "run-x")
        del os.environ["SYNTHETICS_SAY_GRANT"]
        self.store.run_get.return_value = self.row
        for server in (ordinary, mcp.Server(self.store, "run-x")):
            self.assertNotIn("say", {t["name"] for t in server.tools()})
            with self.assertRaises(ValueError):
                server.call("say", dict(text=self.text))
        self.assertNotIn(self.text, self.log.read_text())
        self.lane.say.assert_not_called()


class CleanupTest(unittest.TestCase):
    def test_played_but_leave_unknown_is_not_success(self):
        calls, reports = [], []
        def mic(action):
            calls.append(action)
            return action == "unmute"
        def send(obj):
            lane.done(dict(type="say_done", v=1, id=obj["id"], outcome="played", played_s=1))
        lane = Speech("m", mic, send)
        lane.settle = 0
        bridge = Bridge(lane, reports.append)
        try:
            result = request(bridge.path, bridge.issue(), "hi")
        finally:
            with self.assertRaises(RuntimeError):
                bridge.close()
        self.assertEqual(result, dict(outcome="cleanup_failed", playback="played", mic="unknown"))
        self.assertEqual(reports, [result])
        self.assertEqual(calls, ["unmute", "mute", "leave"])
        self.assertIsNone(bridge.issue())
