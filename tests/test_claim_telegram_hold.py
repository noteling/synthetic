"""Claim C2 (d2 follow-up, Codex event-718f63ed): the Telegram adapter's own outbox pass never sends a follow-up
that waits for the claims coordinator (`awaiting_claim`), with or without a channel credential; once the coordinator
grants it, the next pass sends it."""

import tempfile
import unittest

from synthetics import requestclaims as rc
from synthetics.telegram import OutboxDelivery
from tests.test_request_claims_remote import KEY, RemoteBase
from tests.test_telegram import _MockClient, _paired_state


class TelegramHoldTest(RemoteBase):
    def setUp(self):
        super().setUp()
        self.ttmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.ttmp.cleanup)

    def adapter(self, credential=None):
        state = _paired_state(self.ttmp.name)
        state.outbox_baseline_at = ""
        state.save()
        client = _MockClient()
        return OutboxDelivery(state, "david", client, credential=credential), client

    def held(self):
        self.via()
        ev = self.feed("b")
        sent = self.send("b", [ev], reply=ev["id"])
        self.assertTrue(self.message("b", sent["id"]).get("awaiting_claim"))
        return sent

    def test_legacy_pass_skips_a_held_follow_up(self):
        # No credential: no channel claim refuses the row, so the skip is the only guard.
        sent = self.held()
        free = self.send("b", [], body="Unrelated note.")
        out, client = self.adapter()
        self.assertEqual(out.process_outbox(self.homes["b"]), [free["id"]])
        self.assertEqual([c["text"] for c in client.calls if "On it." in c["text"]], [])
        self.assertIsNone(out.state.get_delivery(sent["id"]))

    def test_credentialed_pass_skips_a_held_follow_up(self):
        sent = self.held()
        out, client = self.adapter(credential=KEY)
        self.assertEqual(out.process_outbox(self.homes["b"]), [])
        self.assertEqual(client.calls, [])
        self.assertIsNone(out.state.get_delivery(sent["id"]))
        self.assertTrue(self.message("b", sent["id"]).get("awaiting_claim"))

    def test_granted_follow_up_is_sent_on_the_next_pass(self):
        sent = self.held()
        out, client = self.adapter()
        self.assertEqual(out.process_outbox(self.homes["b"]), [])
        _line, answer, _result = self.hop("b")
        self.assertEqual(answer["result"], "granted")
        self.assertNotIn("awaiting_claim", self.message("b", sent["id"]))
        self.assertEqual(out.process_outbox(self.homes["b"]), [sent["id"]])
        self.assertEqual(len(client.calls), 1)
        self.assertIn("On it.", client.calls[0]["text"])
        self.assertTrue(rc.via(self.homes["b"]))


if __name__ == "__main__":
    unittest.main()
