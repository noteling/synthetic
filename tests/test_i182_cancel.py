"""#182: a closed question (withdrawn, answered, answered by proxy, click expired) cancels its still-undelivered
outbox message, so a route that recovers later never asks the human something already settled. A live claim and an
uncertain outcome are left alone and reported; later exits end final failed, never pending. Synthetic fixtures."""

import secrets
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from synthetics.mcp import TOOLS
from synthetics.store import ChannelError, Store
from synthetics.telegram import OutboxDelivery
from tests.test_telegram import _MockClient, _paired_state


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Morgan", "Maintainer")
        self.key, self.other = secrets.token_hex(32), secrets.token_hex(32)
        self.store.channel_register("desk", Store.credential_hash(self.key), ["desk:"], "operator",
                                    routes=["colleague"])
        self.store.channel_register("side", Store.credential_hash(self.other), ["side:"], "operator",
                                    routes=["colleague"])
        self.work = self.store.work_put("Needs an answer")

    def ask(self, key="q1", to="colleague"):
        return self.store.question_ask(to, "Approve?", work_id=self.work["id"], key=key)

    def msg(self, question):
        return self.store._find("messages", question["message_id"])

    def pending_ids(self, key):
        return [m["message_id"] for m in self.store.channel_pending(key)]

    def assert_never_sent(self, question):
        message_id = question["message_id"]
        for key in (self.key, self.other):
            self.assertNotIn(message_id, self.pending_ids(key))
            with self.assertRaises(ChannelError) as caught:
                self.store.channel_claim(key, message_id)
            self.assertEqual(caught.exception.code, "invalid_state")
            self.assertIn("cancelled: question %s" % question["id"], str(caught.exception))

    def stuck_ids(self):
        later = datetime.now(timezone.utc) + timedelta(minutes=11)
        return [i["id"] for i in self.store.outbox_stuck(now=later)["items"]]

    def audits(self, action, record_id):
        return self.store.db.execute("SELECT COUNT(*) FROM audit WHERE action=? AND record_id=?",
                                     (action, record_id)).fetchone()[0]


class T1Pending(Base):
    def test_withdraw_pending_cancels_every_route(self):
        q = self.ask()
        self.assertIn(q["message_id"], self.stuck_ids())
        closed = self.store.question_close(q["id"], "obsolete")
        self.assertEqual(closed["outbox"], dict(message_id=q["message_id"], outcome="cancelled",
                                                channels={"desk": "failed", "side": "failed"}))
        message = self.msg(q)
        record = message["cancelled"]
        self.assertEqual((record["question_id"], record["reason"], record["by"]),
                         (q["id"], "question %s withdrawn: obsolete" % q["id"], None))
        self.assertEqual(record["from_states"], {"desk": "pending", "side": "pending"})
        self.assertEqual(message["channel_states"]["desk"]["reason"],
                         "cancelled: question %s withdrawn: obsolete" % q["id"])
        self.assertEqual(self.store.delivery_summary(message), "failed")
        self.assertFalse(Store._unfinished(message))
        self.assert_never_sent(q)
        self.assertNotIn(q["message_id"], self.stuck_ids())
        self.assertEqual(self.store.question_list(status="withdrawn")[0]["outbox"]["outcome"], "cancelled")
        self.assertEqual(self.audits("message.cancelled", q["message_id"]), 1)

    def test_unrouted_question_is_cancelled_and_leaves_the_problems(self):
        # Today's noteling-manager rows: questions to a recipient no channel routes (no channel state at all).
        q = self.ask(to="nobody-routes-this")
        later = datetime.now(timezone.utc) + timedelta(minutes=11)
        self.assertEqual(self.store.outbox_stuck(now=later)["problems"]["no_route"], 1)
        closed = self.store.question_close(q["id"], "obsolete")
        self.assertEqual(closed["outbox"], dict(message_id=q["message_id"], outcome="cancelled", channels={}))
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "failed")
        self.assertEqual(self.store.outbox_stuck(now=later)["problems"]["no_route"], 0)
        self.assertNotIn(q["message_id"], self.stuck_ids())

    def test_a_route_added_later_never_sends_it(self):
        q = self.ask(to="nobody-routes-this")
        self.store.question_close(q["id"], "obsolete")
        late = secrets.token_hex(32)
        self.store.channel_register("late", Store.credential_hash(late), ["late:"], "operator",
                                    routes=["nobody-routes-this"])
        self.assertNotIn(q["message_id"], self.pending_ids(late))
        with self.assertRaises(ChannelError) as caught:
            self.store.channel_claim(late, q["message_id"])
        self.assertIn("cancelled: question %s" % q["id"], str(caught.exception))
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "failed")
        self.assertFalse(Store._unfinished(self.msg(q)))
        self.assertEqual(self.store.outbox_hold_unfinished("restored"), [])

    def test_retry_wait_is_pending_and_cancelled(self):
        q = self.ask()
        self.store.channel_claim(self.key, q["message_id"])
        self.store.channel_ack(self.key, q["message_id"], "failed", retryable=True)
        self.assertEqual(self.msg(q)["channel_states"]["desk"]["state"], "pending")
        self.store.question_close(q["id"], "obsolete")
        state = self.msg(q)["channel_states"]["desk"]
        self.assertEqual(state["state"], "failed")
        self.assertNotIn("retry_after", state)

    def test_mcp_text_tells_the_employee_what_the_outcome_means(self):
        text = next(t for t in TOOLS if t["name"] == "question_close")["description"]
        self.assertIn("outbox.outcome", text)
        self.assertIn("send them a short note yourself", text)


