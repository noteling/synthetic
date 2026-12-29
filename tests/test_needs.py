"""Needs from a human: the record outlives its questions; whose turn it is follows from the newest question."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import capture, cli, desk_feed, doctor, needs, satchel
from synthetics.mcp import METHODS, MUTATIONS, STATUS_TOOLS, Server
from synthetics.roster import CompanyStore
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
        for change in (dict(kind="other"), dict(title="x" * 56), dict(title="a\nb"), dict(title="[suggest] a")):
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
        self.assertEqual(self.w()["status"], "waiting")
        self.assertEqual(needs.close(self.store, need["id"], "withdrawn", "Not needed")["work_ready"],
                         [self.work["id"]])
        self.assertEqual(self.w()["status"], "ready")

    def test_closing_leaves_a_work_that_waits_for_something_else_by_now(self):
        need = self.open()
        question = self.store._get("questions", need["question_id"])
        with self.store._tx():
            self.store._question_withdraw(question, "older engine", question["created_at"])
        self.store.work_put(id=self.work["id"], waiting_for="Wren's delivery")
        self.assertEqual(needs.close(self.store, need["id"], "withdrawn", "Not needed")["work_ready"], [])
        self.assertEqual((self.w()["status"], self.w()["waiting_for"]), ("waiting", "Wren's delivery"))

    def test_closing_leaves_a_work_that_has_a_wake_up_time(self):
        need = self.open()
        self.store.work_put(id=self.work["id"], wake_at="2099-01-01T00:00:00Z")
        self.assertEqual(needs.close(self.store, need["id"], "withdrawn", "Not needed")["work_ready"], [])
        self.assertEqual((self.w()["status"], self.w()["wake_at"][:4]), ("waiting", "2099"))

    def test_evidence_with_withdrawn_is_refused_and_changes_nothing(self):
        need = self.open()
        event = self.store.feed("david", "I bought the small one.", external_id="m1")
        with self.assertRaisesRegex(ValueError, "met only"):
            needs.close(self.store, need["id"], "withdrawn", "He bought it", event["id"])
        self.assertEqual((self.state(need), self.w()["status"]), ("with_human", "waiting"))

    def test_asking_again_keeps_the_choice_of_no_project(self):
        note = dict(work_id=self.work["id"], project="synthetics", applied=True)
        with mock.patch.object(Store, "_work_project_default", return_value=note), \
                mock.patch.object(capture, "enqueue", return_value=[]):
            for key, project in (("a", ""), ("b", None)):
                with self.subTest(project=project):
                    need = self.open(key, project=project)
                    self.answer(need, external_id=key)
                    again = needs.ask_again(self.store, need["id"], "The office one.", key + "2")
                    tags = [self.store._get("questions", q).get("project") for q in again["question_ids"]]
                    self.assertEqual(tags, [None, None] if project == "" else ["synthetics"] * 2)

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

    def owed(self):
        owed = self.store.relay_owed()
        report = doctor.diagnose(self.home, launchd=lambda label: None)
        self.assertEqual(report["outbox"]["relay_owed"], len(owed))  # doctor reads plain rows; same answer
        return [o["question_id"] for o in owed]

    def late(self, letter="c"):
        other = "question-" + letter * 32
        self.store.feed("rowan", "from: rowan\nquestion-id: %s\n\n---\n\nLate?" % other,
                        source="fieldpost", external_id="late-" + letter)
        return other

    def test_withdrawn_after_a_reply_never_says_answered_but_is_owed(self):
        self.answer(self.need, "Skip it.")
        self.assertEqual(self.owed(), [])
        needs.close(self.store, self.need["id"], "withdrawn", "David said skip it")
        self.assertEqual((self.hops(), self.owed()), (["with-person", "with-manager"], [self.asked]))
        self.store.message_send("rowan", "David said skip it.", key="tell", in_reply_to=self.asked)
        self.assertEqual(self.owed(), [])

    def test_withdrawn_after_a_second_ask_is_owed_too(self):
        self.answer(self.need)
        needs.ask_again(self.store, self.need["id"], "The office one.", "n2")
        needs.close(self.store, self.need["id"], "withdrawn", "We keep the old plan")
        self.assertNotIn("answered-pending-relay", self.hops())
        self.assertEqual(self.owed(), [self.asked])

    def test_withdrawn_before_any_reply_owes_nothing_like_a_plain_question(self):
        needs.close(self.store, self.need["id"], "withdrawn", "We keep the old plan")
        self.assertEqual((self.hops(), self.owed()), (["with-person", "with-manager"], []))

    def test_a_link_added_after_the_need_was_met(self):
        need = self.open("plain", relays=None)
        self.answer(need, "The small one.")
        needs.close(self.store, need["id"], "met", "Small plan chosen")
        late = self.late()
        self.store.question_relays(need["question_id"], add=[late])
        self.assertEqual((self.hops()[-1], self.owed()), ("answered-pending-relay", [late]))

    def test_a_link_added_to_the_first_question_goes_to_the_newest(self):
        self.answer(self.need)
        late, later = self.late(), self.late("d")
        self.store.question_relays(self.need["question_id"], add=[late])
        self.assertEqual((self.hops()[-1], self.owed()), ("with-manager", []))
        again = needs.ask_again(self.store, self.need["id"], "The office one.", "n2")
        out = self.store.question_relays(self.need["question_id"], add=[later])
        self.assertEqual((out["id"], self.hops()[-1]), (again["question_id"], "with-person"))
        self.answer(again, "The small one.", "a2")
        self.assertEqual(self.owed(), [])
        needs.close(self.store, self.need["id"], "met", "Small plan chosen")
        self.assertEqual(sorted(self.owed()), sorted([self.asked, late, later]))

    def test_a_settled_asker_hears_nothing_more(self):
        self.answer(self.need)
        self.store.question_relays(self.need["question_id"], settle=[self.asked], reason="Rowan closed it")
        before = self.hops()
        again = needs.ask_again(self.store, self.need["id"], "The office one.", "n2")
        self.answer(again, "The small one.", "a2")
        needs.close(self.store, self.need["id"], "met", "Small plan chosen")
        self.assertEqual((self.hops(), self.owed()), (before, []))

    def test_a_settled_asker_hears_nothing_when_the_need_is_met_without_a_reply(self):
        self.store.question_relays(self.need["question_id"], settle=[self.asked], reason="Rowan closed it")
        event = self.store.feed("david", "I bought the small one.", external_id="m1")
        needs.close(self.store, self.need["id"], "met", "He bought it", event["id"])
        self.assertEqual((self.hops(), self.owed()), (["with-person"], []))

    def test_settling_by_the_first_question_after_asking_again(self):
        self.answer(self.need)
        again = needs.ask_again(self.store, self.need["id"], "The office one.", "n2")
        out = self.store.question_relays(self.need["question_id"], settle=[self.asked], reason="Rowan closed it")
        self.assertEqual((out["id"], bool(out["relays"][0].get("settled"))), (again["question_id"], True))
        with self.assertRaisesRegex(ValueError, "unknown_relay"):
            self.store.question_relays(self.need["question_id"], settle=["question-" + "e" * 32], reason="x")

    def test_settling_by_the_first_question_a_link_added_again_after_an_earlier_settle(self):
        first = self.need["question_id"]
        self.store.question_relays(first, settle=[self.asked], reason="Rowan closed it")
        self.answer(self.need)
        again = needs.ask_again(self.store, self.need["id"], "The office one.", "n2")
        self.assertFalse(self.store._get("questions", again["question_id"]).get("relays"))
        self.assertEqual(self.store.question_relays(first, settle=[self.asked], reason="x")["id"], first)
        self.store.question_relays(first, add=[self.asked])
        out = self.store.question_relays(first, settle=[self.asked], reason="Rowan closed it again")
        self.assertEqual((out["id"], bool(out["relays"][0].get("settled"))), (again["question_id"], True))

    def test_the_age_of_an_owed_relay_starts_when_the_need_is_closed(self):
        self.answer(self.need, "The small one.")
        question = self.store._get("questions", self.need["question_id"])
        self.store._save("questions", dict(question, answered_at="2020-01-01T00:00:00.000000Z"), "test.old")
        needs.close(self.store, self.need["id"], "met", "Small plan chosen")
        self.assertLess(self.store.relay_owed()[0]["age_minutes"], 60)

    def test_an_answer_taken_by_an_older_engine(self):
        # What an older engine leaves: the question answered, the need untouched, nothing about the need stored.
        question = self.store._get("questions", self.need["question_id"])
        self.store._save("questions", dict(question, status="answered", answer_event_id="event-" + "1" * 32,
                                           answered_at=question["created_at"]), "test.older")
        self.assertEqual((self.state(self.need), self.owed()), ("to_check", []))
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

    def test_a_short_id_in_a_home_without_needs_is_simply_not_found(self):
        self.assertFalse(needs.has_table(self.store))
        with self.assertRaisesRegex(ValueError, "No need need-0000000000"):
            needs.get(self.store, "need-0000000000")

    def test_each_person_sees_only_their_own_needs(self):
        capture.write_humans(self.home, {"default_human": "david", "senders": ["david", "telegram:42", "mia"]})
        with CompanyStore.at_root(self.home.parent) as company:
            company.append([dict(kind="person", body=dict(id=who, kind="human", name=who.title(), role="sponsor",
                                                          source="operator statement", certainty="stated"))
                            for who in ("david", "mia")], author="operator", operator=True)
        mine = dict(david=self.open(), mia=self.open("n2", to="mia", title="Which room do we book?"))

        def check(who, items, to_check):
            view = self.store.docket(who)
            self.assertEqual([item["need"]["id"] for item in view["items"]], items)
            self.assertEqual([need["id"] for need in view["needs_to_check"]], to_check)
            for other in set(mine) - {who}:
                self.assertNotIn(mine[other]["title"], view["text"])
        self.assertIn("telegram:42", self.store.docket()["addresses"])  # an ID the roster doesn't know is still his
        for who in mine:
            with self.subTest(who, state="with_human"):
                check(who, [mine[who]["id"]], [])
        for who, need in mine.items():
            self.store.feed(who, "The first one.", reply_to=need["question_ids"][-1], external_id="by-" + who)
        for who in mine:
            with self.subTest(who, state="to_check"):
                check(who, [], [mine[who]["id"]])

    def test_the_snapshot_lists_what_i_have_to_check_first(self):
        waiting, answered = self.open(), self.open("n2", title="Who signs the order?")
        self.answer(answered)
        self.assertEqual([(n["id"], n["state"]) for n in self.store.context()["needs"]],
                         [(answered["id"], "to_check"), (waiting["id"], "with_human")])

    def test_shared_view_carries_no_more_than_the_title(self):
        need = self.open(detail="PRIVATE DETAIL")
        dumped = json.dumps({k: v for k, v in self.store.docket().items()})
        for text in ("PRIVATE DETAIL", FULL["recommendation"], FULL["impact"], FULL["done_when"]):
            self.assertNotIn(text, dumped)
        self.assertEqual(self.store.context()["needs"][0]["id"], need["id"])

    def test_the_longest_title_is_never_cut(self):
        title = "x" * needs.TITLE_CHARS
        self.open(kind="do", title=title)
        self.assertEqual(self.store.docket()["items"][0]["summary"], "[do] " + title)

    def test_the_snapshot_says_how_many_more(self):
        for number in range(21):
            self.open("k%d" % number, work_ids=None)
        context = self.store.context()
        self.assertEqual((len(context["needs"]), context["needs_more"]), (20, 1))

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


FAR = "2999-01-01T00:00:00Z"


class WaitingRuleTests(_Base):
    """Through the tools, a work waits only on something that will end the wait."""

    def setUp(self):
        super().setUp()
        self.server = Server(self.store)

    def put(self, **fields):
        return self.server.call("work_put", dict(dict(id=self.work["id"]), **fields))

    def old_wait(self):
        """What an older engine, or the owner's command line, leaves behind."""
        return self.store.work_put(id=self.work["id"], status="waiting", waiting_for="David's plan")

    def job(self):
        return self.store.job_record("job-1", self.work["id"], "suite", ["x"], "/d", "/l", 1, "p", 60)

    def test_text_alone_is_refused_and_changes_nothing(self):
        for call in (dict(id=self.work["id"]), dict(id=None, title="A new one")):
            args = {k: v for k, v in call.items() if v is not None}
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "Nothing will end this wait"):
                self.server.call("work_put", dict(args, status="waiting", waiting_for="via David"))
        self.assertEqual(([w["id"] for w in self.store.work_list()], self.w()["status"]), ([self.work["id"]], "ready"))

    def test_each_thing_that_ends_a_wait_is_accepted(self):
        def colleague():
            return dict(waiting_for=self.store.question_ask("rowan", "Scope?", key="r")["id"])

        def reminder():
            self.store.reminder_set(FAR, "look again", self.work["id"], key="rem")
            return dict(waiting_for="the reminder")

        def running():
            self.job()
            return dict(waiting_for="the suite")

        for make in (colleague, lambda: dict(wake_at=FAR), reminder, running):
            with self.subTest(make=make):
                self.store.work_put(id=self.work["id"], status="ready")
                self.assertEqual(self.put(status="waiting", **make())["status"], "waiting")
                job = self.store._find("jobs", "job-1")
                if job:
                    self.store._save("jobs", dict(job, status="exited"), "test.job")
                for row in self.store.reminders_list():
                    self.store.reminder_cancel(row["id"], "test")

    def test_an_ended_job_or_cancelled_reminder_is_no_reason(self):
        self.store._save("jobs", dict(self.job(), status="exited"), "test.job")
        self.store.reminder_cancel(self.store.reminder_set(FAR, "x", self.work["id"], key="rem")["id"], "x")
        with self.assertRaisesRegex(ValueError, "Nothing will end"):
            self.put(status="waiting", waiting_for="the suite")

    def test_only_this_works_own_open_links_jobs_and_reminders_count(self):
        def end(question="open", job="running", fired=None, owner="work-a", linked=("q",)):
            return needs.ends_wait(dict(id="work-a", waiting_question_ids=list(linked)),
                                   [dict(id="q", status=question)] if question else [],
                                   [dict(work_id=owner, status=job)] if job else [],
                                   [dict(work_id=owner, fired_at=fired)] if fired != "none" else [])
        self.assertEqual(end(), "question")
        self.assertEqual(end(question="answered"), "job")
        self.assertEqual(end(linked=()), "job")
        self.assertEqual(end(question="answered", job="exited"), "clock")
        self.assertIsNone(end(question="answered", job="exited", fired="2026-01-01T00:00:00Z"))
        self.assertIsNone(end(question="answered", owner="work-b"))
        self.assertIsNone(end(linked=(), owner="work-b"))

    def test_an_answered_need_is_no_reason_until_it_is_asked_again(self):
        need = self.open()
        self.answer(need)
        for text in ("David's plan", need["id"]):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "yours to settle"):
                self.put(status="waiting", waiting_for=text)
        needs.ask_again(self.store, need["id"], "The office one.", "n2")
        self.assertEqual(self.put(note="asked again").get("warning"), None)
        self.assertEqual(self.w()["status"], "waiting")

    def test_an_answered_need_leaves_other_valid_reasons(self):
        self.answer(self.open())
        self.assertEqual(self.put(status="waiting", wake_at=FAR)["status"], "waiting")

    def test_naming_a_need_that_is_not_with_the_human_is_refused_even_with_a_wake_up_time(self):
        need = self.open()
        self.answer(need)
        for closed, why in ((False, "it was answered, so it is yours to settle"), (True, "it is already withdrawn")):
            if closed:
                needs.close(self.store, need["id"], "withdrawn", "We keep the old plan")
            before = self.w()
            refusal = "Cannot wait for need %s: %s" % (need["id"], why)
            with self.subTest(why), self.assertRaisesRegex(ValueError, refusal):
                self.put(status="waiting", waiting_for=need["id"], wake_at=FAR)
            self.assertEqual(self.w(), before)

    def test_naming_a_need_links_it_and_asking_again_links_it_again(self):
        need = self.open(work_ids=None)
        out = self.put(status="waiting", waiting_for=need["id"][:13])
        self.assertEqual((out["waiting_question_ids"], out["waiting_for"]), ([need["question_id"]], need["id"]))
        self.answer(need)
        self.assertEqual(self.w()["status"], "ready")
        again = needs.ask_again(self.store, need["id"], "The office one.", "n2")
        self.assertEqual(self.w()["waiting_question_ids"], [again["question_id"]])

    def test_a_note_on_a_wait_that_names_a_settled_need_is_saved(self):
        need = self.open()
        asked = self.store.question_ask("rowan", "Scope?", key="r")["id"]
        self.put(status="waiting", waiting_for="%s and %s" % (need["id"], asked))
        needs.close(self.store, need["id"], "withdrawn", "We keep the old plan")
        self.assertNotIn("warning", self.put(note="still waiting for Rowan"))
        self.assertEqual(self.w()["waiting_question_ids"], [asked])

    def test_an_older_wait_takes_a_note_with_a_warning_but_no_new_reason(self):
        old = self.old_wait()
        path = self.store.workspace / "x.log"
        path.write_text("ok")
        for change in (dict(note="n"), dict(evidence=[dict(level="observed", ref=str(path))]), dict(priority=4),
                       dict(status="waiting", waiting_for=old["waiting_for"], note="same words")):
            with self.subTest(change=change):
                self.assertIn("Nothing will end this wait", self.put(**change)["warning"])
        self.assertEqual((self.w()["note"], self.w()["priority"], len(self.w()["evidence"])), ("same words", 4, 1))
        self.assertNotIn("warning", self.w())
        with self.assertRaisesRegex(ValueError, "Nothing will end"):
            self.put(waiting_for="David, still")
        self.assertNotIn("warning", self.put(wake_at=FAR))
        self.store.employee_tools = True  # the tool's schema has no null, so ask the store as the tool does
        with self.assertRaisesRegex(ValueError, "Nothing will end"):
            self.store.work_put(id=self.work["id"], wake_at=None)
        self.store.employee_tools = False
        self.assertNotIn("warning", self.put(status="ready"))

    def test_the_command_line_and_routines_are_not_held_to_it(self):
        self.put(note="a tool call first")
        self.assertEqual(self.old_wait()["status"], "waiting")
        self.store._save("works", dict(self.w(), routine=dict(kind="compact")), "test.routine")
        self.assertNotIn("warning", self.put(note="dormant"))

    def test_a_repeated_call_returns_what_it_did(self):
        first = self.put(status="waiting", wake_at=FAR, key="w")
        self.store.work_put(id=self.work["id"], wake_at=None, waiting_for="x")
        self.assertEqual(self.put(status="waiting", wake_at=FAR, key="w")["id"], first["id"])


