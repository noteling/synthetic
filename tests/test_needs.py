"""Needs from a human: the record outlives its questions; whose turn it is follows from the newest question."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from synthetics import capture, cli, desk_feed, needs, satchel
from synthetics.mcp import METHODS, MUTATIONS, STATUS_TOOLS, Server
from synthetics.store import Store

FULL = dict(kind="decide", title="Which plan should we buy?", recommendation="The small plan.",
            impact="We order today or wait a month.", done_when="David names one plan.")


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "manager"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Codex", "manager")
        capture.write_humans(self.home, {"default_human": "david", "senders": ["david"]})
        self.store.channel_register("desk", Store.credential_hash("d" * 64), ["desk"], "test", routes=["david"])
        self.work = self.store.work_put("Buy the plan")

    def open(self, key="n", **change):
        return needs.open_need(self.store, key=key, **dict(dict(FULL, work_ids=[self.work["id"]]), **change))

    def answer(self, need, body="What do you mean?", external_id="a1"):
        return self.store.feed("david", body, reply_to=need["question_ids"][-1], external_id=external_id)

    def state(self, need):
        return needs.view(self.store, needs.get(self.store, need["id"]))["state"]

    def w(self):
        return self.store.work_get(self.work["id"])


class RecordTests(_Base):
    def test_open_asks_an_ordinary_question_and_the_work_waits(self):
        need = self.open()
        question = self.store.question_list("open")[0]
        self.assertEqual((question["id"], question["need_id"], question["to"]),
                         (need["question_id"], need["id"], "david"))
        for text in (FULL["title"], FULL["recommendation"], FULL["impact"], FULL["done_when"]):
            self.assertIn(text, question["body"])
        self.assertEqual(self.w()["waiting_question_ids"], [question["id"]])
        self.assertEqual(self.state(need), "with_human")

    def test_missing_or_placeholder_fields_write_nothing(self):
        for name in ("recommendation", "impact", "done_when", "title"):
            for value in ("", "  ", "TBD", "n/a.", "None"):
                with self.subTest(name=name, value=value), self.assertRaisesRegex(ValueError, "placeholder"):
                    self.open(**{name: value})
        for change in (dict(kind="other"), dict(title="x" * 61), dict(title="a\nb"), dict(title="[suggest] a")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.open(**change)
        self.assertEqual((self.store.question_list(), needs.listing(self.store, "all")), ([], []))
        self.assertFalse(needs.has_table(self.store))

    def test_only_a_human_can_be_asked(self):
        with self.assertRaisesRegex(ValueError, "question_ask"):
            self.open(to="rowan")
        self.assertEqual(self.store.question_list(), [])

    def test_repeat_with_the_same_key(self):
        first = self.open()
        self.assertEqual(self.open()["id"], first["id"])
        for change in (dict(recommendation="The big plan."), dict(kind="approve")):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "different content"):
                self.open(**change)
        self.assertEqual((len(self.store.question_list()), len(needs.listing(self.store))), (1, 1))

    def test_a_failure_while_recording_leaves_no_question(self):
        def broken(question, now):
            raise RuntimeError("stop")
        with self.assertRaises(RuntimeError):
            self.store._send("david", "x", self.work["id"], "k", True, on_question=broken)
        self.assertEqual((self.store.question_list(), self.store.outbox_list(), self.w()["status"]), ([], [], "ready"))


class LifeTests(_Base):
    def test_a_reply_that_settles_nothing_keeps_the_need(self):
        need = self.open()
        self.answer(need)
        self.assertEqual((self.state(need), self.w()["status"]), ("to_check", "ready"))
        view = self.store.docket()
        self.assertEqual((view["count"], [n["id"] for n in view["needs_to_check"]]), (0, [need["id"]]))
        self.assertIn("Answered, being checked:", view["text"])
        again = needs.ask_again(self.store, need["id"], "The plan for the office phones.", "n2")
        self.assertEqual((again["id"], len(again["question_ids"]), self.state(need)), (need["id"], 2, "with_human"))
        self.assertIn("Asking again: The plan for the office phones.", self.store.question_list("open")[0]["body"])
        self.assertEqual(self.w()["waiting_question_ids"], [again["question_id"]])
        view = self.store.docket()
        self.assertEqual((view["count"], view["needs_to_check"], view["items"][0]["need"]["asked"]), (1, [], 2))

    def test_ask_again_waits_for_an_answer_and_repeats_safely(self):
        need = self.open()
        with self.assertRaisesRegex(ValueError, "still with the person"):
            needs.ask_again(self.store, need["id"], "Hello?", "early")
        self.assertEqual(len(self.store.question_list()), 1)
        self.answer(need)
        first = needs.ask_again(self.store, need["id"], "The office one.", "n2")
        self.store.work_put(id=self.work["id"], status="cancelled", cancel_reason="test")
        self.assertEqual(needs.ask_again(self.store, need["id"], "The office one.", "n2")["question_id"],
                         first["question_id"])
        with self.assertRaisesRegex(ValueError, "different content"):
            needs.ask_again(self.store, need["id"], "Another note.", "n2")

    def test_met_needs_an_answer_or_evidence(self):
        need = self.open()
        with self.assertRaisesRegex(ValueError, "only with evidence"):
            needs.close(self.store, need["id"], "met", "Small plan chosen")
        self.assertEqual(self.state(need), "with_human")
        event = self.answer(need, "The small one.")
        done = needs.close(self.store, need["id"], "met", "Small plan chosen")
        self.assertEqual((done["status"], done["evidence"]["check"]["answer_event_id"]), ("met", event["id"]))
        self.assertTrue(needs.close(self.store, need["id"], "met", "Small plan chosen")["already"])
        with self.assertRaisesRegex(ValueError, "already met"):
            needs.close(self.store, need["id"], "withdrawn", "Changed my mind")
        self.assertEqual(needs.listing(self.store), [])

    def test_met_by_other_evidence_withdraws_the_open_question(self):
        need = self.open()
        event = self.store.feed("david", "I bought the small one yesterday.", external_id="m1")
        done = needs.close(self.store, need["id"], "met", "He bought it", event["id"])
        self.assertEqual((self.store.question_list("open"), done["work_ready"]), ([], [self.work["id"]]))
        self.assertEqual((self.w()["status"], self.store.docket()["count"]), ("ready", 0))

    def test_withdrawn_never_shows_and_only_a_stranded_work_becomes_ready(self):
        other = self.store.work_put("Also waits for Rowan")
        asked = self.store.question_ask("rowan", "Scope?", work_id=other["id"], key="r")
        need = self.open(work_ids=[self.work["id"], other["id"]])
        done = needs.close(self.store, need["id"], "withdrawn", "We keep the old plan")
        self.assertEqual(done["work_ready"], [self.work["id"]])
        self.assertEqual(self.store.work_get(other["id"])["waiting_question_ids"], [asked["id"]])
        self.assertEqual(self.store.work_get(other["id"])["status"], "waiting")
        view = self.store.docket()
        self.assertEqual((view["count"], view["needs_to_check"]), (0, []))
        self.assertEqual(self.store.outbox_list()[-1]["delivery"], "failed")  # its message never goes out

    def test_a_lost_message_still_shows(self):
        need = self.open()
        message = self.store._get("messages", need["message_id"])
        message["channel_states"] = {"desk": dict(state="failed", updated_at=message["created_at"], reason="lost")}
        self.store._save("messages", message, "test.lost")
        view = self.store.docket()
        self.assertEqual([i["need"]["id"] for i in view["items"]], [need["id"]])

    def test_question_close_points_to_the_need(self):
        need = self.open()
        with self.assertRaisesRegex(ValueError, "need_close"):
            self.store.question_close(need["question_id"], "obsolete")
        event = self.store.feed("rowan", "David said the small one.", external_id="p1")
        self.store.question_close(need["question_id"], "Rowan passed it on", event_id=event["id"])
        self.assertEqual(self.state(need), "to_check")

    def test_a_question_closed_by_an_older_engine_is_not_with_the_human(self):
        need = self.open()
        question = self.store._get("questions", need["question_id"])
        with self.store._tx():
            self.store._question_withdraw(question, "older engine", question["created_at"])
        self.assertEqual((self.state(need), self.store.docket()["count"]), ("to_check", 0))

    def test_two_needs_of_one_person_both_hold_the_work(self):
        first, second = self.open(), self.open("n2", title="Who signs the order?")
        self.assertEqual(self.w()["waiting_question_ids"], [first["question_id"], second["question_id"]])
        self.answer(first, "The small one.")
        self.assertEqual(self.w()["woken_by_answer"]["remaining_open"], [second["question_id"]])


class CarriedQuestionTests(_Base):
    """A colleague's question carried by a need: told "answered" only when the need is met."""

    def setUp(self):
        super().setUp()
        self.asked = "question-" + "a" * 32
        self.store.feed("rowan", "from: rowan\nquestion-id: %s\n\n---\n\nWhich plan?" % self.asked,
                        source="fieldpost", external_id="r1")
        self.need = self.open(relays=[self.asked])

    def hops(self):
        return [m["hop"]["hop"] for m in self.store.outbox_list() if m["kind"] == "hop"]

    def test_an_unclear_reply_and_a_second_ask(self):
        self.answer(self.need)
        self.assertEqual((self.hops(), self.store.relay_owed()), (["with-person", "with-manager"], []))
        again = needs.ask_again(self.store, self.need["id"], "The plan for the office phones.", "n2")
        new = self.store._get("questions", again["question_id"])
        self.assertEqual([link["question_id"] for link in new["relays"]], [self.asked])
        self.assertEqual(self.store.docket()["items"][0]["carries"][0]["question_id"], self.asked)
        self.answer(again, "The small one.", "a2")
        self.assertNotIn("answered-pending-relay", self.hops())
        needs.close(self.store, self.need["id"], "met", "Small plan chosen")
        self.assertEqual(self.hops(), ["with-person", "with-manager"] * 2 + ["answered-pending-relay"])
        self.assertEqual([(o["question_id"], o["via"]) for o in self.store.relay_owed()], [(self.asked, new["id"])])
        self.store.message_send("rowan", "The small one.", key="tell", in_reply_to=self.asked)
        self.assertEqual(self.store.relay_owed(), [])

    def test_met_without_a_reply_still_owes_the_colleague(self):
        event = self.store.feed("david", "I bought the small one.", external_id="m1")
        needs.close(self.store, self.need["id"], "met", "He bought it", event["id"])
        self.assertEqual(self.hops(), ["with-person", "answered-pending-relay"])
        self.assertEqual([o["question_id"] for o in self.store.relay_owed()], [self.asked])

    def test_a_withdrawn_need_never_says_answered(self):
        self.answer(self.need)
        needs.close(self.store, self.need["id"], "withdrawn", "We keep the old plan")
        self.assertEqual((self.hops(), self.store.relay_owed()), (["with-person", "with-manager"], []))

    def test_an_answer_taken_by_an_older_engine(self):
        # What an older engine leaves: the question answered, no relay_held, the need untouched.
        self.answer(self.need)
        question = self.store._get("questions", self.need["question_id"])
        question.pop("relay_held")
        self.store._save("questions", question, "test.older")
        self.assertEqual(self.state(self.need), "to_check")
        again = needs.ask_again(self.store, self.need["id"], "The plan for the office phones.", "n2")
        self.assertEqual((self.store.relay_owed(), self.hops()[-1]), ([], "with-person"))
        self.assertEqual(self.state(again), "with_human")

    def test_a_plain_question_still_reports_its_answer(self):
        other = "question-" + "b" * 32
        self.store.feed("rowan", "from: rowan\nquestion-id: %s\n\n---\n\nOther?" % other,
                        source="fieldpost", external_id="r2")
        plain = self.store.question_ask("david", "Other?", key="p", relays=[other])
        self.store.feed("david", "Yes.", reply_to=plain["id"], external_id="p1")
        self.assertEqual(self.hops()[-1], "answered-pending-relay")
        self.assertEqual([o["question_id"] for o in self.store.relay_owed()], [other])


