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
        self.hub.client.post.return_value = p.SlackResult("uncertain")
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

    def test_full_queue_rotates_after_backoff_even_across_restart(self):
        from synthetics.pennantrelay import RelayError
        for n in range(101):
            self.receive("%d.1" % (n+1))
        self.cfg["channel_defaults"]["eng"] = self.b
        self.restart()
        self.receive("102.1")

        def put(req):
            if req["employee"] == self.a:
                raise RelayError(429, 30)
            return dict(state="pending")

        self.relay.side_effect = put
        for _ in range(2):
            with self.assertRaises(RelayError):
                self.hub.flush()
            self.restart()
        calls = [c.args[0] for c in self.relay.call_args_list]
        self.assertEqual([c["employee"] for c in calls], [self.a, self.b, self.a])
        self.assertEqual(calls[0], calls[2])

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

    def outgoing(self, employee=None, body=None, permit=True, finish=None):
        self.relay.reset_mock()
        row = dict(employee=employee or self.a, item="msg", body=body or '{"to":"eng","body":"Hi"}')
        self.relay.side_effect = [{"items": [row]}, {"permit": permit}, finish or {"state": "delivered"}]
        self.hub.outbound()

    def test_no_permit_no_post(self):
        for permit in (False, 1, "true", None):
            self.outgoing(permit=permit)
            self.hub.client.post.assert_not_called()
            self.assertEqual(self.relay.call_count, 2)

    def test_finish_after_restart_and_pin(self):
        self.hub.client.post.return_value = p.SlackResult("posted", "C1", "1.1")
        with self.assertRaises(TimeoutError):
            self.outgoing(finish=TimeoutError())
        self.hub.client.post.assert_called_once_with("C1", "Hi", p.display_name("Ada", p.DEFAULT_SUFFIX),
                                                     icon_url=None, icon_emoji=None, thread_ts=None)
        poll, claim, finish = self.relay.call_args_list
        self.assertEqual(claim.args[0], dict(op="claim", employee=self.a, item="msg"))
        self.assertEqual(finish.args[0], dict(op="finish", employee=self.a, item="msg", result="delivered"))
        self.cfg["channel_defaults"]["eng"] = self.b
        self.restart()
        self.relay.side_effect = [{"state":"delivered"}, {"items":[]}]
        self.hub.outbound()
        self.assertEqual(self.relay.call_args_list[-2:], [finish, poll])
        self.hub.client.post.assert_not_called()
        self.receive("2.2", "1.1")
        self.relay.side_effect = None
        self.hub.flush()
        self.assertEqual(self.relay.call_args.args[0]["employee"], self.a)

    def test_uncertain_never_finished_or_reposted(self):
        self.hub.client.post.return_value = p.SlackResult("uncertain")
        self.outgoing()
        self.assertEqual(self.relay.call_count, 2)
        self.restart()
        self.outgoing()  # even a stale poll + duplicate permit must not post again
        self.hub.client.post.assert_not_called()

    def test_denied_and_malformed(self):
        self.receive()
        for n, (employee, body) in enumerate([
            (self.a, "{"), (self.a, "[]"), (self.a, '{"to":"sam","body":"Hi"}'),
            (self.b, '{"to":"eng","thread":"slack:C1:1.1","body":"Hi"}'),
            (self.a, '{"to":"eng","username":"Sam","body":"Hi"}'),
            (self.a, '{"to":"eng","thread":"slack:C1:9.9","body":"Hi"}'),
            ("employee-" + "c"*32, '{"to":"eng","body":"Hi"}'),
            (self.a, '{"to":"eng","body":"\\ud800"}'),
        ]):
            row = dict(employee=employee, item=str(n), body=body)
            self.relay.side_effect = [{"items":[row]}, {"permit":True}, {"state":"rejected"}]
            self.hub.outbound()
            self.assertEqual(self.relay.call_args.args[0]["result"], "rejected")
        self.hub.client.post.assert_not_called()

    def test_dm_bound_to_member(self):
        self.cfg["humans"]["alex"]["default_employee"] = self.b
        event = dict(type="message", channel="D1", ts="1.1", user="U1", text="Hi")
        self.hub.receive(dict(team_id="T1", event=event), team_id="T1", bot_user="UB")
        self.restart()
        self.hub.client.post.return_value = p.SlackResult("posted", "D1", "2.2")
        self.outgoing(self.b, '{"to":"alex","thread":"slack:D1:1.1","body":"Hi"}')
        self.assertEqual(self.hub.client.post.call_args.args[0], "D1")
        self.assertEqual(self.hub.client.post.call_args.kwargs["thread_ts"], "1.1")
        row = dict(employee=self.b, item="other", body='{"to":"sam","thread":"slack:D1:1.1","body":"Hi"}')
        self.relay.side_effect = [{"items":[row]}, {"permit":True}, {"state":"rejected"}]
        self.hub.outbound()
        self.assertEqual(self.hub.client.post.call_count, 1)

    def test_off_during_gate(self):
        self.hub._gate = lambda target: self.hub.turn_off("stop")
        self.outgoing(finish={"state": "rejected"})
        self.hub.client.post.assert_not_called()
        self.assertEqual(self.relay.call_args.args[0]["result"], "rejected")

    def test_exception_after_permit_does_not_repost(self):
        self.hub.client.post.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.outgoing()
        self.restart()
        self.outgoing()
        self.hub.client.post.assert_not_called()
        self.assertEqual(self.relay.call_count, 2)

    def test_dead_token_rejected_then_stops(self):
        self.hub.client.post.return_value = p.SlackResult("not_posted", error="invalid_auth")
        self.outgoing(finish={"state":"rejected"})
        self.assertEqual(self.relay.call_args.args[0]["result"], "rejected")
        self.assertTrue(self.hub.off_reason())
        self.relay.reset_mock()
        self.hub.outbound()
        self.relay.assert_not_called()

    def test_oversize_does_not_hold_next_item(self):
        from synthetics.pennantrelay import RelayError
        self.receive()
        self.receive("2.2")
        self.relay.side_effect = [RelayError(413), {"state":"pending"}]
        self.hub.flush()
        self.hub.flush()
        self.assertEqual(self.relay.call_count, 2)
        self.assertEqual(self.relay.call_args.args[0]["item"], "C1:2.2")


