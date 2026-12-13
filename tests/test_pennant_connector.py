"""Laptop connector against a scratch home and a scripted relay, never Slack."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from synthetics import pennant as p
from synthetics.pennantrelay import RelayError
from synthetics.store import Store


class ConnectorTests(unittest.TestCase):
    def setUp(self):
        from synthetics import pennantconnector as pc
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home = root / "ada"
        key = root / "key"
        key.write_text("k" * 40)
        key.chmod(0o600)
        with Store(self.home) as store:
            store.initialize("Ada", "eng")
            self.e = store.identity()["id"]
            store.channel_register("pennant", Store.credential_hash(key.read_bytes()), ["slack:T1:"],
                                   "test", routes=["alex"])
        self.cfg = dict(home=str(self.home), key_file=str(key), employee_id=self.e, team_id="T1",
                        relay="https://example.invalid", relay_token_file=str(root / "token"))
        self.pc = pc
        self.relay = Mock()
        self.app = pc.Connector(self.cfg, self.relay)
        self.line = dict(v=1, source="slack:T1:D1", sender="alex", body="hi", external_id="D1:1.2",
                         thread="slack:D1:1.2", provider=dict(team_id="T1", user="U1", channel="D1", ts="1.2"))
        self.row = dict(employee=self.e, item="D1:1.2", body=json.dumps(self.line))

    def send(self):
        with Store(self.home) as store:
            return store.message_send("alex", "reply", key="test", thread="slack:D1:1.2")["id"]

    def state(self):
        with Store(self.home) as store:
            return store.delivery_summary(store.outbox_list()[0])

    def test_pin_home_and_poll_employee(self):
        wrong = "employee-" + "0"*32
        with self.assertRaises(p.PennantError):
            self.pc.Connector(dict(self.cfg, employee_id=wrong), self.relay)
        self.relay.return_value = dict(items=[dict(self.row, employee=wrong)])
        with self.assertRaises(p.PennantError):
            self.app.cycle()
        self.relay.assert_called_once_with(dict(op="poll"))

    def test_finish_loss_and_replay(self):
        poll = dict(items=[self.row])
        self.relay.side_effect = [poll, RelayError(), poll, dict(state="delivered")]
        with self.assertRaises(RelayError):
            self.app.cycle()
        self.app.cycle()
        for call in self.relay.call_args_list[1::2]:
            self.assertEqual(call.args[0], dict(op="finish", item=self.row["item"], result="delivered"))

    def test_reject_extra_fields_wrong_team_and_bad_item(self):
        rows = [dict(self.row, body=json.dumps(dict(self.line, **kw))) for kw in
                [dict(level="urgent"), dict(source="slack:T2:D1"), dict(external_id="x")]]
        # The home also rejects an unregistered prefix. Even if the channel
        # accepts several prefixes, this connector must check its own team first.
        with patch.object(self.app, "_contract", return_value=[dict(result="accepted")]) as inbound:
            self.assertFalse(self.app._accept(rows[1]))
            inbound.assert_not_called()
        self.relay.side_effect = [dict(items=rows)] + [dict(state="rejected")]*3
        self.app.cycle()
        self.assertEqual([c.args[0]["result"] for c in self.relay.call_args_list[1:]], ["rejected"]*3)

    def test_pending_not_delivery_then_reconcile(self):
        mid = self.send()
        self.relay.side_effect = [dict(items=[]), dict(state="pending"), dict(items=[]), dict(state="uncertain"),
                                  dict(items=[]), dict(state="delivered")]
        self.app.cycle()
        put = self.relay.call_args.args[0]
        self.assertEqual((put["op"], put["item"]), ("put", mid))
        self.assertEqual(json.loads(put["body"]), dict(to="alex", body="reply", thread="slack:D1:1.2"))
        self.assertEqual(self.state(), "uncertain")
        self.app.cycle()
        self.assertEqual(self.state(), "uncertain")
        self.app.cycle()
        self.relay.assert_called_with(dict(op="status", item=mid))
        self.assertEqual(self.state(), "delivered")

    def test_put_lost_then_rejected_final(self):
        self.send()
        self.relay.side_effect = [dict(items=[]), RelayError(), dict(items=[]), dict(state="rejected")]
        with self.assertRaises(RelayError):
            self.app.cycle()
        self.assertEqual(self.state(), "uncertain")
        self.app.cycle()
        self.assertEqual(self.state(), "failed")
        self.assertEqual([c.args[0]["op"] for c in self.relay.call_args_list], ["poll","put","poll","status"])

    def test_once(self):
        path = self.home.parent / "connector.json"
        path.write_text(json.dumps(self.cfg))
        with patch("synthetics.pennantconnector.Relay", return_value=self.relay) as relay:
            self.relay.return_value = dict(items=[])
            self.assertEqual(self.pc.run(path, once=True), 0)
            relay.assert_called_once_with(self.cfg["relay"], self.cfg["relay_token_file"], "employee")
            self.relay.assert_called_once_with(dict(op="poll"))

    def test_cli_lock_session_and_backoff(self):
        import fcntl
        from synthetics import cli
        path = self.home.parent / "connector.json"
        path.write_text(json.dumps(self.cfg))
        args = ["pennant", "connector", "--config", str(path)]
        with patch.object(self.pc, "Relay", return_value=self.relay), \
                patch.dict("os.environ", SYNTHETICS_SESSION_RUN="trial"), \
                patch("time.sleep", side_effect=KeyboardInterrupt) as sleep:
            self.assertNotEqual(cli.main(args + ["--once"]), 0)
            self.pc.Relay.assert_not_called()
            with patch.dict("os.environ", SYNTHETICS_SESSION_RUN=""):
                with open(self.cfg["key_file"], "rb") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    self.assertNotEqual(cli.main(args + ["--once"]), 0)
                self.relay.assert_not_called()
                self.relay.side_effect = RelayError(429, 60)
                self.assertEqual(cli.main(args), 130)
                sleep.assert_called_once_with(60)
