"""relay-answer slice 1: G1 settle a relay link (relay_owed stops), G2 a late Telegram v1 Reply names our message,
G2b the bot tells the human once that the question was already closed (Codex event-17f1be34)."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from synthetics import doctor
from synthetics.mcp import METHODS, validate_arguments
from synthetics.store import Store
from synthetics.telegram import TelegramAdapter, TelegramChannelState, UpdateProcessor

NOTICE = "That question was already closed, so your reply went to %s as a normal message."


def relayed_body(sender, msg_id, question_id, to):
    return ("from: %s\nmessage-id: %s\nquestion-id: %s\nto: %s\nwork-id: -\nsent-at: 2026-11-18T10:00:00Z\n\n---\n\n"
            "Can I get a writable checkout?" % (sender, msg_id, question_id, to))


class SettleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.mgr = Store(root / "manager")
        self.addCleanup(self.mgr.close)
        self.mgr.initialize("Codex", "manager")
        self.rowan = Store(root / "rowan")
        self.addCleanup(self.rowan.close)
        self.rowan.initialize("Rowan", "maintainer")
        self.rowan_id = self.rowan.identity()["id"]
        self.key = "k" * 64
        self.mgr.channel_register("fieldpost", Store.credential_hash(self.key), ["fieldpost"], "test",
                                  routes=[self.rowan_id])
        self.rq = self.rowan.question_ask("codex-manager", "Writable checkout?", key="rq")
        self.rq2 = self.rowan.question_ask("codex-manager", "And a second disk?", key="rq2")
        for n, q in enumerate((self.rq, self.rq2)):
            self.mgr.feed(self.rowan_id, relayed_body(self.rowan_id, q["message_id"], q["id"], "codex-manager"),
                          source="fieldpost", external_id="m%d" % n, credential=self.key)
        self.dq = self.mgr.question_ask("david", "Rowan asks two things; OK?", key="dq",
                                        relays=[self.rq["id"], self.rq2["id"]])
        self.mgr.feed("david", "Yes to both.", reply_to=self.dq["id"], external_id="d1")

    def owed(self):
        return sorted(o["question_id"] for o in self.mgr.relay_owed())

    def audits(self, action):
        return [json.loads(r["data"]) for r in self.mgr.db.execute(
            "SELECT data FROM audit WHERE action=? ORDER BY seq", (action,))]

    def test_t1_settled_link_leaves_relay_owed_snapshot_and_docket(self):
        self.assertEqual(self.owed(), sorted([self.rq["id"], self.rq2["id"]]))
        self.mgr.question_relays(self.dq["id"], settle=[self.rq["id"]], reason="Rowan closed it; told directly")
        self.assertEqual(self.owed(), [self.rq2["id"]])
        self.assertEqual([o["question_id"] for o in self.mgr.context()["relay_owed"]], [self.rq2["id"]])
        self.assertEqual([o["question_id"] for o in self.mgr.docket(person="david")["relay_owed"]], [self.rq2["id"]])

    def test_t2_unsettled_sibling_still_owed_until_its_reply(self):
        self.mgr.question_relays(self.dq["id"], settle=[self.rq2["id"]], reason="asker withdrew")
        self.assertEqual(self.owed(), [self.rq["id"]])
        self.mgr.message_send(self.rowan_id, "David says yes.", key="r", in_reply_to=self.rq["id"])
        self.assertEqual(self.owed(), [])

    def test_t3_unknown_or_foreign_link_refused_and_nothing_changes(self):
        before = self.mgr._get("questions", self.dq["id"])
        other = self.mgr.question_ask("david", "Unrelated?", key="other")
        for qid, links in ((self.dq["id"], ["question-" + "c" * 32]),
                           (other["id"], [self.rq["id"]]),
                           (self.dq["id"], [self.rq["id"], "question-" + "d" * 32])):
            with self.assertRaisesRegex(ValueError, "unknown_relay"):
                self.mgr.question_relays(qid, settle=links, reason="x")
        self.assertEqual(self.mgr._get("questions", self.dq["id"]), before)
        self.assertEqual(self.audits("question.relays_settled"), [])
        self.assertEqual(len(self.owed()), 2)

    def test_t4_doctor_stops_warning_after_settle(self):
        later = datetime.now(timezone.utc) + timedelta(hours=5)
        run = lambda: doctor.diagnose(self.mgr.home, launchd=lambda l: (False, None), now=later)
        self.assertEqual(run()["outbox"]["relay_owed"], 2)
        self.mgr.question_relays(self.dq["id"], settle=[self.rq["id"], self.rq2["id"]], reason="both closed")
        report = run()
        self.assertEqual(report["outbox"]["relay_owed"], 0)
        self.assertNotIn("relay_owed", {f["code"] for f in report["findings"]})

    def test_t5_settle_again_changes_nothing_and_sends_nothing(self):
        outbox = len(self.mgr.outbox_list())
        first = self.mgr.question_relays(self.dq["id"], settle=[self.rq["id"]], reason="closed")
        mark = [l for l in first["relays"] if l["question_id"] == self.rq["id"]][0]["settled"]
        again = self.mgr.question_relays(self.dq["id"], settle=[self.rq["id"], self.rq["id"]], reason="other words")
        self.assertEqual([l for l in again["relays"] if l["question_id"] == self.rq["id"]][0]["settled"], mark)
        self.assertEqual(len(self.audits("question.relays_settled")), 1)
        self.assertEqual(len(self.mgr.outbox_list()), outbox)

    def test_t6_reason_required_nonempty_capped_and_audited(self):
        for bad in (None, "", "   ", "x" * 301, 7):
            with self.assertRaises(ValueError):
                self.mgr.question_relays(self.dq["id"], settle=[self.rq["id"]], reason=bad)
        self.assertEqual(len(self.owed()), 2)
        self.assertEqual(self.audits("question.relays_settled"), [])
        out = self.mgr.question_relays(self.dq["id"], settle=[self.rq["id"]], reason="  " + "y" * 300 + " ")
        link = [l for l in out["relays"] if l["question_id"] == self.rq["id"]][0]
        self.assertEqual(link["settled"]["reason"], "y" * 300)
        [row] = self.audits("question.relays_settled")
        self.assertEqual([l.get("settled", {}).get("reason") for l in row["relays"]], ["y" * 300, None])

    def test_t7_settled_link_stays_visible_and_add_or_settle_exactly_one(self):
        out = self.mgr.question_relays(self.dq["id"], settle=[self.rq["id"]], reason="closed by proxy")
        self.assertEqual([l["question_id"] for l in out["relays"]], [self.rq["id"], self.rq2["id"]])
        settled = out["relays"][0]["settled"]
        self.assertEqual(sorted(settled), ["at", "by_run", "reason"])
        self.assertNotIn("settled", out["relays"][1])
        stored = self.mgr._get("questions", self.dq["id"])
        self.assertEqual(stored["relays"][0]["settled"], settled)
        hops = len([m for m in self.mgr.outbox_list() if m.get("kind") == "hop"])
        again = self.mgr.question_relays(self.dq["id"], add=[self.rq["id"]])  # already linked: unchanged
        self.assertEqual(again["relays"][0]["settled"], settled)
        self.assertEqual(len([m for m in self.mgr.outbox_list() if m.get("kind") == "hop"]), hops)
        with self.assertRaises(ValueError):
            self.mgr.question_relays(self.dq["id"], add=[self.rq["id"]], settle=[self.rq["id"]], reason="x")
        with self.assertRaises(ValueError):
            self.mgr.question_relays(self.dq["id"])
        with self.assertRaises(ValueError):
            self.mgr.question_relays(self.dq["id"], add=[self.rq["id"]], reason="x")

    def test_t8_mcp_schema_offers_settle(self):
        schema = METHODS["question_relays"]["inputSchema"]
        self.assertEqual(schema["required"], ["question_id"])
        self.assertIn("settle", schema["properties"])
        self.assertIn("reason", schema["properties"])
        validate_arguments(METHODS["question_relays"], dict(question_id="q", settle=["a"], reason="r"))


class LateTelegramReplyTests(unittest.TestCase):
    """G2: a Reply to a closed question's message names our message (in_reply_to), never the Telegram id."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "home")
        self.addCleanup(self.store.close)
        self.store.initialize("Codex", "manager")
        self.state = TelegramChannelState(Path(self.tmp.name) / "telegram.state.json")
        self.state.bot_id, self.state.paired, self.state.bound_user_id, self.state.bound_chat_id = 7, True, 42, 42
        self.proc = UpdateProcessor(self.state, "david")

    def tg(self, update_id, text, reply_to=None):
        m = dict(message_id=500 + update_id, date=1764600000 + update_id, chat=dict(id=42, type="private"),
                 text=text, **{"from": dict(id=42, is_bot=False)})
        if reply_to:
            m["reply_to_message"] = dict(message_id=reply_to)
        result = self.proc.process(dict(update_id=update_id, message=m), self.store)
        return result, self.store._get("events", result["event_id"])

    def test_t9_withdrawn_question_reply_names_our_message(self):
        q = self.store.question_ask("david", "Ship it?", key="q1")
        self.state.add_question_mapping(101, q["id"])
        self.store.question_close(q["id"], "no longer needed")
        result, event = self.tg(1, "yes ship it", reply_to=101)
        self.assertIsNone(event["reply_to"])
        self.assertEqual(event["in_reply_to"], q["message_id"])
        self.assertEqual(result["late_question"], q["id"])

    def test_t10_second_reply_to_answered_question_names_our_message(self):
        q = self.store.question_ask("david", "Second?", key="q2")
        self.state.add_question_mapping(102, q["id"])
        first, e1 = self.tg(2, "first answer", reply_to=102)
        second, e2 = self.tg(3, "correction: no", reply_to=102)
        self.assertEqual(e1["reply_to"], q["id"])
        self.assertNotIn("late_question", first)
        self.assertIsNone(e2["reply_to"])
        self.assertEqual(e2["in_reply_to"], q["message_id"])
        self.assertEqual(second["late_question"], q["id"])

    def test_t11_unmapped_reply_and_plain_message_unchanged(self):
        result, event = self.tg(4, "reply to something else", reply_to=999)
        self.assertEqual(event["in_reply_to"], "999")
        self.assertNotIn("late_question", result)
        result, event = self.tg(5, "plain")
        self.assertIsNone(event.get("in_reply_to"))
        self.assertNotIn("late_question", result)

    def test_t12_mapped_question_unknown_to_store_names_the_question(self):
        self.state.add_question_mapping(103, "question-" + "e" * 32)
        result, event = self.tg(6, "late", reply_to=103)
        self.assertEqual(event["in_reply_to"], "question-" + "e" * 32)
        # Slice 2: the store doesn't know it, so it can't be called closed: no "already closed" line.
        self.assertNotIn("late_question", result)


