"""#140: an honest exit from `uncertain`. The operator may drop a message that isn't held ("never send this"),
reconcile refuses a dropped message, outbox_list says who dropped it, and a worker serving again retires its own
stop/pause notices that no adapter ever claimed. Synthetic fixtures only."""

import contextlib
import json
import secrets
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from synthetics import cli
from synthetics.engine import Engine
from synthetics.store import ChannelError, Store


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Morgan", "Noteling maintainer")
        self.key = secrets.token_hex(32)
        self.other = secrets.token_hex(32)
        self.store.channel_register("desk", Store.credential_hash(self.key), ["desk:"], "operator",
                                    routes=["colleague"])
        self.store.channel_register("side", Store.credential_hash(self.other), ["side:"], "operator",
                                    routes=["colleague"])

    def send(self, key, body="hello"):
        return self.store.message_send("colleague", body, key=key)

    def uncertain(self, key, channel=None):
        message = self.send(key)
        channel = channel or self.key
        self.store.channel_claim(channel, message["id"])
        self.store.channel_ack(channel, message["id"], "uncertain")
        return message

    def msg(self, message_id):
        return self.store._find("messages", message_id)

    def listed(self, message_id):
        return [m for m in self.store.outbox_list() if m["id"] == message_id][0]

    def pending_ids(self, key=None):
        return [m["message_id"] for m in self.store.channel_pending(key or self.key)]

    def audits(self, action, record_id):
        return self.store.db.execute("SELECT COUNT(*) FROM audit WHERE action=? AND record_id=?",
                                     (action, record_id)).fetchone()[0]

    def assert_never_sent(self, message_id):
        self.assertTrue(self.msg(message_id)["dropped"])
        self.assertEqual(self.store.delivery_summary(self.msg(message_id)), "failed")
        for key in (self.key, self.other):
            self.assertNotIn(message_id, self.pending_ids(key))
            with self.assertRaises(ChannelError) as caught:
                self.store.channel_claim(key, message_id)
            self.assertEqual(caught.exception.code, "invalid_state")


class T1Uncertain(Base):
    def test_drop_uncertain_is_terminal_and_leaves_the_stuck_list(self):
        message = self.uncertain("u1")
        later = datetime.now(timezone.utc) + timedelta(minutes=11)
        self.assertEqual([i["id"] for i in self.store.outbox_stuck(now=later)["items"]], [message["id"]])
        dropped = self.store.outbox_drop(message["id"], by="david", reason="verified not delivered")
        self.assertTrue(dropped["dropped"])
        self.assert_never_sent(message["id"])
        state = self.msg(message["id"])["channel_states"]["desk"]
        self.assertEqual(state["state"], "failed")
        self.assertEqual(state["reason"], "dropped by the operator: verified not delivered")
        with self.assertRaises(ChannelError) as caught:
            self.store.channel_reconcile(self.key, message["id"], "failed")
        self.assertEqual(caught.exception.code, "invalid_state")
        # Q4: outbox_list says who dropped it, when and why
        item = self.listed(message["id"])
        self.assertEqual(item["delivery"], "failed")
        self.assertEqual(set(item["dropped"]), {"by", "at", "reason"})
        self.assertEqual((item["dropped"]["by"], item["dropped"]["reason"]), ("david", "verified not delivered"))
        # Q4/Lookout: a dropped message is not stuck (Lookout's stuck line reads outbox_stuck)
        self.assertEqual(self.store.outbox_stuck(now=later)["items"], [])
        self.assertEqual(self.audits("message.dropped", message["id"]), 1)
        record = self.msg(message["id"])["drops"][-1]
        self.assertEqual(record["from_states"], {"desk": "uncertain"})
        self.assertNotIn("hold_history", self.msg(message["id"]))


class T2Failed(Base):
    def test_drop_final_failure(self):
        message = self.send("f1")
        self.store.channel_claim(self.key, message["id"])
        self.store.channel_ack(self.key, message["id"], "failed", receipt="no route")
        self.store.outbox_drop(message["id"], by="david", reason="stale")
        self.assert_never_sent(message["id"])
        self.assertEqual(self.msg(message["id"])["channel_states"]["desk"]["receipt"], "no route")

    def test_drop_retryable_failure_is_never_retried(self):
        message = self.send("f2")
        self.store.channel_claim(self.key, message["id"])
        self.store.channel_ack(self.key, message["id"], "failed", retryable=True)
        self.store.outbox_drop(message["id"], by="david", reason="stale")
        state = self.msg(message["id"])["channel_states"]["desk"]
        self.assertEqual(state["state"], "failed")
        self.assertNotIn("retry_after", state)
        self.assert_never_sent(message["id"])


