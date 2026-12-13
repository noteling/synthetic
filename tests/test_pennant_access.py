"""Offline policy checks: a shared app does not imply shared routes."""
import tempfile
import unittest
from unittest.mock import Mock

from synthetics import pennant as p


class AccessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.a = dict(home="ada", name="Ada", employee_id="a")
        self.b = dict(home="bea", name="Bea", employee_id="b")
        self.cfg = dict(state_dir=tmp.name, api_base=p.DEFAULT_API, suffix=p.DEFAULT_SUFFIX,
                        employees=[self.a, self.b], access={"a": ["alex", "eng"], "b": ["sam", "ops"]},
                        humans={"alex": dict(slack_user="U1", default_employee="a"),
                                "sam": dict(slack_user="W2", default_employee="b")},
                        channels={"eng": "C1", "ops": "G2"}, channel_defaults={"eng": "a"})
        p.check_config(self.cfg)
        self.app = p.Pennant(self.cfg, client=Mock(), check=False)
        self.app.client.post.return_value = p.SlackResult("posted", "C1", "1.1")
        self.app._contract = Mock(return_value=[dict(result="accepted")])

    def test_policy_complete_and_explicit(self):
        for policy in (None, {}, {"a": ["alex", "eng"]},
                       dict(self.cfg["access"], c=[]),
                       *[dict(self.cfg["access"], a=x) for x in (
                           "alex eng", ["alex", "eng", "typo"], ["alex", "eng", {}],
                           ["eng"], ["alex"], ["alex", "eng", "eng"])]):
            with self.subTest(policy=policy), self.assertRaises(p.PennantError):
                p.check_config(dict(self.cfg, access=policy))

    def test_disjoint_target_types(self):
        for bad in ("D1", "U1", "", "C1 "):
            with self.subTest(bad=bad), self.assertRaises(p.PennantError):
                p.check_config(dict(self.cfg, channels=dict(self.cfg["channels"], ops=bad)))
        self.cfg["humans"]["sam"]["slack_user"] = "C1"
        with self.assertRaises(p.PennantError):
            p.check_config(self.cfg)

    def receive(self, channel, user, root=None):
        event = dict(type="message", channel=channel, ts="2.2", text="private", user=user, thread_ts=root)
        self.app.receive(dict(team_id="T1", event=event), team_id="T1", bot_user="UB")

    def test_sender_denied_on_allowed_channel(self):
        self.receive("C1", "W2")
        self.app._contract.assert_not_called()
        self.app.client.post.assert_not_called()
        self.assertNotIn("private", (self.app.state / "unrouted.jsonl").read_text())

    def test_thread_cannot_bypass_or_fall_back(self):
        for channel, user in (("C1", "W2"), ("G2", "U1"), ("D1", "U1"), ("C9", "W2")):
            p._append_jsonl(self.app._sent_path(self.b), dict(channel=channel, ts="1.1"))
            self.receive(channel, user, "1.1")
        self.app._contract.assert_not_called()
        self.assertFalse((self.app.state / "dm.jsonl").exists())

    def test_allowed(self):
        self.receive("C1", "U1")
        self.receive("D2", "W2")
        self.assertEqual([c.args[0] for c in self.app._contract.call_args_list], ["ada", "bea"])
        self.assertEqual(self.app._send(self.a, "ada", dict(message_id="m", to="eng")), "delivered")
        self.app.client.post.assert_called_once()

    def test_outbound_denied_before_post(self):
        for to in ("ops", "sam"):
            self.assertEqual(self.app._send(self.a, "ada", dict(message_id="m", to=to)), "failed")
            line, = self.app._contract.call_args.kwargs["lines"]
            self.assertEqual(line["detail"]["reason"], "address_denied")
            self.assertFalse(line["retryable"])
        self.app.client.post.assert_not_called()