class T2LiveClaim(Base):
    def claimed_then_withdrawn(self):
        q = self.ask()
        self.store.channel_claim(self.key, q["message_id"])
        closed = self.store.question_close(q["id"], "obsolete")
        self.assertEqual(closed["outbox"]["outcome"], "in_flight")
        self.assertEqual(closed["outbox"]["channels"], {"desk": "claimed", "side": "failed"})
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "pending")  # a live claim stays explicit
        self.assertTrue(Store._unfinished(self.msg(q)))
        return q

    def test_ack_delivered_stays_delivered(self):
        q = self.claimed_then_withdrawn()
        self.assertEqual(self.store.channel_ack(self.key, q["message_id"], "delivered", receipt="r1"),
                         ("recorded", "delivered"))
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "delivered")

    def test_retryable_failure_is_final(self):
        q = self.claimed_then_withdrawn()
        self.assertEqual(self.store.channel_ack(self.key, q["message_id"], "failed", retryable=True),
                         ("recorded", "failed"))
        state = self.msg(q)["channel_states"]["desk"]
        self.assertNotIn("retry_after", state)
        self.assertIn("cancelled: question %s" % q["id"], state["reason"])
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "failed")
        self.assert_never_sent(q)

    def test_ack_uncertain_stays_uncertain(self):
        q = self.claimed_then_withdrawn()
        self.store.channel_ack(self.key, q["message_id"], "uncertain")
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "uncertain")
        self.assertIn(q["message_id"], self.stuck_ids())

    def test_expired_claim_is_reported_uncertain(self):
        q = self.ask()
        self.store.channel_claim(self.key, q["message_id"])
        message = self.msg(q)
        message["channel_states"]["desk"]["lease_until"] = "2000-01-01T00:00:00.000000Z"
        self.store._save("messages", message, "test.expire")
        self.assertEqual(self.store.question_close(q["id"], "obsolete")["outbox"]["outcome"], "uncertain")
        self.assertEqual(self.msg(q)["channel_states"]["desk"]["state"], "claimed")