class LateReplyNoticeTests(unittest.TestCase):
    """G2b: the v1 adapter loop answers a late Reply once, in the chat, after the cursor moved."""

    def run_adapter(self, updates, send_fails=False):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "employee"
            with Store(home) as store:
                identity = store.initialize("Aster", "Colleague")
                closed = store.question_ask("david", "Ship it?", key="q1", thread="conversation")
                store.question_close(closed["id"], "no longer needed")
                open_q = store.question_ask("david", "Other?", key="q2", thread="conversation")
            state_path = home / "telegram.json"
            state = TelegramChannelState(state_path)
            state.employee_id = identity["id"]
            state.bot_id, state.bot_username = 123, "test_bot"
            state.paired, state.bound_user_id, state.bound_chat_id = True, 42, 42
            state.outbox_baseline_at = "2999-01-01T00:00:00.000000Z"  # deliver nothing from the outbox
            state.add_question_mapping(201, closed["id"])
            state.add_question_mapping(202, open_q["id"])
            state.save()
            config = root / "config.json"
            config.write_text(json.dumps(dict(token_file=str(root / "unused-token"), employee_home=str(home),
                                              state_file=str(state_path), colleague_id="david",
                                              local_thread="conversation")))
            sent, cursor_at_send = [], []
            batches = [list(updates)]

            class Provider:
                def get_me(self):
                    return dict(id=123, username="test_bot", is_bot=True)

                def get_webhook_info(self):
                    return dict(url="")

                def get_updates(self, offset=None, timeout=30):
                    if not batches:
                        raise KeyboardInterrupt()
                    return batches.pop(0)

                def send_message(self, chat_id, text, **kwargs):
                    cursor_at_send.append(json.loads(state_path.read_text()).get("update_cursor"))
                    if send_fails:
                        raise OSError("network down")
                    sent.append((chat_id, text))
                    return dict(message_id=900 + len(sent))

                def send_chat_action(self, *a, **kw):
                    return True

            adapter = TelegramAdapter(str(config))
            with patch.object(adapter, "_make_client", return_value=Provider()):
                try:
                    adapter.run()
                except KeyboardInterrupt:
                    pass
            final = json.loads(state_path.read_text()).get("update_cursor")
            with Store(home) as store:
                events = [e for e in store._all("events") if e.get("source", "").startswith("telegram")]
            return sent, cursor_at_send, final, events

    @staticmethod
    def update(update_id, text, reply_to=None):
        m = dict(message_id=700 + update_id, date=1764600000 + update_id, chat=dict(id=42, type="private"),
                 text=text, **{"from": dict(id=42, is_bot=False)})
        if reply_to:
            m["reply_to_message"] = dict(message_id=reply_to)
        return dict(update_id=update_id, message=m)

    def test_t13_late_reply_gets_one_notice_after_cursor(self):
        sent, cursors, final, events = self.run_adapter([self.update(11, "yes ship it", reply_to=201)])
        self.assertEqual(sent, [(42, NOTICE % "Aster")])
        self.assertEqual(cursors, [11])
        self.assertEqual(final, 11)
        self.assertEqual(len(events), 1)

    def test_t14_answer_plain_and_unmapped_get_no_notice(self):
        sent, _, final, events = self.run_adapter([self.update(12, "answer", reply_to=202),
                                                   self.update(13, "plain"),
                                                   self.update(14, "other", reply_to=999)])
        self.assertEqual([t for _, t in sent if "already closed" in t], [])
        self.assertEqual(final, 14)
        self.assertEqual(len(events), 3)

    def test_t15_notice_failure_keeps_the_reply_and_moves_on(self):
        sent, cursors, final, events = self.run_adapter([self.update(15, "late", reply_to=201),
                                                         self.update(16, "next")], send_fails=True)
        self.assertEqual(sent, [])
        self.assertEqual(cursors[:1], [15])
        self.assertEqual(final, 16)
        self.assertEqual(len(events), 2)


if __name__ == "__main__":
    unittest.main()
