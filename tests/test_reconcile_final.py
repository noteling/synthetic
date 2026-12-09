"""Relay P0 r1 S5 (synthetics-relay issue #12): `channel reconcile --outcome failed --final` (feature
`reconcile.final`).

Until now `reconcile failed` always returned the message to pending, so a relay message that expired unread (or was
rejected) was resent as a new envelope every 7 days, forever, and the sender never heard of it. With `--final` the
channel says "this will never be delivered": the message ends final `failed` (no resend) and the sending employee
gets ONE inbox notice (kind delivery_failed, from the runtime), keyed per message so no repeat can notify twice.
Without `--final` nothing changes.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synthetics.store import ChannelError, Store

ROOT = Path(__file__).resolve().parents[1]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.home = base / "home"
        self.key = base / "relay.key"
        self.key.write_text("r" * 40 + "\n")
        self.key.chmod(0o600)
        with Store(self.home) as store:
            store.initialize("Rowan", "maintainer")
        self.env = {k: v for k, v in os.environ.items() if k != "SYNTHETICS_SESSION_RUN"}
        self.env["PYTHONPATH"] = str(ROOT)
        out = self.cli("channel", "register", "relay", "--source-prefix", "relay:", "--key-file", str(self.key),
                       "--route", "vesper")
        self.assertEqual(out.returncode, 0, out.stderr)

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *args, stdin=None):
        return subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.home)] + list(args),
                              input=stdin, capture_output=True, text=True, env=self.env, timeout=60)

    def contract(self, command, *args, lines=None):
        stdin = "".join(json.dumps(item) + "\n" for item in lines) if lines is not None else None
        out = self.cli("channel", command, "--key-file", str(self.key), *args, stdin=stdin)
        rows = [json.loads(text) for text in out.stdout.split("\n") if text.strip()]
        return out.returncode, rows, out

    def uncertain_message(self, key, work=True):
        with Store(self.home) as store:
            work_id = store.work_put(title="tell vesper", key="w-" + key)["id"] if work else None
            message = store.message_send("vesper", "hello " + key, key=key, work_id=work_id)
        mid = message["id"]
        self.contract("claim", "--message", mid)
        _, rows, _ = self.contract("ack", lines=[{"v": 1, "message_id": mid, "outcome": "uncertain"}])
        self.assertEqual(rows[0]["state"], "uncertain", rows)
        return mid, work_id

    def reconcile(self, mid, *extra, outcome="failed"):
        return self.contract("reconcile", "--message", mid, "--outcome", outcome, *extra)

    def state(self, mid):
        with Store(self.home) as store:
            return store._get("messages", mid)["channel_states"]["relay"]

    def notices(self, mid=None):
        with Store(self.home) as store:
            events = [json.loads(row["data"]) for row in store.db.execute("SELECT data FROM events ORDER BY rowid")]
        found = [e for e in events if e.get("kind") == "delivery_failed"]
        return [e for e in found if e.get("message_id") == mid] if mid is not None else found

    def pending_ids(self):
        _, rows, _ = self.contract("pending")
        return [row["message_id"] for row in rows]

    def assert_one(self, rows, out, result, state):
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual((rows[0]["result"], rows[0]["state"]), (result, state), rows)


class FeatureTests(Base):
    def test_version_lists_reconcile_final(self):
        out = self.cli("channel", "version")
        self.assertIn("reconcile.final", json.loads(out.stdout)["features"])

    def test_help_names_the_flag(self):
        out = self.cli("channel", "reconcile", "--help")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("--final", out.stdout)


class FinalTests(Base):
    def test_final_failed_ends_the_message_and_notifies_once(self):
        mid, work_id = self.uncertain_message("m1")
        code, rows, out = self.reconcile(mid, "--final", "--note", "relay expired")
        self.assert_one(rows, out, "recorded", "failed")
        state = self.state(mid)
        self.assertEqual(state["state"], "failed")
        self.assertIs(state["reconciled"]["final"], True)
        self.assertEqual(state["reconciled"]["note"], "relay expired")
        self.assertNotIn(mid, self.pending_ids())          # never resent
        notices = self.notices(mid)
        self.assertEqual(len(notices), 1, notices)
        notice = notices[0]
        self.assertEqual((notice["sender"], notice["source"], notice["external_id"]),
                         ("runtime", "runtime", "delivery-failed:" + mid))
        self.assertEqual(notice["work_id"], work_id)
        self.assertEqual(notice["channel"], "relay")
        for text in (mid, "vesper", "relay expired", "not be resent"):
            self.assertIn(text, notice["body"])
        with Store(self.home) as store:
            self.assertEqual(store.delivery_summary(store._get("messages", mid)), "failed")
            pending = [e["id"] for e in store.event_pending()]
        self.assertIn(notice["id"], pending)                # it wakes the employee like any new input

    def test_repeat_is_duplicate_and_does_not_notify_again(self):
        mid, _ = self.uncertain_message("m2")
        self.reconcile(mid, "--final", "--note", "relay expired")
        code, rows, out = self.reconcile(mid, "--final", "--note", "relay expired")
        self.assert_one(rows, out, "duplicate", "failed")
        self.assertEqual(len(self.notices(mid)), 1)

    def test_without_final_behaviour_is_unchanged(self):
        mid, _ = self.uncertain_message("m3")
        code, rows, out = self.reconcile(mid, "--note", "relay unknown")
        self.assert_one(rows, out, "recorded", "pending")
        self.assertNotIn("final", self.state(mid)["reconciled"])
        self.assertIn(mid, self.pending_ids())
        self.assertEqual(self.notices(), [])

    def test_final_only_with_failed(self):
        mid, _ = self.uncertain_message("m4")
        code, rows, out = self.reconcile(mid, "--final", "--receipt", "relay:t:e1", outcome="delivered")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "bad_line"), rows)
        self.assertEqual(self.state(mid)["state"], "uncertain")
        self.assertNotIn("reconciled", self.state(mid))
        self.assertEqual(self.notices(), [])

    def test_final_from_a_retryable_failed_state(self):
        """A message a channel acked `failed` (retryable -> pending) is not reconcilable; one acked failed
        non-retryable is final failed already and reconcile --final on it records the decision and notifies."""
        with Store(self.home) as store:
            mid = store.message_send("vesper", "hi", key="m5")["id"]
        self.contract("claim", "--message", mid)
        self.contract("ack", lines=[{"v": 1, "message_id": mid, "outcome": "failed", "retryable": False}])
        self.assertEqual(self.state(mid)["state"], "failed")
        code, rows, out = self.reconcile(mid, "--final", "--note", "relay rejected: no_route")
        self.assert_one(rows, out, "recorded", "failed")
        self.assertEqual(len(self.notices(mid)), 1)
        self.assertNotIn(mid, self.pending_ids())

    def test_reopened_then_final_again_does_not_notify_twice(self):
        """A plain reconcile failed still re-opens a final failed (contract §4); ending it final again later
        is recorded but the employee already knows: one notice per message, ever."""
        mid, _ = self.uncertain_message("m6")
        self.reconcile(mid, "--final", "--note", "relay expired")
        code, rows, out = self.reconcile(mid, "--note", "operator retry")
        self.assert_one(rows, out, "recorded", "pending")
        self.contract("claim", "--message", mid)
        self.contract("ack", lines=[{"v": 1, "message_id": mid, "outcome": "uncertain"}])
        code, rows, out = self.reconcile(mid, "--final", "--note", "relay expired again")
        self.assert_one(rows, out, "recorded", "failed")
        self.assertEqual(len(self.notices(mid)), 1)

    def test_no_work_link_is_fine(self):
        mid, _ = self.uncertain_message("m7", work=False)
        self.reconcile(mid, "--final")
        notice = self.notices(mid)[0]
        self.assertIsNone(notice["work_id"])
        self.assertIn("no reason given", notice["body"])

    def test_long_note_is_bounded_in_the_notice(self):
        mid, _ = self.uncertain_message("m8")
        note = "x" * 5000
        self.reconcile(mid, "--final", "--note", note)
        self.assertEqual(self.state(mid)["reconciled"]["note"], note)    # the record keeps it whole
        body = self.notices(mid)[0]["body"]
        self.assertLess(len(body), 1200)
        self.assertNotIn(note, body)

    def test_cancelled_question_ends_failed_without_notice(self):
        """The employee closed the question itself (#182): reconcile --final settles it, no notice."""
        with Store(self.home) as store:
            question = store.question_ask("vesper", "ok?", key="q1")
        mid = question["message_id"]
        self.contract("claim", "--message", mid)
        self.contract("ack", lines=[{"v": 1, "message_id": mid, "outcome": "uncertain"}])
        with Store(self.home) as store:
            store.question_close(question["id"], "obsolete")
        code, rows, out = self.reconcile(mid, "--final", "--note", "relay expired")
        self.assert_one(rows, out, "recorded", "failed")
        self.assertEqual(self.notices(), [])

    def test_dropped_message_is_refused(self):
        mid, _ = self.uncertain_message("m9")
        with Store(self.home) as store:
            store.outbox_drop(mid, "operator", "verified not delivered")
        code, rows, out = self.reconcile(mid, "--final")
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "invalid_state"), rows)
        self.assertEqual(self.notices(), [])


class StoreApiTests(Base):
    def test_store_keyword_and_system_kind(self):
        mid, _ = self.uncertain_message("s1")
        with Store(self.home) as store:
            self.assertEqual(store.channel_reconcile("r" * 40, mid, "failed", note="relay expired", final=True),
                             ("recorded", "failed"))
            with self.assertRaises(ChannelError) as caught:
                store.channel_reconcile("r" * 40, mid, "delivered", final=True)
            self.assertEqual(caught.exception.code, "bad_line")
            # the notice is the runtime's input: it can never verify evidence
            self.assertIn("delivery_failed", Store.SYSTEM_EVENT_KINDS)


if __name__ == "__main__":
    unittest.main()
