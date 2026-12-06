"""kit-r2 A: a plain "yes <name>" approves when it is the only open click approval (Codex GO event-d8224a86).

Cases 1-10 follow reviews/click-live/kit-r2/P0.md §A; A2/A3 are Codex's added tests. Temp homes only; the click is
driven through tests/test_click.py's fake Noteling reader. A home holds at most one live click request
(request_open), so the two-open cases add a second approval through countersign.ask, as a future caller would."""

import json
import unittest
from unittest import mock

from synthetics import channel as channel_mod
from synthetics import click, countersign
from tests.test_click import DESKTOP_KEY, TELEGRAM_KEY
from tests.test_countersign import CountersignBase


class PlainYesBase(CountersignBase):
    def plain(self, body="yes Add to cart", sender="david", source="telegram:", credential=TELEGRAM_KEY, **extra):
        self.n += 1
        return self.store.feed(sender, body, source=source + str(self.n), external_id="p%d" % self.n,
                               credential=credential, **extra)

    def second(self, kind="click", action='press the button "Save" on 127.0.0.1'):
        """A second open approval for david, asked the way click.py asks (countersign.ask, then save)."""
        record, question = countersign.ask(self.bound, "click", "click-second", action, {"n": 2}, "Second ask?",
                                           "second-%s" % kind)
        record["kind"] = kind
        with self.bound._tx():
            countersign.save(self.bound, record, "approval.asked")
        return record, question

    def audits(self, action):
        rows = self.store.db.execute("SELECT data FROM audit WHERE action=?", (action,)).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def outbox_to(self, to="david"):
        rows = self.store.db.execute("SELECT data FROM messages ORDER BY rowid").fetchall()
        return [m for m in (json.loads(r["data"]) for r in rows) if m.get("to") == to and not m.get("question_id")]

    def assertStillAsked(self, asked):
        self.assertEqual(self.approval(asked["request"])["state"], "asked")
        self.assertEqual(self.store._get("questions", asked["question_id"])["status"], "open")
        self.assertEqual(self.fake.fires(), [])


