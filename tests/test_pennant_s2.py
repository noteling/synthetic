"""Inbound Slack routing, without a Slack workspace or channel keys."""
import tempfile
import unittest
from unittest.mock import Mock

from synthetics import pennant


class InboundTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        employees = [dict(home=name, employee_id="employee-" + name) for name in ("ada", "bea")]
        config = dict(state_dir=tmp.name, employees=employees,
                      humans={"alex": dict(slack_user="U1", default_employee="employee-ada")},
                      channels={"eng": "C1"}, channel_defaults={"eng": "employee-bea"})
        self.app = pennant.Pennant(config, client=Mock(), check=False)
        self.app.client.post.return_value = pennant.SlackResult("posted")
        self.app._contract = Mock(return_value=[dict(v=1, result="accepted", event_id="event-1")])
        self.root = "1700000000.000001"
        self.ts = "1700000001.000002"
        pennant._append_jsonl(self.app._sent_path(employees[1]),
                              dict(channel="D1", ts=self.root, to="alex", message_id="message-1"))

    def receive(self, **fields):
        event = dict(type="message", channel="D1", user="U1", text="hello", ts=self.ts)
        event.update(fields)
        self.app.receive(dict(team_id="T1", event=event), team_id="T1", bot_user="UBOT")

    def assert_delivery(self, home, channel, root):
        self.app._contract.assert_called_once()
        args, kwargs = self.app._contract.call_args
        self.assertEqual(args[:2], (home, "inbound"))
        line, = kwargs["lines"]
        self.assertEqual(line["sender"], "alex")
        self.assertEqual(line["body"], "hello")
        self.assertEqual(line["source"], "slack:T1:" + channel)
        self.assertEqual(line["external_id"], channel + ":" + self.ts)
        self.assertEqual(line["thread"], "slack:" + channel + ":" + root)

    def test_dm_thread_owner_beats_sender_default(self):
        self.receive(thread_ts=self.root)
        self.assert_delivery("bea", "D1", self.root)

    def test_same_ts_different_dm_is_not_thread_owner(self):
        self.receive(channel="D2", thread_ts=self.root)
        self.assert_delivery("ada", "D2", self.root)

    def test_new_dm(self):
        self.receive()
        self.assert_delivery("ada", "D1", self.ts)

    def test_channel_default(self):
        self.receive(channel="C1")
        self.assert_delivery("bea", "C1", self.ts)

    def test_no_channel_default_does_not_fall_back_to_dm(self):
        self.receive(channel="C2")
        self.app._contract.assert_not_called()
        self.app.client.post.assert_not_called()
        row, = pennant._read_jsonl(self.app.state / "unrouted.jsonl")
        self.assertEqual(row["channel"], "C2")

    def test_unmapped_sender_cannot_enter_known_thread(self):
        self.receive(user="U2", thread_ts=self.root)
        self.app._contract.assert_not_called()
        row, = pennant._read_jsonl(self.app.state / "unrouted.jsonl")
        self.assertEqual(row["user"], "U2")

    def test_ignore_bot_self_subtype_and_other_events(self):
        for fields in (dict(user="UBOT"), dict(bot_id="B1"), dict(subtype="message_changed"),
                       dict(type="reaction_added")):
            self.receive(**fields)
        self.app._contract.assert_not_called()
        self.app.client.post.assert_not_called()
        self.assertFalse((self.app.state / "unrouted.jsonl").exists())

    def test_wrong_team_never_enters_home(self):
        event = dict(type="message", channel="D1", user="U1", text="hello", ts=self.ts)
        self.app.receive(dict(team_id="T2", event=event), team_id="T1", bot_user="UBOT")
        self.app._contract.assert_not_called()
        self.app.client.post.assert_not_called()

    def test_channel_thread_owner_beats_default(self):
        pennant._append_jsonl(self.app._sent_path(self.app.employees[0]),
                              dict(channel="C1", ts=self.root, to="eng", message_id="message-2"))
        self.receive(channel="C1", thread_ts=self.root)
        self.assert_delivery("ada", "C1", self.root)

    def test_provider_and_dedup(self):
        self.app._contract.return_value = [dict(result="duplicate")]
        self.receive()
        line, = self.app._contract.call_args.kwargs["lines"]
        self.assertEqual(line["v"], 1)
        self.assertEqual(line["provider"], dict(team_id="T1", channel="D1", ts=self.ts, user="U1"))
        self.assertFalse((self.app.state / "unrouted.jsonl").exists())

    def test_rejected_visible(self):
        self.app._contract.return_value = [dict(result="rejected", error="bad_line")]
        self.receive(text="a"*300)
        row, = pennant._read_jsonl(self.app.state / "unrouted.jsonl")
        self.assertEqual(row["preview"], "a"*200)
        self.assertEqual(row["reason"], "contract_rejected")

    def test_off_overrides_both_route_and_autoreply(self):
        self.app.turn_off("maintenance")
        self.receive()
        self.receive(user="U2")
        self.app.client.post.assert_not_called()
        self.app._contract.assert_not_called()
        self.assertEqual(len(pennant._read_jsonl(self.app.state / "unrouted.jsonl")), 2)

    def test_unknown_channel_sender_silent(self):
        self.receive(user="U2", channel="C1")
        self.app.client.post.assert_not_called()
        self.app._contract.assert_not_called()

    def test_auto_reply_once_even_across_restart_and_uncertain_post(self):
        self.app.client.post.return_value = pennant.SlackResult("uncertain")
        self.receive(user="U2")
        self.app = pennant.Pennant(self.app.config, client=self.app.client, check=False)
        self.receive(user="U2", ts=self.root)
        self.app.client.post.assert_called_once_with(
            "D1", "This app isn't set up for you yet; ask your Slack admin.")
        row, = pennant._read_jsonl(self.app.state / "autoreplied.jsonl")
        self.assertEqual(row["user"], "U2")

    def test_dm_reply_uses_only_verified_dm(self):
        self.receive()
        self.assertEqual(self.app._reply_target("alex", "slack:D1:" + self.ts), ("D1", self.ts))
        self.assertEqual(self.app._reply_target("alex", "slack:D2:" + self.ts), ("U1", None))
        self.app.config["humans"]["alex"]["slack_user"] = "U3"
        self.assertEqual(self.app._reply_target("alex", "slack:D1:" + self.ts), ("U3", None))

    def test_app_notice_omits_identity_fields(self):
        client = pennant.SlackClient("http://localhost", "fake", 1)
        client._request = Mock(side_effect=OSError())
        client.post("D1", "notice")
        client._request.assert_called_once_with("chat.postMessage", dict(channel="D1", text="notice"))