class T3Pending(Base):
    def test_drop_pending_never_claimed(self):
        message = self.send("p1")
        self.assertIn(message["id"], self.pending_ids())
        self.store.outbox_drop(message["id"], by="david", reason="nobody should get this")
        self.assert_never_sent(message["id"])

    def test_drop_message_no_channel_has_seen(self):
        message = self.send("p2")
        self.assertNotIn("channel_states", self.msg(message["id"]))
        self.store.outbox_drop(message["id"], by="david", reason="never")
        self.assert_never_sent(message["id"])


class T4Delivered(Base):
    def test_delivered_on_any_channel_refuses_even_if_another_is_uncertain(self):
        message = self.send("d1")
        self.store.channel_claim(self.other, message["id"])
        self.store.channel_ack(self.other, message["id"], "uncertain")
        self.store.channel_claim(self.key, message["id"])
        self.store.channel_ack(self.key, message["id"], "delivered", receipt="ok")
        self.assertEqual({k: v["state"] for k, v in self.msg(message["id"])["channel_states"].items()},
                         {"desk": "delivered", "side": "uncertain"})
        before = self.msg(message["id"])
        with self.assertRaises(ValueError) as caught:
            self.store.outbox_drop(message["id"], by="david", reason="x")
        self.assertIn("delivered", str(caught.exception))
        self.assertEqual(self.msg(message["id"]), before)
        self.assertEqual(self.audits("message.dropped", message["id"]), 0)


class T5Lease(Base):
    def test_live_lease_refuses_expired_lease_allows(self):
        message = self.send("l1")
        self.store.channel_claim(self.key, message["id"])
        with self.assertRaises(ValueError) as caught:
            self.store.outbox_drop(message["id"], by="david", reason="x")
        self.assertIn("claimed", str(caught.exception))
        self.assertFalse(self.msg(message["id"]).get("dropped"))
        record = self.msg(message["id"])
        record["channel_states"]["desk"]["lease_until"] = "2000-01-01T00:00:00.000000Z"
        with self.store._tx():
            self.store._save("messages", record, "test.expire")
        self.store.outbox_drop(message["id"], by="david", reason="lease ran out")
        self.assert_never_sent(message["id"])
        self.assertEqual(self.msg(message["id"])["drops"][-1]["from_states"], {"desk": "claimed"})


class T6Operator(Base):
    def test_employee_session_cannot_drop(self):
        message = self.uncertain("o1")
        run = self.store.run_begin()
        bound = Store(self.home, run_id=run["id"])
        self.addCleanup(bound.close)
        with self.assertRaises(ValueError):
            bound.outbox_drop(message["id"], by="morgan", reason="mine")
        self.assertFalse(self.msg(message["id"]).get("dropped"))

    def test_reason_and_by_required_and_no_second_drop(self):
        message = self.uncertain("o2")
        for by, reason in (("david", ""), ("david", None), ("", "r")):
            with self.assertRaises((ValueError, TypeError)):
                self.store.outbox_drop(message["id"], by=by, reason=reason)
        self.assertFalse(self.msg(message["id"]).get("dropped"))
        self.store.outbox_drop(message["id"], by="david", reason="r")
        with self.assertRaises(ValueError) as caught:
            self.store.outbox_drop(message["id"], by="david", reason="again")
        self.assertIn("already dropped", str(caught.exception))
        self.assertEqual(len(self.msg(message["id"])["drops"]), 1)


class T7Held(Base):
    def test_held_drop_unchanged(self):
        message = self.uncertain("h1")
        self.assertEqual(self.store.outbox_hold_unfinished("restored"), [message["id"]])
        self.store.outbox_drop(message["id"], by="david", reason="sent before loss")
        record = self.msg(message["id"])
        self.assertNotIn("drops", record)
        self.assertNotIn("held", record)
        history = record["hold_history"]
        self.assertEqual(len(history), 1)
        self.assertEqual({k: history[0][k] for k in ("reason", "released_by", "outcome", "drop_reason")},
                         dict(reason="restored", released_by="david", outcome="dropped",
                              drop_reason="sent before loss"))
        self.assertEqual(record["channel_states"]["desk"]["reason"], "dropped after restore: sent before loss")
        item = self.listed(message["id"])
        self.assertEqual(item["dropped"], dict(by="david", at=history[0]["released_at"], reason="sent before loss"))

    def test_release_of_unheld_still_refused(self):
        message = self.uncertain("h2")
        with self.assertRaises(ValueError) as caught:
            self.store.outbox_release(message["id"], by="david")
        self.assertIn("not held", str(caught.exception))


