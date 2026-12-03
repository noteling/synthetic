"""#164 P2 rearm fix (Codex GO event-d65b9635): routine_rearm reads current_from before it writes this run's
coverage record, so a dream's `current` starts at the previous dream's cutoff, never at its own."""
import unittest
from datetime import datetime, timedelta, timezone

from synthetics import routines
from synthetics.store import Store

from tests.test_context_budget_p2 import Base

OLD_GAP = [{"reason": "history backfill capped", "from": "2026-11-17T12:00:00Z"}]


class FirstCurrentAfterCoverage(Base):
    """A home whose earlier dream recorded only `coverage` (no `current` record yet): the state every home was in
    when P2 landed."""

    def due_again(self, work):
        w = self.store._get("works", work)
        r = dict(w["routine"])
        soon = (datetime.now(timezone.utc) + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        r["anchor_at"] = soon
        self.store._routine_save(w, r, soon, "test.due", wake_at=soon)

    def earlier_dream(self):
        work = self.dream_routine()
        run, sess = self.dream_session()
        due = [i for i in sess.routines_due(sess.run_get(run["id"])) if i["kind"] == "dream"][0]
        sess.routine_rearm(work, "history only", cycle=due["cycle"], omissions=OLD_GAP)
        self.end(run)
        self.due_again(work)
        return work, run

    def second_dream(self, work):
        run, sess = self.dream_session()
        due = [i for i in sess.routines_due(sess.run_get(run["id"])) if i["kind"] == "dream"][0]
        return run, sess, due

    def test_a_current_between_previous_cutoff_and_own_start_is_accepted(self):
        work, first = self.earlier_dream()
        run, sess, due = self.second_dream(work)
        self.assertEqual(due["current_from"], first["started_at"])
        self.assertLess(first["started_at"], run["started_at"])
        # Read today up to a point after the previous cutoff but before this run began.
        sess.routine_rearm(work, "today partly read", cycle=due["cycle"], omissions=OLD_GAP,
                           current={"through": first["started_at"],
                                    "omissions": [{"reason": "rest of today unread", "from": first["started_at"]}]})
        self.end(run)
        routine = self.store._get("works", work)["routine"]
        self.assertEqual(routine["current"]["from"], first["started_at"])
        self.assertEqual(routine["current"]["through"], first["started_at"])
        self.assertEqual(routine["current"]["cutoff"], run["started_at"])
        self.assertEqual(routine["coverage"]["cutoff"], run["started_at"])

    def test_b_through_own_start_records_the_previous_cutoff_as_from(self):
        work, first = self.earlier_dream()
        run, sess, due = self.second_dream(work)
        sess.routine_rearm(work, "today read in full", cycle=due["cycle"], omissions=OLD_GAP,
                           current={"through": due["evidence_cutoff"]})
        self.end(run)
        routine = self.store._get("works", work)["routine"]
        self.assertEqual(routine["current"]["from"], first["started_at"])
        self.assertNotEqual(routine["current"]["from"], run["started_at"])
        self.assertEqual(routines.current_from(routine), run["started_at"])  # the next dream starts here

    def test_c_covered_through_with_current_also_reads_previous_cutoff(self):
        work, first = self.earlier_dream()
        run, sess, due = self.second_dream(work)
        sess.routine_rearm(work, "advanced history and today", cycle=due["cycle"],
                           covered_through="2026-11-17T11:00:00Z", omissions=OLD_GAP,
                           current={"through": due["evidence_cutoff"]})
        self.end(run)
        routine = self.store._get("works", work)["routine"]
        self.assertEqual(routine["current"]["from"], first["started_at"])
        self.assertEqual(routine["covered_through"], "2026-11-17T11:00:00.000000Z")

    def test_d_current_before_previous_cutoff_still_refused(self):
        work, first = self.earlier_dream()
        run, sess, due = self.second_dream(work)
        with self.assertRaisesRegex(ValueError, "before current_from %s" % first["started_at"]):
            sess.routine_rearm(work, "r", cycle=due["cycle"], omissions=OLD_GAP,
                               current={"through": "2026-11-01T00:00:00Z"})
        # The refused call left nothing behind: the coverage record is still the earlier dream's.
        routine = self.store._get("works", work)["routine"]
        self.assertEqual(routine["coverage"]["cutoff"], first["started_at"])
        self.assertNotIn("current", routine)
        self.end(run)

    def test_e_later_dream_reads_its_current_record(self):
        work, first = self.earlier_dream()
        run, sess, due = self.second_dream(work)
        sess.routine_rearm(work, "today", cycle=due["cycle"], omissions=OLD_GAP,
                           current={"through": due["evidence_cutoff"]})
        self.end(run)
        self.due_again(work)
        run3, sess3, due3 = self.second_dream(work)
        self.assertEqual(due3["current_from"], run["started_at"])
        sess3.routine_rearm(work, "today again", cycle=due3["cycle"], omissions=OLD_GAP,
                            current={"through": due3["evidence_cutoff"]})
        self.end(run3)
        routine = self.store._get("works", work)["routine"]
        self.assertEqual(routine["current"]["from"], run["started_at"])

    def test_f_current_only_dream_moves_current_from_but_not_coverage(self):
        work, first = self.earlier_dream()
        run, sess, due = self.second_dream(work)
        sess.routine_rearm(work, "today only", cycle=due["cycle"], current={"through": due["evidence_cutoff"]})
        self.end(run)
        routine = self.store._get("works", work)["routine"]
        self.assertEqual(routine["coverage"]["cutoff"], first["started_at"])  # no coverage args: record kept
        self.assertEqual(routine["current"]["from"], first["started_at"])
        self.due_again(work)
        run3, sess3, due3 = self.second_dream(work)
        self.assertEqual(due3["current_from"], run["started_at"])  # the newer current record wins
        sess3.routine_rearm(work, "history and today", cycle=due3["cycle"], omissions=OLD_GAP,
                            current={"through": run["started_at"]})
        self.end(run3)
        self.assertEqual(self.store._get("works", work)["routine"]["current"]["from"], run["started_at"])


if __name__ == "__main__":
    unittest.main()