class T3Uncertain(Base):
    def uncertain_then_withdrawn(self):
        q = self.ask()
        self.store.channel_claim(self.key, q["message_id"])
        self.store.channel_ack(self.key, q["message_id"], "uncertain")
        closed = self.store.question_close(q["id"], "obsolete")
        self.assertEqual(closed["outbox"]["outcome"], "uncertain")
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "uncertain")
        self.assertIn(q["message_id"], self.stuck_ids())
        return q

    def test_reconcile_failed_is_final(self):
        q = self.uncertain_then_withdrawn()
        self.assertEqual(self.store.channel_reconcile(self.key, q["message_id"], "failed", note="checked"),
                         ("recorded", "failed"))
        self.assertEqual(self.store.channel_reconcile(self.key, q["message_id"], "failed", note="checked"),
                         ("duplicate", "failed"))
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "failed")
        self.assertNotIn(q["message_id"], self.stuck_ids())
        self.assert_never_sent(q)
        with self.assertRaises(ChannelError) as caught:  # no "retry a failed message" for a cancelled one
            self.store.channel_reconcile(self.key, q["message_id"], "failed", receipt="again")
        self.assertEqual(caught.exception.code, "invalid_state")

    def test_reconcile_delivered_is_delivered(self):
        q = self.uncertain_then_withdrawn()
        self.assertEqual(self.store.channel_reconcile(self.key, q["message_id"], "delivered", receipt="r"),
                         ("recorded", "delivered"))
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "delivered")


class T4DeliveredElsewhere(Base):
    def test_delivered_on_one_channel_cancels_the_other(self):
        q = self.ask()
        self.store.channel_claim(self.key, q["message_id"])
        self.store.channel_ack(self.key, q["message_id"], "delivered", receipt="r1")
        closed = self.store.question_close(q["id"], "obsolete")
        self.assertEqual(closed["outbox"]["outcome"], "delivered")
        self.assertEqual(self.msg(q)["channel_states"]["side"]["state"], "failed")
        self.assertIn("cancelled", self.msg(q))
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "delivered")

    def test_delivered_everywhere_writes_no_record(self):
        solo = secrets.token_hex(32)
        self.store.channel_register("solo", Store.credential_hash(solo), ["solo:"], "operator", routes=["only"])
        q = self.ask(to="only")
        self.store.channel_claim(solo, q["message_id"])
        self.store.channel_ack(solo, q["message_id"], "delivered", receipt="r1")
        closed = self.store.question_close(q["id"], "obsolete")
        self.assertEqual(closed["outbox"], dict(message_id=q["message_id"], outcome="delivered",
                                                channels={"solo": "delivered"}))
        self.assertNotIn("cancelled", self.msg(q))
        self.assertEqual(self.audits("message.cancelled", q["message_id"]), 0)


class T5Held(Base):
    def test_held_message_is_cancelled_and_release_cannot_send_it(self):
        q = self.ask()
        self.assertEqual(self.store.outbox_hold_unfinished("restored"), [q["message_id"]])
        self.assertEqual(self.store.question_close(q["id"], "obsolete")["outbox"]["outcome"], "cancelled")
        self.assertTrue(self.msg(q)["held"])
        self.store.outbox_release(q["message_id"], by="david")
        self.assert_never_sent(q)


class T6ClickExpiry(Base):
    def test_click_expiry_withdraw_cancels(self):
        from synthetics import click
        q = self.ask()
        question = self.store._get("questions", q["id"])
        question["click_id"] = "click-x"
        self.store._save("questions", question, "test.click")
        record = dict(id="click-x", question_id=q["id"], state="asked")
        with self.store._tx():
            click._finish(self.store, record, "expired", "nobody answered")
        withdrawn = self.store._get("questions", q["id"])
        self.assertEqual((withdrawn["status"], withdrawn["outbox"]["outcome"]), ("withdrawn", "cancelled"))
        self.assertEqual(self.msg(q)["cancelled"]["reason"], "question %s withdrawn: click request expired" % q["id"])
        self.assert_never_sent(q)