class HubCommand(unittest.TestCase):
    def setUp(self):
        import os
        from pathlib import Path
        from unittest.mock import patch
        from synthetics import cli
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config"
        self.args = ["pennant", "hub", "--config", str(self.path), "--once"]
        self.main = cli.main
        employee = "employee-" + "a"*32
        self.path.write_text(json.dumps(dict(
            v=1, team_id="T1", app_token_file="app", bot_token_file="bot", state_dir="state",
            relay="https://example.invalid", relay_token_file="token",
            employees=[dict(name="Ada", employee_id=employee)], access={employee: []})))
        for name, target in [("relay", "synthetics.pennantrelay.Relay"),
                             ("client", "synthetics.pennant.SlackClient"),
                             ("token", "synthetics.pennant.read_token"),
                             ("connect", "synthetics.pennanthub.Hub.connect")]:
            ctx = patch(target)
            setattr(self, name, ctx.start())
            self.addCleanup(ctx.stop)
        ctx = patch.dict(os.environ, SYNTHETICS_SESSION_RUN="")
        ctx.start()
        self.addCleanup(ctx.stop)
        self.client.return_value.auth_test.return_value = dict(team_id="T1", user_id="UB")
        self.relay.return_value.return_value = dict(items=[])

    def test_once_no_homes_or_socket(self):
        self.assertEqual(self.main(self.args), 0)
        self.connect.assert_not_called()
        self.relay.assert_called_once_with("https://example.invalid", self.path.parent / "token", "hub")
        self.relay.return_value.assert_called_once_with(dict(op="poll"))

    def test_session_and_workspace_refusals(self):
        from unittest.mock import patch
        with patch.dict("os.environ", SYNTHETICS_SESSION_RUN="trial"):
            self.assertNotEqual(self.main(self.args), 0)
        self.token.assert_not_called()
        self.client.return_value.auth_test.return_value["team_id"] = "T2"
        self.assertNotEqual(self.main(self.args), 0)
        self.relay.return_value.assert_not_called()

    def test_off_on(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import os
        # An operator can turn off a fresh hub before its first run.
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        for cmd in ("off", "on"):
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(self.main(["pennant", cmd, "--hub", "--config", str(self.path)]), 0)
            self.assertEqual(bool(json.loads(output.getvalue())["off"]), cmd == "off")
            self.assertEqual(self.main(self.args), 0)
            self.assertEqual(self.relay.return_value.call_count, int(cmd == "on"))

    def test_exclusive(self):
        import fcntl
        state = self.path.parent / "state"
        state.mkdir(mode=0o700)
        with (state / "hub.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertNotEqual(self.main(self.args), 0)
        self.client.assert_not_called()

    def test_poll_before_put_backoff_and_close(self):
        from unittest.mock import patch
        from synthetics.pennantrelay import RelayError
        with patch.object(Hub, "flush", side_effect=RelayError(429, 30)), \
                patch("time.sleep", side_effect=KeyboardInterrupt) as sleep:
            self.assertEqual(self.main(self.args[:-1]), 130)
        self.relay.return_value.assert_called_once_with(dict(op="poll"))
        sleep.assert_called_once_with(30)
        self.connect.return_value.close.assert_called_once()
