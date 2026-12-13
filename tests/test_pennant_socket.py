"""Socket Mode admission, acknowledgement and restart; only local fake services."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from synthetics import pennant
from synthetics.store import Store
from tests import test_pennant_s1 as fixtures


class SocketTests(unittest.TestCase):
    write_config = fixtures.PennantS1Tests.write_config
    bridge = fixtures.PennantS1Tests.bridge
    tearDown = fixtures.PennantS1Tests.tearDown

    def setUp(self):
        fixtures.PennantS1Tests.setUp(self)
        self.app_file = self.base / "app.token"
        self.app_file.write_text("xapp-fake")
        self.app_file.chmod(0o600)
        self.write_config(app_token_file="app.token", team_id="T0TEST",
                          humans={"david": dict(slack_user="U1", default_employee=self.ids["alpha"])})
        self.auth = dict(team_id="T0TEST", user_id="U0BOT")
        self.request = SimpleNamespace(type="events_api", envelope_id="en1", payload=dict(
            team_id="T0TEST", event=dict(type="message", user="U1", channel="D1",
                                        ts="1700000001.000001", text="socket-test")))

    def test_ack_after_spool_then_restart_and_real_contract_dedup(self):
        app = self.bridge(check=False)
        socket = Mock()
        def ack(response):
            self.assertEqual(response.envelope_id, "en1")
            self.assertTrue(list((app.state / "inbox").glob("*.json")))
        socket.send_socket_mode_response.side_effect = ack
        for _ in range(2):
            app.envelope(socket, self.request, SimpleNamespace)
        self.assertEqual(socket.send_socket_mode_response.call_count, 2)
        with Store(self.homes[0]) as store:
            self.assertFalse(store.event_search("socket-test"))
        self.bridge(check=False).drain(self.auth)
        self.assertFalse(list((app.state / "inbox").glob("*.json")))
        with Store(self.homes[0]) as store:
            event, = store.event_search("socket-test")
            self.assertEqual(event["auth"]["channel"], "pennant")
            self.assertEqual(event["sender"], "david")

    def test_drain_quarantines_failures_and_continues(self):
        app = self.bridge(check=False)
        inbox = app.state / "inbox"
        inbox.mkdir()
        good = json.dumps(self.request.payload)
        broken = {"1.json": "{", "2.json": '{"event":"private"}', "3.json": good}
        for name, body in dict(broken, **{"4.json": good}).items():
            (inbox / name).write_text(body)
        with patch.object(app, "_contract", side_effect=[RuntimeError("secret"), [{"result": "accepted"}]]) as call:
            app.drain(self.auth)
            self.assertEqual(call.call_count, 2)
        self.assertFalse(list(inbox.glob("*.json")))
        bad = inbox / "bad"
        self.assertEqual(bad.stat().st_mode & 0o777, 0o700)
        self.assertEqual({p.name: p.read_text() for p in bad.iterdir()}, broken)
        log = (app.state / "unrouted.jsonl").read_text()
        for sensitive in ("secret", "private", "socket-test"):
            self.assertNotIn(sensitive, log)
        self.assertEqual([(r["direction"], r["reason"], r["file"]) for r in map(json.loads, log.splitlines())],
                         [("inbound", "receive_failed", name) for name in broken])

    def test_drain_does_not_quarantine_interrupt(self):
        app = self.bridge(check=False)
        app.envelope(Mock(), self.request, SimpleNamespace)
        with patch.object(app, "receive", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            app.drain(self.auth)
        self.assertEqual(len(list((app.state / "inbox").glob("*.json"))), 1)

    def test_no_ack_when_write_fails(self):
        socket = Mock()
        with patch.object(pennant, "_atomic_write", side_effect=OSError()):
            self.bridge(check=False).envelope(socket, self.request, SimpleNamespace)
        socket.send_socket_mode_response.assert_not_called()

    def test_other_team_acked_not_saved(self):
        self.request.payload["team_id"] = "Tother"
        app = self.bridge(check=False)
        socket = Mock()
        app.envelope(socket, self.request, SimpleNamespace)
        socket.send_socket_mode_response.assert_called_once()
        self.assertFalse(list((app.state / "inbox").glob("*.json")))

    def test_wrong_workspace_refused_before_connect(self):
        with self.assertRaises(pennant.PennantError):
            self.bridge(check=False).check_team(dict(self.auth, team_id="Twrong"))

    def test_token_permissions_and_kind(self):
        self.app_file.chmod(0o644)
        with self.assertRaises(pennant.PennantError):
            pennant.read_token(self.app_file, app=True)
        with self.assertRaises(pennant.PennantError):
            pennant.read_token(self.token, app=True)

    def test_ambiguous_routing_refused(self):
        for fields in [dict(humans={"x": dict(slack_user="U1"), "y": dict(slack_user="U1")}),
                       dict(employees=[dict(home=h, name=h, employee_id=h) for h in ("a/e", "b/e")]),
                       dict(channel_defaults={"eng": "unknown"}),
                       dict(channels={"eng": "C1", "other": "C1"}),
                       dict(app_token_file="app.token")]:
            with self.subTest(fields=fields), self.assertRaises(pennant.PennantError):
                self.write_config(**fields)
                pennant.load_config(self.config_path)

    def test_sdk_listener(self):
        try:
            from slack_sdk.socket_mode.builtin import client as builtin
        except ImportError:
            self.skipTest("optional Slack SDK not installed")
        app = self.bridge(check=False)
        with patch.object(builtin, "Connection") as connection:
            client = app.connect()
            self.addCleanup(client.close)
            connection.return_value.connect.assert_called_once()
            self.assertEqual(connection.call_args.kwargs["url"], "wss://127.0.0.1/fake")
            self.assertEqual(self.slack.calls[-1]["auth"], "Bearer xapp-fake")
            with patch.object(client, "send_socket_mode_response") as send:
                client.socket_mode_request_listeners[0](client, self.request)
                self.assertEqual(send.call_args.args[0].to_dict(), {"envelope_id": "en1"})

    def test_channel_gate_shared_by_dm_and_thread(self):
        app = self.bridge(check=False)
        app._ack = Mock()
        app._contract = Mock(return_value=[dict(result="accepted")])
        app.receive(self.request.payload, team_id="T0TEST", bot_user="U0BOT")
        entry = app.employees[0]
        for i, thread in enumerate([None, "slack:D1:1700000001.000001", None]):
            app._send(entry, entry["home"], dict(message_id=str(i), body="out", to="david", thread=thread))
        self.assertEqual([p["channel"] for p in self.slack.posts], ["U1", "D1", "U1"])
        self.assertEqual(self.slept, [1, 1])

    def test_loop_drains_before_poll_and_closes_on_exit(self):
        app = self.bridge(check=False)
        app.connect = Mock()
        app.drain = Mock()
        app.cycle = Mock(side_effect=KeyboardInterrupt)
        with patch.object(pennant, "Pennant", return_value=app), self.assertRaises(KeyboardInterrupt):
            pennant.run(self.config_path)
        app.connect.assert_called_once()
        app.drain.assert_called_once()
        app.connect.return_value.close.assert_called_once()