class T7Answered(Base):
    def test_correlated_answer_cancels_the_other_route(self):
        q = self.ask()
        self.store.feed("colleague", "Yes.", reply_to=q["id"], external_id="a1")
        answered = self.store._get("questions", q["id"])
        self.assertEqual((answered["status"], answered["outbox"]["outcome"]), ("answered", "cancelled"))
        self.assertEqual(self.msg(q)["cancelled"]["reason"], "question %s answered" % q["id"])
        self.assert_never_sent(q)

    def test_resolve_cancels(self):
        q = self.ask()
        event = self.store.feed("colleague", "Yes, about that.", external_id="a2")
        self.store.question_resolve(q["id"], event["id"])
        self.assertEqual(self.store._get("questions", q["id"])["outbox"]["outcome"], "cancelled")
        self.assert_never_sent(q)

    def test_proxy_close_cancels(self):
        q = self.ask()
        event = self.store.feed("someone-else", "They said yes.", external_id="a3")
        closed = self.store.question_close(q["id"], "Codex answered for them", event_id=event["id"])
        self.assertEqual(closed["status"], "answered_by_proxy")
        self.assertEqual(closed["outbox"]["outcome"], "cancelled")
        self.assertEqual(self.msg(q)["cancelled"]["reason"],
                         "question %s answered by proxy: Codex answered for them" % q["id"])
        self.assert_never_sent(q)


class T8Drop(Base):
    def test_drop_of_a_cancelled_message_is_refused(self):
        q = self.ask()
        self.store.question_close(q["id"], "obsolete")
        with self.assertRaises(ValueError) as caught:
            self.store.outbox_drop(q["message_id"], by="david", reason="stale")
        self.assertIn("is already cancelled: question %s withdrawn: obsolete" % q["id"], str(caught.exception))
        self.assertNotIn("dropped", self.msg(q))

    def test_closing_after_an_operator_drop_keeps_the_drop_record(self):
        q = self.ask()
        self.store.outbox_drop(q["message_id"], by="david", reason="stale")
        closed = self.store.question_close(q["id"], "obsolete")
        self.assertEqual(closed["outbox"]["outcome"], "already_failed")
        self.assertNotIn("cancelled", self.msg(q))
        self.assertEqual(self.audits("message.cancelled", q["message_id"]), 0)

    def test_drop_still_settles_an_uncertain_cancelled_message(self):
        q = self.ask()
        self.store.channel_claim(self.key, q["message_id"])
        self.store.channel_ack(self.key, q["message_id"], "uncertain")
        self.store.question_close(q["id"], "obsolete")
        self.assertTrue(self.store.outbox_drop(q["message_id"], by="david", reason="verified")["dropped"])
        self.assertEqual(self.store.delivery_summary(self.msg(q)), "failed")


class T9TelegramWithoutCredential(Base):
    def test_credential_less_pass_skips_cancelled_and_dropped(self):
        state = _paired_state(self.temp.name)
        state.outbox_baseline_at = ""
        state.save()
        q = self.store.question_ask("david", "Approve?", key="tq")
        dropped = self.store.message_send("david", "stale", key="tm")
        self.store.outbox_drop(dropped["id"], by="david", reason="stale")
        live = self.store.message_send("david", "still wanted", key="tl")
        self.store.question_close(q["id"], "obsolete")
        self.assertTrue(self.store._find("messages", q["message_id"])["cancelled"])
        client = _MockClient()
        attempted = OutboxDelivery(state, "david", client).process_outbox(self.store)
        self.assertEqual(attempted, [live["id"]])
        self.assertEqual(len(client.calls), 1)


class T10NoMessage(Base):
    def test_missing_message_is_outcome_none(self):
        q = self.ask()
        question = self.store._get("questions", q["id"])
        question["message_id"] = "message-gone"
        self.store._save("questions", question, "test.gone")
        closed = self.store.question_close(q["id"], "obsolete")
        self.assertEqual((closed["status"], closed["outbox"]), ("withdrawn", dict(
            message_id="message-gone", outcome="none", channels={})))


if __name__ == "__main__":
    unittest.main()