class PlainQuestionTests(_Base):
    def setUp(self):
        super().setUp()
        self.server = Server(self.store)

    def ask(self, **change):
        return self.server.call("question_ask", dict(dict(to="david", body="Which plan?", key="q"), **change))

    def test_a_plain_question_to_a_human_names_the_missing_fields(self):
        with self.assertRaises(ValueError) as refused:
            self.ask(work_id=self.work["id"])
        for word in ("need_open", "kind", "title", "recommendation", "impact", "done_when"):
            self.assertIn(word, str(refused.exception))
        self.assertEqual((self.store.question_list(), self.store.outbox_list()), ([], []))
        need = self.server.call("need_open", dict(FULL, detail="Which plan?", key="q"))  # same text, same key
        self.assertIn("Which plan?", self.store._get("questions", need["question_id"])["body"])

    def test_colleagues_and_ideas_that_block_nothing_stay_plain(self):
        self.assertEqual(self.ask(to="rowan", work_id=self.work["id"])["status"], "open")
        self.assertEqual(self.ask(body="[suggest] A smaller plan", key="s")["status"], "open")
        for link in (dict(work_id=self.work["id"]), dict(work_ids=[self.work["id"]])):
            with self.subTest(link=link), self.assertRaisesRegex(ValueError, "can't block a work"):
                self.ask(body="[suggest] A smaller plan", key="s2", **link)

    def test_an_interrupted_session_can_repeat_an_older_question(self):
        asked = self.store.question_ask("david", "Which plan?", key="q")
        self.assertEqual(self.ask()["id"], asked["id"])
        with self.assertRaisesRegex(ValueError, "different"):
            self.ask(body="Something else?")

    def test_the_command_line_may_still_ask_plainly(self):
        self.assertEqual(self.store.question_ask("david", "Which plan?", key="q")["status"], "open")


