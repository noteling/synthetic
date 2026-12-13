"""Laptop hub: no Slack credentials, live services or employee homes in tests."""
import json
import tempfile
import unittest
from unittest.mock import Mock

from synthetics import pennant as p
from synthetics.pennanthub import Hub


class HubTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.a, self.b = "employee-" + "a"*32, "employee-" + "b"*32
        self.cfg = dict(state_dir=tmp.name, api_base=p.DEFAULT_API, suffix=p.DEFAULT_SUFFIX,
                        team_id="T1", employees=[dict(name="Ada", employee_id=self.a),
                                                 dict(name="Bea", employee_id=self.b)],
                        humans={"alex": dict(slack_user="U1"), "sam": dict(slack_user="U2")},
                        channels={"eng": "C1"}, channel_defaults={"eng": self.a},
                        access={self.a: ["alex", "eng"], self.b: ["sam", "eng", "alex"]})
        self.relay = Mock(return_value={"state": "pending"})
        self.restart()

    def restart(self):
        self.hub = Hub(self.cfg, relay=self.relay, client=Mock())
        self.addCleanup(self.hub.close)

    def receive(self, ts="1.1", root=None, user="U1"):
        event = dict(type="message", channel="C1", ts=ts, thread_ts=root, user=user, text="private")
        self.hub.receive(dict(team_id="T1", event=event), team_id="T1", bot_user="UB")

    def test_offline_then_lost_response(self):
        self.receive()
        self.relay.assert_not_called()
        self.relay.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.hub.flush()
        self.relay.side_effect = None
        self.restart()
        self.hub.flush()
        self.receive()
        self.hub.flush()
        first, retry = self.relay.call_args_list
        self.assertEqual(first, retry)
        request, = first.args
        self.assertEqual(request["op"], "put")
        self.assertEqual(request["employee"], self.a)
        self.assertEqual(json.loads(request["body"])["thread"], "slack:C1:1.1")

    def test_owner_persists_across_default_change_and_denial(self):
        self.receive()
        self.hub.flush()
        self.cfg["channel_defaults"]["eng"] = self.b
        self.restart()
        self.receive("2.2", "1.1", "U2")
        self.receive("3.3", "1.1")
        self.receive("4.4")
        self.hub.flush()
        self.assertEqual([c.args[0]["employee"] for c in self.relay.call_args_list],
                         [self.a, self.a, self.b])

    def test_policy_revocation_stops_pending(self):
        self.receive()
        self.cfg["access"][self.a].remove("alex")
        self.restart()
        self.hub.flush()
        self.relay.assert_not_called()

    def test_workspace_and_access_required(self):
        for cfg in (dict(self.cfg, team_id="T2"), dict(self.cfg, access=None)):
            with self.assertRaises(p.PennantError):
                Hub(cfg, relay=self.relay, client=Mock())