class BindTests(PlainYesBase):
    def test_1_sole_open_exact_yes_approves_and_wakes(self):
        work = self.work()
        asked = self.ask(work_id=work["id"])
        event = self.plain()
        self.assertEqual((event["reply_to"], event["reply_bound"]), (asked["question_id"], "sole_open_approval"))
        self.assertEqual(event["level"], "urgent")                       # an answer is urgent (#170)
        approval = self.approval(asked["request"])
        self.assertEqual((approval["state"], approval["decided_by_event"]), ("approved", event["id"]))
        question = self.store._get("questions", asked["question_id"])
        self.assertEqual((question["status"], question["answer_event_id"]), ("answered", event["id"]))
        self.assertEqual(self.store._get("works", work["id"])["status"], "ready")
        self.assertEqual(self.audits("approval.uncorrelated_bound"),
                         [{"approval": approval["id"], "question": asked["question_id"]}])
        self.assertEqual(self.fire(asked["request"])["state"], "done")   # screen_click's own reply_to check holds
        self.assertEqual(len(self.fake.fires()), 1)

    def test_2_normalised_name_binds_partial_name_does_not(self):
        asked = self.ask()
        self.plain(body="yes Add")
        self.assertStillAsked(asked)
        self.plain(body="Yes, add to CART!")
        self.assertEqual(self.approval(asked["request"])["state"], "approved")

    def test_4_wrong_name_or_bare_yes_binds_nothing_and_sends_nothing(self):
        asked = self.ask()
        for body in ("yes Buy now", "yes", "yes please", "ok Add to cart", "no"):
            with self.subTest(body=body):
                event = self.plain(body=body)
                self.assertIsNone(event["reply_to"])
                self.assertNotIn("reply_bound", event)
        self.assertStillAsked(asked)
        self.assertEqual(self.outbox_to(), [])

    def test_5_unauthenticated_binds_nothing(self):
        asked = self.ask()
        event = self.plain(credential=None)
        self.assertIsNone(event["reply_to"])
        self.assertStillAsked(asked)

    def test_6_other_senders_and_sources_bind_nothing(self):
        asked = self.ask()
        self.plain(sender="erin")                                           # a configured human, not default_human
        self.plain(source="manual:", credential=None)                       # not a human channel
        self.plain(sender="codex-desktop", source="codex-desktop:", credential=DESKTOP_KEY)   # operator
        self.plain(sender="david", source="codex-desktop:", credential=DESKTOP_KEY)           # operator source
        self.assertStillAsked(asked)

    def test_6c_no_human_channel_prefixes_binds_nothing(self):
        from synthetics.capture import write_humans
        asked = self.ask()
        write_humans(self.home, {"default_human": "david", "senders": ["david", "erin"], "channel_prefixes": [],
                                 "operators": {"senders": ["codex-desktop"], "source_prefixes": ["codex-desktop:"]}})
        self.plain()
        self.assertStillAsked(asked)

    def test_6d_default_human_not_a_sender_binds_nothing(self):
        asked = self.ask()
        path = self.home / "humans.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["senders"] = ["erin"]
        path.write_text(json.dumps(data), encoding="utf-8")
        self.plain()
        self.assertEqual(self.approval(asked["request"])["state"], "asked")

    def test_6e_a_failing_check_binds_nothing_and_the_message_is_still_fed(self):
        asked = self.ask()
        with mock.patch.object(countersign, "uncorrelated_target", side_effect=ValueError("bad humans.json")):
            event = self.plain()
        self.assertIsNone(event["reply_to"])
        self.assertEqual(self.store._get("events", event["id"])["body"], "yes Add to cart")
        self.assertStillAsked(asked)

    def tamper(self, qid, **changes):
        question = self.store._get("questions", qid)
        for key, value in changes.items():
            if value is None:
                question.pop(key, None)
            else:
                question[key] = value
        self.store.db.execute("UPDATE questions SET data=? WHERE id=?", (json.dumps(question), qid))

    def test_6f_question_addressed_to_someone_else_binds_nothing_and_feed_succeeds(self):
        asked = self.ask()
        self.tamper(asked["question_id"], to="erin", to_id="erin")
        event = self.plain()
        self.assertIsNone(event["reply_to"])
        self.assertEqual(self.approval(asked["request"])["state"], "asked")

    def test_6g_question_without_its_approval_mark_binds_nothing(self):
        asked = self.ask()
        self.tamper(asked["question_id"], approval_id=None)
        event = self.plain()
        self.assertIsNone(event["reply_to"])
        self.assertEqual(self.approval(asked["request"])["state"], "asked")

    def test_9b_correlated_reply_to_another_question_answers_that_one_only(self):
        asked = self.ask()
        lunch = self.server.call("question_ask", {"to": "david", "body": "Lunch?", "key": "lunch"})
        event = self.answer(lunch["id"])                 # a Reply to the lunch question that says "yes Add to cart"
        self.assertEqual(event["reply_to"], lunch["id"])
        self.assertNotIn("reply_bound", event)
        self.assertEqual(self.store._get("questions", lunch["id"])["status"], "answered")
        self.assertStillAsked(asked)

    def set_approval(self, request, **changes):
        approval = self.approval(request)
        approval.update(changes)
        self.store.db.execute("UPDATE approvals SET data=? WHERE id=?", (json.dumps(approval), approval["id"]))

    def test_6h_non_message_kind_binds_nothing(self):
        asked = self.ask()
        event = self.plain(kind="photo")                    # verdict needs kind message: never bind (and burn) it
        self.assertIsNone(event["reply_to"])
        self.assertEqual(self.approval(asked["request"])["state"], "asked")

    def test_6i_default_human_changed_after_the_ask_binds_nothing(self):
        asked = self.ask()
        path = self.home / "humans.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["default_human"] = "erin"
        path.write_text(json.dumps(data), encoding="utf-8")
        event = self.plain()                                # verdict would decline not_approved: never bind
        self.assertIsNone(event["reply_to"])
        self.assertStillAsked(asked)

    def test_6j_record_whose_approver_is_someone_else_binds_nothing(self):
        asked = self.ask()
        self.set_approval(asked["request"], approver="erin")
        event = self.plain()
        self.assertIsNone(event["reply_to"])
        self.assertEqual(self.approval(asked["request"])["state"], "asked")
        self.assertEqual(self.store._get("questions", asked["question_id"])["status"], "open")

    def test_6k_record_already_decided_binds_nothing_even_if_its_question_is_open(self):
        asked = self.ask()
        self.set_approval(asked["request"], state="declined")
        event = self.plain()
        self.assertIsNone(event["reply_to"])
        self.assertEqual(self.store._get("questions", asked["question_id"])["status"], "open")

    def test_7_expired_declined_withdrawn_bind_nothing(self):
        asked = self.ask()
        self.age(asked["request"], 241)                 # past answer_by, settle has not run yet
        self.plain()
        self.assertEqual(self.approval(asked["request"])["state"], "asked")
        self.assertEqual(self.store._get("questions", asked["question_id"])["status"], "open")

    def test_7b_declined_and_withdrawn_bind_nothing(self):
        asked = self.ask()
        self.answer(asked["question_id"], body="no")
        self.assertEqual(self.approval(asked["request"])["state"], "declined")
        event = self.plain()
        self.assertIsNone(event["reply_to"])
        self.shift(asked["request"], "asked_at", 300)   # free the home for a new request
        again = self.ask()
        self.server.call("question_close", {"question_id": again["question_id"], "reason": "not needed"})
        event = self.plain()
        self.assertIsNone(event["reply_to"])
        self.assertEqual(self.fake.fires(), [])

    def test_8_reply_to_another_message_of_mine_binds_as_sole_open(self):
        asked = self.ask()
        event = self.plain(in_reply_to="4242")          # Telegram Reply to a how-to note: no question id
        self.assertEqual(event["reply_to"], asked["question_id"])
        self.assertEqual(event["in_reply_to"], "4242")
        self.assertEqual(self.approval(asked["request"])["state"], "approved")

    def test_9_correlated_reply_unchanged(self):
        asked = self.ask()
        event = self.answer(asked["question_id"])
        self.assertNotIn("reply_bound", event)
        self.assertEqual(self.approval(asked["request"])["state"], "approved")
        self.assertEqual(self.audits("approval.uncorrelated_bound"), [])

    def test_10_channel_inbound_line_binds_too(self):
        asked = self.ask()
        source = "telegram:77"
        chan = self.store._channel_for(TELEGRAM_KEY, source)
        out = channel_mod._inbound_one(self.store, chan, TELEGRAM_KEY,
                                       {"external_id": "c1", "sender": "david", "body": "yes Add to cart",
                                        "source": source})
        self.assertEqual(out["result"], "accepted")
        event = self.store._get("events", out["event_id"])
        self.assertEqual((event["reply_to"], event["reply_bound"]), (asked["question_id"], "sole_open_approval"))
        self.assertEqual(self.approval(asked["request"])["state"], "approved")

    def test_redelivery_returns_the_same_bound_event(self):
        asked = self.ask()
        first = self.store.feed("david", "yes Add to cart", source="telegram:x", external_id="same",
                                credential=TELEGRAM_KEY)
        again = self.store.feed("david", "yes Add to cart", source="telegram:x", external_id="same",
                                credential=TELEGRAM_KEY)
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(self.approval(asked["request"])["state"], "approved")


