"""Socket Mode admission, acknowledgement and restart; only local fake services."""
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
            self.assertEqual(event["auth"], "pennant")
            self.assertEqual(event["sender"], "david")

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
            from slack_sdk.socket_mode import SocketModeClient
        except ImportError:
            self.skipTest("optional Slack SDK not installed")
        app = self.bridge(check=False)
        with patch.object(SocketModeClient, "connect") as connect:
            client = app.connect()
            self.addCleanup(client.close)
            connect.assert_called_once()
            with patch.object(client, "send_socket_mode_response") as send:
                client.socket_mode_request_listeners[0](client, self.request)
                self.assertEqual(send.call_args.args[0].to_dict(), {"envelope_id": "en1"})