class T8Reconcile(Base):
    def check(self, message_id):
        before = self.msg(message_id)
        for outcome in ("failed", "delivered"):
            with self.assertRaises(ChannelError) as caught:
                self.store.channel_reconcile(self.key, message_id, outcome)
            self.assertEqual(caught.exception.code, "invalid_state")
            self.assertIn("dropped", str(caught.exception))
        after = self.msg(message_id)
        self.assertEqual(after, before)
        self.assertNotIn("reconciled:failed", [d.get("status") for d in after.get("deliveries") or []])

    def test_reconcile_refuses_operator_drop(self):
        message = self.uncertain("r1")
        self.store.outbox_drop(message["id"], by="david", reason="r")
        self.check(message["id"])

    def test_reconcile_refuses_restore_drop(self):  # Finding A
        message = self.uncertain("r2")
        self.store.outbox_hold_unfinished("restored")
        self.store.outbox_drop(message["id"], by="david", reason="r")
        self.check(message["id"])


class Brain:
    def __init__(self):
        self.contexts = []

    def run(self, context):
        self.contexts.append(context)
        return SimpleNamespace(summary="ok", cost=0.0)


class T9RetireStopNotices(Base):
    def test_first_session_drops_own_unclaimed_stop_notices_only(self):
        stop = cli._queue_stop_alert(self.home, "boom", 3, "colleague")
        pause = self.store.message_send("colleague", "Worker restarted after ...", key="worker-failure-pause-run-x")
        sent_stop = self.uncertain("worker-stop-run-old")  # may have reached someone: operator's call
        retried = self.send("worker-stop-run-retry")
        self.store.channel_claim(self.key, retried["id"])
        self.store.channel_ack(self.key, retried["id"], "failed", retryable=True)  # was claimed once
        ordinary = self.send("worker-stopped-talk", body="I stopped by")  # not one of our keys
        other_key = self.send("note-worker-stop-x")
        count = len(self.store.outbox_list())
        self.store.feed("david", "hello again", external_id="e1")
        brain = Brain()
        updates = []
        Engine(self.home, brain, on_update=updates.append).run(max_turns=1)
        self.assertEqual(len(brain.contexts), 1)
        for message in (stop, pause):
            record = self.msg(message["id"])
            self.assertTrue(record["dropped"], message["id"])
            drop = record["drops"][-1]
            self.assertEqual(drop["by"], "worker")
            self.assertIn("worker serving again", drop["reason"])
            self.assertEqual(self.audits("message.dropped", message["id"]), 1)
        for message in (sent_stop, retried, ordinary, other_key):
            self.assertFalse(self.msg(message["id"]).get("dropped"), message["id"])
        self.assertEqual(self.store.delivery_summary(self.msg(sent_stop["id"])), "uncertain")
        self.assertEqual(len(self.store.outbox_list()), count)  # no new message to anyone
        self.assertIn("stop_notices_dropped", [u.get("type") for u in updates])

    def test_retire_is_operator_only_and_idempotent(self):
        stop = cli._queue_stop_alert(self.home, "boom", 3, "colleague")
        self.assertEqual(self.store.outbox_retire_stop_notices("serving"), [stop["id"]])
        self.assertEqual(self.store.outbox_retire_stop_notices("serving"), [])
        run = self.store.run_begin()
        bound = Store(self.home, run_id=run["id"])
        self.addCleanup(bound.close)
        with self.assertRaises(ValueError):
            bound.outbox_retire_stop_notices("x")


class T10Race(Base):
    def test_claim_after_drop_refused(self):
        message = self.send("c1")
        self.store.outbox_drop(message["id"], by="david", reason="r")
        with self.assertRaises(ChannelError) as caught:
            self.store.channel_claim(self.key, message["id"])
        self.assertEqual(caught.exception.code, "invalid_state")

    def test_drop_under_live_lease_refused(self):
        message = self.send("c2")
        self.store.channel_claim(self.key, message["id"])
        with self.assertRaises(ValueError):
            self.store.outbox_drop(message["id"], by="david", reason="r")
        self.assertEqual(self.msg(message["id"])["channel_states"]["desk"]["state"], "claimed")

    def test_claim_landing_just_before_the_drop_transaction_wins(self):
        """C1: the checks read the message inside the drop's own transaction, so a claim committed right
        before it is seen (refused), and the drop never overwrites the adapter's claim."""
        message = self.send("c3")
        adapter = Store(self.home)
        self.addCleanup(adapter.close)
        original = self.store._tx

        @contextlib.contextmanager
        def racing_tx():
            if not getattr(racing_tx, "done", False):
                racing_tx.done = True
                adapter.channel_claim(self.key, message["id"])
            with original():
                yield

        self.store._tx = racing_tx
        try:
            with self.assertRaises(ValueError):
                self.store.outbox_drop(message["id"], by="david", reason="r")
        finally:
            self.store._tx = original
        record = self.msg(message["id"])
        self.assertFalse(record.get("dropped"))
        self.assertEqual(record["channel_states"]["desk"]["state"], "claimed")


if __name__ == "__main__":
    unittest.main()