class SurfaceTests(_Base):
    def test_plain_questions_and_a_home_without_needs_are_unchanged(self):
        self.store.question_ask("david", "Plain?", key="p")
        self.assertIsNone(self.store.docket()["items"][0]["need"])
        self.assertNotIn("needs", self.store.context())
        with self.assertRaisesRegex(ValueError, "No need"):
            needs.get(self.store, "need-" + "0" * 32)
        self.assertFalse(needs.has_table(self.store))

    def test_shared_view_carries_no_more_than_the_title(self):
        need = self.open(detail="PRIVATE DETAIL")
        dumped = json.dumps({k: v for k, v in self.store.docket().items()})
        for text in ("PRIVATE DETAIL", FULL["recommendation"], FULL["impact"], FULL["done_when"]):
            self.assertNotIn(text, dumped)
        self.assertEqual(self.store.context()["needs"][0]["id"], need["id"])

    def test_desk_card_offers_done_only_for_something_to_do(self):
        for number, kind in enumerate(needs.KINDS):
            with self.subTest(kind=kind):
                need = self.open("k%d" % number, kind=kind)
                body = self.store._get("questions", need["question_id"])["body"]
                self.assertEqual(desk_feed.question_title(body, False), ("needs_you", FULL["title"]))
                self.assertEqual(desk_feed.asks_to_do(body, False), kind in ("do", "access"))

    def test_tools_and_command_line(self):
        self.assertLessEqual(needs.NAMES, set(METHODS))
        self.assertEqual(needs.NAMES & MUTATIONS, needs.NAMES - {"need_list"})
        self.assertLessEqual(needs.MUTATIONS, STATUS_TOOLS)
        server = Server(self.store)
        need = server.call("need_open", dict(FULL, key="t"))
        short = need["id"][:13]
        self.answer(need, "The small one.")
        self.assertEqual(server.call("need_list", {})["needs"][0]["state"], "to_check")
        closed = server.call("need_close", dict(need_id=short, outcome="met", reason="Chosen"))
        self.assertEqual((closed["id"], closed["status"]), (need["id"], "met"))
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["--home", str(self.home), "need", "open", "do", "--title", "Plug in the phone",
                      "--recommendation", "Use the left port.", "--impact", "The test can start.",
                      "--done-when", "The phone shows up.", "--key", "c", "--work", self.work["id"]])
        self.assertEqual(json.loads(buf.getvalue())["state"], "with_human")

    def test_backup_knows_the_table(self):
        self.assertIn(needs.TABLE, satchel.KNOWN_TABLES)


if __name__ == "__main__":
    unittest.main()