class DoctorTests(_Base):
    def waits(self):
        report = doctor.diagnose(self.home, launchd=lambda label: None)
        return report["waits"], {f["code"]: f for f in report["findings"] if f["code"].startswith("waits_")}

    def test_a_home_without_needs_or_waits(self):
        self.assertEqual(self.waits(), (dict(no_reason=0, clock_only=0, needs_to_check=0), {}))

    def test_counts(self):
        need = self.open()
        self.answer(need)  # to_check; its work is ready
        self.open("n2", title="Who signs?", work_ids=[self.store.work_put("Has a question")["id"]])
        text = self.store.work_put("Text only", status="waiting", waiting_for="via David")
        clock = self.store.work_put("Clock only", status="waiting", wake_at=FAR)
        routine = self.store.work_put("Routine", status="waiting", wake_at=FAR)
        self.store._save("works", dict(routine, routine=dict(kind="dream")), "test.routine")
        self.assertEqual(self.waits()[0]["needs_to_check"], 0)  # just answered: its session comes first
        question = self.store._get("questions", need["question_ids"][-1])
        long_ago = datetime.now(timezone.utc) - timedelta(minutes=needs.TO_CHECK_MINUTES + 1)
        self.store._save("questions", dict(question, answered_at=long_ago.strftime("%Y-%m-%dT%H:%M:%S.%fZ")), "test.old")
        counts, found = self.waits()
        self.assertEqual(counts, dict(no_reason=1, clock_only=1, needs_to_check=1))
        self.assertIn(text["id"], found["waits_no_reason"]["detail"])
        self.assertIn(clock["id"], found["waits_clock_only"]["detail"])
        self.assertEqual({f["level"] for f in found.values()}, {"warning", "info"})

    def test_a_wait_from_before_links_were_stored(self):
        self.store.question_ask("rowan", "Scope?", work_id=self.work["id"], key="r")
        work = self.store._get("works", self.work["id"])
        work.pop("waiting_question_id"), work.pop("waiting_question_ids")
        self.store._save("works", work, "test.legacy")
        self.assertEqual(self.waits()[0]["no_reason"], 0)


if __name__ == "__main__":
    unittest.main()
