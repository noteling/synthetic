"""Lantern F4 (Codex event-68fd914a, 12-04): questions that are still open when Lantern starts or catches up reach the
portal, like open works do.

The live portal (telemetry, Lantern start "now") showed "Nothing needed from you" while Codex had three questions
open to David: they were asked before Lantern's first export, and the start snapshot carried open works only. Now the
start snapshot also carries every open question (same read transaction as the cursor), and a home that started
before this change gets one catch-up snapshot of its open questions. Contract fields only; never a question body.
"""
import json
from datetime import timedelta
from pathlib import Path
from unittest import mock

from synthetics import lantern
from synthetics.store import Store
from tests.test_lantern import CODEX, NOW, Base

PEOPLE = {"people": {"david": {"id": "david", "kind": "human", "name": "David"}}, "aliases": {}}


class OpenQuestions(Base):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(lantern, "company_people", return_value=PEOPLE)
        patcher.start()
        self.addCleanup(patcher.stop)

    def open_ids(self):
        """The server's view: a question is open once opened and never closed."""
        opened = {e["data"]["question_id"] for e in self.ingest.of_type("question.opened")}
        closed = {e["data"]["question_id"] for e in self.ingest.of_type("question.closed")}
        return opened - closed

    def opened_for(self, qid):
        return [e for e in self.ingest.of_type("question.opened") if e["data"]["question_id"] == qid]

    def test_start_now_snapshot_carries_questions_open_before_the_first_export(self):
        store, emp = self.make_home()
        wid = store.work_put("Portal slice")["id"]
        q_open = store.question_ask("david", "QUESTION-BODY-CANARY", work_id=wid, key="q1")
        q_gone = store.question_ask(CODEX, "withdrawn before start", key="q2")
        store.question_close(q_gone["id"], "obsolete")
        self.homes[emp]["start"] = "now"
        self.write_config()
        self.once()
        top = store.db.execute("SELECT MAX(seq) FROM audit").fetchone()[0]
        sent = self.opened_for(q_open["id"])
        self.assertEqual([e["id"] for e in sent], ["%s:snap:%d:%s" % (emp, top, q_open["id"])])
        self.assertEqual(sent[0]["data"], {"question_id": q_open["id"], "to": "david", "to_kind": "human",
                                           "work_id": wid, "asked_at": q_open["created_at"]})
        self.assertEqual(sent[0]["occurred_at"], q_open["created_at"])
        self.assertEqual(self.open_ids(), {q_open["id"]})
        self.assertFalse(self.opened_for(q_gone["id"]))
        self.assertNotIn(b"QUESTION-BODY-CANARY", self.ingest.sent_bytes())
        self.assertEqual(self.state(emp)["questions_snapshot_seq"], top)
        # a question open at start that closes later still closes
        store.feed("david", "yes", source="manual", external_id="a1")
        answer = [e for e in store.event_pending() if e.get("external_id") == "a1"][0]
        store.question_resolve(q_open["id"], answer["id"])
        self.once(now=NOW + timedelta(minutes=1))
        self.assertEqual(self.open_ids(), set())
        self.assertEqual(len(self.opened_for(q_open["id"])), 1)

    def test_a_home_started_before_f4_catches_up_its_open_questions_once(self):
        store, emp = self.make_home()
        self.homes[emp]["start"] = "now"
        self.write_config()
        self.once()
        wid = store.work_put("Long-running ask")["id"]
        q_open = store.question_ask("david", "asked while the old Lantern was down", work_id=wid, key="q3")
        # The state an older Lantern left: it already moved its cursor past the ask and knows nothing of F4.
        path = self.root / "lantern" / "state.json"
        state = json.loads(path.read_text())
        top = store.db.execute("SELECT MAX(seq) FROM audit").fetchone()[0]
        state["homes"][emp]["cursor"] = top
        state["homes"][emp].pop("questions_snapshot_seq", None)
        path.write_text(json.dumps(state))
        self.once(now=NOW + timedelta(minutes=1))
        sent = self.opened_for(q_open["id"])
        self.assertEqual([e["id"] for e in sent], ["%s:snap:%d:%s" % (emp, top, q_open["id"])])
        self.assertEqual(sent[0]["data"]["to_kind"], "human")
        self.assertEqual(self.open_ids(), {q_open["id"]})
        self.assertEqual(self.state(emp)["questions_snapshot_seq"], top)
        self.assertEqual(self.state(emp)["cursor"], top)
        # once only: later passes send no second snapshot
        requests = len(self.ingest.requests)
        self.once(now=NOW + timedelta(minutes=2))
        self.assertEqual(len(self.opened_for(q_open["id"])), 1)
        self.assertEqual(len(self.ingest.requests), requests)
        store.question_close(q_open["id"], "obsolete")
        self.once(now=NOW + timedelta(minutes=3))
        self.assertEqual(self.open_ids(), set())

    def test_catch_up_is_retried_after_a_failed_send(self):
        store, emp = self.make_home()
        self.homes[emp]["start"] = "now"
        self.write_config()
        self.once()
        q = store.question_ask("david", "q", key="q4")
        path = self.root / "lantern" / "state.json"
        state = json.loads(path.read_text())
        state["homes"][emp]["cursor"] = store.db.execute("SELECT MAX(seq) FROM audit").fetchone()[0]
        state["homes"][emp].pop("questions_snapshot_seq", None)
        path.write_text(json.dumps(state))
        self.ingest.script = [503]
        self.once(now=NOW + timedelta(minutes=1))
        self.assertFalse(self.opened_for(q["id"]))
        self.assertIsNone(self.state(emp)["questions_snapshot_seq"])
        self.once(now=NOW + timedelta(minutes=5))
        self.assertEqual(self.open_ids(), {q["id"]})

    def test_catch_up_pass_records_the_seen_line_it_carried(self):
        store, emp = self.make_home()
        self.homes[emp]["start"] = "now"
        self.write_config()
        self.once()
        store.question_ask("david", "q", key="q7")
        path = self.root / "lantern" / "state.json"
        state = json.loads(path.read_text())
        state["homes"][emp]["cursor"] = store.db.execute("SELECT MAX(seq) FROM audit").fetchone()[0]
        state["homes"][emp].pop("questions_snapshot_seq", None)
        path.write_text(json.dumps(state))
        later = NOW + timedelta(minutes=20)  # employee.seen is due again (SEEN_EVERY) on the catch-up pass
        self.once(now=later)
        self.assertEqual(self.state(emp)["last_seen_at"], lantern._iso(later))
        seen = [e for e in self.ingest.of_type("employee.seen")]
        self.once(now=later + timedelta(minutes=1))
        self.assertEqual(len(self.ingest.of_type("employee.seen")), len(seen))

    def test_start_all_replays_questions_without_a_snapshot(self):
        store, emp = self.make_home()
        q = store.question_ask("david", "q", key="q5")
        self.write_config()  # start "all" (Base default)
        self.once()
        self.assertEqual([e["id"] for e in self.opened_for(q["id"])],
                         ["%s:%d" % (emp, store.db.execute(
                             "SELECT seq FROM audit WHERE action = 'question.asked'").fetchone()[0])])
        self.assertEqual(self.state(emp)["questions_snapshot_seq"], 0)

    def test_snapshot_questions_and_cursor_in_one_read_transaction(self):
        store, emp = self.make_home()
        self.homes[emp]["start"] = "now"
        self.write_config()
        writer = Store(Path(self.homes[emp]["home"]))
        self.addCleanup(writer.close)
        asked = []

        def between():
            asked.append(writer.question_ask("david", "asked between", key="q6"))

        self.once(between=between)
        self.once(now=NOW + timedelta(minutes=1))
        sent = self.opened_for(asked[0]["id"])
        self.assertEqual(len(sent), 1)
        self.assertNotIn(":snap:", sent[0]["id"])
        self.assertEqual(self.open_ids(), {asked[0]["id"]})