class TwoOpenTests(PlainYesBase):
    def test_3_two_open_binds_nothing_and_tells_the_human_once(self):
        asked = self.ask()
        record, question = self.second()
        first = self.store.feed("david", "yes Add to cart", source="telegram:x", external_id="u1",
                                credential=TELEGRAM_KEY)
        self.assertIsNone(first["reply_to"])
        self.assertStillAsked(asked)
        self.assertEqual(self.store._get("approvals", record["id"])["state"], "asked")
        self.assertEqual(self.store._get("questions", question["id"])["status"], "open")
        [notice] = self.outbox_to()
        self.assertEqual(notice["body"], countersign.ambiguous_notice(
            [self.approval(asked["request"]), self.store._get("approvals", record["id"])]))
        self.assertIn("2 approval requests are open", notice["body"])
        self.assertIn('1) press the control "Add to cart" on www.example-shop.test', notice["body"])
        self.assertIn('2) press the button "Save" on 127.0.0.1', notice["body"])
        self.assertNotIn(self.record(asked["request"]).get("page_token") or "aaaa", notice["body"])
        self.assertEqual(self.audits("approval.uncorrelated_ambiguous"), [{"count": 2}])
        again = self.store.feed("david", "yes Add to cart", source="telegram:x", external_id="u1",
                                credential=TELEGRAM_KEY)
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(len(self.outbox_to()), 1)            # a redelivery never sends a second notice

    def test_3b_two_open_non_yes_sends_no_notice(self):
        self.ask()
        self.second()
        self.plain(body="what is this?")
        self.plain(body="no thanks")
        self.assertEqual(self.outbox_to(), [])

    def test_8b_reply_to_another_message_with_two_open_is_ambiguous(self):
        asked = self.ask()
        self.second()
        event = self.plain(in_reply_to="4242")
        self.assertIsNone(event["reply_to"])
        self.assertStillAsked(asked)
        self.assertEqual(len(self.outbox_to()), 1)

    def test_a3_open_non_click_approval_does_not_count(self):
        asked = self.ask()
        self.second(kind="fakekind")
        event = self.plain()
        self.assertEqual(event["reply_to"], asked["question_id"])
        self.assertEqual(self.approval(asked["request"])["state"], "approved")
        self.assertEqual(self.outbox_to(), [])

    def test_answer_desk_correlated_path_still_decides_with_two_open(self):
        asked = self.ask()
        self.second()
        self.answer(asked["question_id"])
        self.assertEqual(self.approval(asked["request"])["state"], "approved")


class LateReplyTests(PlainYesBase):
    def lapse_first(self):
        first = self.ask()
        self.shift(first["request"], "asked_at", 300)       # past answer_by and the request window
        self.tick()
        self.assertEqual(self.approval(first["request"])["state"], "expired")
        return first

    def test_a2_late_reply_with_other_name_binds_nothing(self):
        first = self.lapse_first()
        second = self.ask(name="Save for later")
        self.assertEqual(second["state"], "asked")
        event = self.plain(body="yes Add to cart", late_answer=first["question_id"])
        self.assertIsNone(event["reply_to"])
        self.assertStillAsked(second)

    def test_a2_late_reply_with_open_asks_name_binds_to_it(self):
        first = self.lapse_first()
        second = self.ask(name="Save for later")
        event = self.plain(body="yes Save for later", late_answer=first["question_id"])
        self.assertEqual((event["reply_to"], event["reply_bound"]), (second["question_id"], "sole_open_approval"))
        self.assertEqual(self.approval(second["request"])["state"], "approved")
        self.assertEqual(self.approval(first["request"])["state"], "expired")


class TemplateTests(PlainYesBase):
    def test_ask_text_says_tap_reply_and_no_for_c(self):
        asked = self.ask()
        body = self.store._get("questions", asked["question_id"])["body"]
        self.assertIn("To allow it, tap Reply on this message and send: yes Add to cart", body)
        self.assertNotIn("for c", body)

    def test_click_norm_used_for_yes_word(self):
        self.assertTrue(countersign._yes_word("Yes, add"))
        self.assertFalse(countersign._yes_word("yesterday"))
        self.assertFalse(countersign._yes_word(""))
        self.assertEqual(click.norm("YES!"), "yes")


if __name__ == "__main__":
    unittest.main()
