"""#177 (1): record on the run which works it touched (woke / wrote / sent), folded onto the run record at run end."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from synthetics import ledgerline
from synthetics.store import Store

CODEX = "employee-a22b6a2a8f524cd6b6800b0a620dbe06"
FOREIGN = "work-" + "a" * 32


class RunWorksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.op = Store(self.home)  # the worker / operator: run_id None
        self.addCleanup(self.op.close)
        self.op.initialize("Vesper", "Maintainer")
        self.key = "k" * 64
        self.op.channel_register("fieldpost", Store.credential_hash(self.key), ["fieldpost"], "test")
        self.w1 = self.op.work_put("one")["id"]
        self.w2 = self.op.work_put("two")["id"]
        self.w3 = self.op.work_put("three")["id"]

    def begin(self):
        run = self.op.run_begin()
        session = Store(self.home, run_id=run["id"])
        self.addCleanup(session.close)
        return run["id"], session

    def finish(self, run_id):
        return self.op.run_finish(run_id, "ok")

    def rows(self, run_id=None):
        sql = "SELECT run_id, work_id, how FROM run_works" + (" WHERE run_id=?" if run_id else "") + " ORDER BY rowid"
        return [tuple(r) for r in self.op.db.execute(sql, (run_id,) if run_id else ())]

    # -- woke ------------------------------------------------------------------------------------------
    def test_reminder_work_id_counts_as_woke(self):
        self.op.work_put(id=self.w1, status="waiting", waiting_for="x", wake_at="2099-01-01T00:00:00Z")
        self.op.reminder_set("2000-01-01T00:00:00Z", "look again", work_id=self.w1, key="r1")
        self.op.due_events()
        run_id, _ = self.begin()
        run = self.finish(run_id)
        self.assertEqual(run["work_ids"], [self.w1])
        self.assertEqual(run["attribution"], {"recorded": True, "how": {self.w1: ["woke"]}})

    def test_routine_work_due_counts_as_woke_and_quarantine_is_not_wrote(self):
        self.op.routine_seed(["hourly-check"], now="2000-01-01T00:00:00Z")
        routine = next(w for w in self.op.work_list() if isinstance(w.get("routine"), dict))
        self.op.due_events(now="2099-01-01T00:00:00Z")
        events = self.op.event_pending()
        self.assertTrue(any(e.get("kind") == "work_due" and e.get("work_id") == routine["id"] for e in events))
        run_id, _ = self.begin()
        run = self.finish(run_id)  # left ready: the worker quarantines it, which is not this session's write
        self.assertEqual(run["work_ids"], [routine["id"]])
        self.assertEqual(run["attribution"]["how"], {routine["id"]: ["woke"]})

    def test_found_work_ref_counts_as_woke(self):
        self.op.feed(CODEX, "fyi", source="fieldpost", external_id="r1", credential=self.key,
                     recipient_work_id=self.w2)
        run_id, _ = self.begin()
        self.assertEqual(self.finish(run_id)["work_ids"], [self.w2])

    def test_unknown_or_invalid_work_ref_counts_nothing(self):
        self.op.feed(CODEX, "fyi", source="fieldpost", external_id="r1", credential=self.key,
                     recipient_work_id=FOREIGN)
        self.op.feed(CODEX, "fyi", source="fieldpost", external_id="r2", credential=self.key,
                     recipient_work_id="not-a-work")
        events = self.op.event_pending()
        self.assertEqual([e["work_ref"]["found"] for e in events], [False, False])
        run_id, _ = self.begin()
        run = self.finish(run_id)
        self.assertEqual(run["work_ids"], [])
        self.assertEqual(run["attribution"], {"recorded": True, "how": {}})

    def test_ready_works_without_inputs_are_not_woke(self):
        # Codex Q2: a session started because works are ready names none of them as woke.
        run_id, _ = self.begin()
        self.assertEqual(self.op.run_get(run_id)["woke_by"], "work")
        self.assertEqual(self.finish(run_id)["work_ids"], [])

    # -- wrote -----------------------------------------------------------------------------------------
    def test_work_put_create_update_evidence_cancel_count_as_wrote(self):
        run_id, s = self.begin()
        made = s.work_put("new", key="k-new")["id"]
        s.work_put(id=self.w1, note="progress")
        s.work_put(id=self.w2, evidence=[{"level": "attempted", "ref": "https://example.invalid/pr/1"}])
        s.work_put(id=self.w3, status="cancelled", cancel_reason="obsolete")
        run = self.finish(run_id)
        self.assertEqual(run["work_ids"], [made, self.w1, self.w2, self.w3])
        self.assertTrue(all(h == ["wrote"] for h in run["attribution"]["how"].values()))

    def test_keyed_work_put_replay_counts_as_wrote(self):
        run_id, s = self.begin()
        s.work_put(id=self.w1, note="once", key="same")
        self.finish(run_id)
        run_id, s = self.begin()
        s.work_put(id=self.w1, note="once", key="same")  # replay: returns the earlier result, nothing saved
        self.assertEqual(self.finish(run_id)["work_ids"], [self.w1])

    def test_operator_store_records_nothing(self):
        self.op.work_put(id=self.w1, note="by the operator")
        self.op.message_send("david", "hi", work_id=self.w1, key="m-op")
        self.assertEqual(self.rows(), [])

    def test_refused_write_leaves_no_row(self):
        self.op.work_put(id=self.w3, status="cancelled", cancel_reason="gone")
        run_id, s = self.begin()
        with self.assertRaises(ValueError):
            s.question_ask("david", "ok?", work_id=self.w3, key="q-done")
        self.assertEqual(self.rows(run_id), [])

    # -- sent ------------------------------------------------------------------------------------------
    def test_message_and_question_work_ids_count_as_sent(self):
        run_id, s = self.begin()
        s.message_send("david", "status", work_id=self.w1, key="m1")
        s.question_ask("david", "which?", work_ids=[self.w2, self.w3], key="q1")
        run = self.finish(run_id)
        self.assertEqual(run["work_ids"], [self.w1, self.w2, self.w3])
        # question_ask also moves the linked works to waiting: a works save, so wrote as well (Codex Q1)
        self.assertEqual(run["attribution"]["how"][self.w1], ["sent"])
        self.assertEqual(run["attribution"]["how"][self.w2], ["wrote", "sent"])

    def test_recipient_work_id_is_not_counted(self):
        run_id, s = self.begin()
        s.message_send(CODEX, "for your work", recipient_work_id=FOREIGN, key="m-foreign")
        self.assertEqual(self.finish(run_id)["work_ids"], [])

    def test_keyed_message_replay_counts_as_sent(self):
        run_id, s = self.begin()
        s.message_send("david", "status", work_id=self.w1, key="m1")
        self.finish(run_id)
        run_id, s = self.begin()
        s.message_send("david", "status", work_id=self.w1, key="m1")
        self.assertEqual(self.finish(run_id)["attribution"]["how"], {self.w1: ["sent"]})

    # -- fold --------------------------------------------------------------------------------------------
    def test_order_woke_first_then_first_touched(self):
        self.op.feed(CODEX, "fyi", source="fieldpost", external_id="r1", credential=self.key,
                     recipient_work_id=self.w3)
        run_id, s = self.begin()
        s.work_put(id=self.w2, note="a")
        s.message_send("david", "b", work_id=self.w1, key="m-b")
        s.work_put(id=self.w3, note="c")
        run = self.finish(run_id)
        self.assertEqual(run["work_ids"], [self.w3, self.w2, self.w1])
        self.assertEqual(run["attribution"]["how"][self.w3], ["woke", "wrote"])

    def test_finish_fail_and_interrupt_fold_the_same_way(self):
        ends = {}
        for how in ("finished", "failed", "interrupted"):
            run_id, s = self.begin()
            s.work_put(id=self.w1, note=how)
            if how == "finished":
                ends[how] = self.op.run_finish(run_id, "ok")
            elif how == "failed":
                ends[how] = self.op.run_fail(run_id, "boom")
            else:
                self.assertEqual(self.op.recover_runs(), 1)
                ends[how] = self.op.run_get(run_id)
        for how, run in ends.items():
            self.assertEqual(run["status"], how)
            self.assertEqual(run["work_ids"], [self.w1], how)
            self.assertEqual(run["attribution"], {"recorded": True, "how": {self.w1: ["wrote"]}}, how)

    def test_satchel_restore_interrupt_folds_too(self):
        from synthetics import satchel
        run_id, s = self.begin()
        s.work_put(id=self.w1, note="a")
        out = satchel._restore_store(self.op, "move", "t", "lost", "a.tar", {})
        self.assertEqual(out["interrupted_runs"], [run_id])
        run = self.op.run_get(run_id)
        self.assertEqual(run["status"], "interrupted")
        self.assertEqual(run["work_ids"], [self.w1])
        self.assertEqual(run["attribution"], {"recorded": True, "how": {self.w1: ["wrote"]}})

    def test_satchel_archive_carries_rows_and_recreate_folds_them(self):
        import tempfile as _t
        from synthetics import satchel
        run_id, s = self.begin()
        s.work_put(id=self.w2, note="mid-run")
        root = Path(self.tmp.name + "-satchel")
        root.mkdir()
        self.addCleanup(lambda: __import__("shutil").rmtree(str(root), ignore_errors=True))
        (root / "out").mkdir()
        archive = satchel.extract(self.home, root / "out")["archive"]
        satchel.recreate(archive, root / "new", source_lost=True, attest="fixture restoration")
        with Store(root / "new") as new:
            run = new.run_get(run_id)
            self.assertEqual(run["status"], "interrupted")
            self.assertEqual(run["work_ids"], [self.w2])

    def test_run_rows_are_per_run(self):
        run_a, s = self.begin()
        s.work_put(id=self.w1, note="a")
        self.finish(run_a)
        run_b, s = self.begin()
        s.work_put(id=self.w2, note="b")
        self.assertEqual(self.finish(run_b)["work_ids"], [self.w2])

    # -- views and export --------------------------------------------------------------------------------
    def test_snapshot_recent_runs_do_not_show_the_fields(self):
        run_id, s = self.begin()
        s.work_put(id=self.w1, note="a")
        self.finish(run_id)
        run_id, s = self.begin()
        shown = s.context(run_id)["recent_runs"]
        done = [r for r in shown if r["status"] == "finished"]
        self.assertTrue(done)
        self.assertTrue(all("work_ids" not in r and "attribution" not in r for r in shown))
        self.assertIn("work_ids", self.op.run_list(5)[1])

    def test_ledgerline_export_and_audit_carry_work_ids(self):
        old = self.op.run_begin()
        self.finish(old["id"])
        # a run recorded before #177: strip the fields as an old home would have them
        record = self.op.run_get(old["id"])
        record.pop("work_ids")
        record.pop("attribution")
        self.op.db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(record), old["id"]))
        run_id, s = self.begin()
        s.work_put(id=self.w1, note="a")
        self.finish(run_id)
        lines = [line for line in ledgerline.export_runs(self.home, audit=True)]
        runs = {line["run_id"]: line for line in lines if line["kind"] == "run"}
        self.assertNotIn("work_ids", runs[old["id"]])
        self.assertNotIn("attribution", runs[old["id"]])
        self.assertEqual(runs[run_id]["work_ids"], [self.w1])
        self.assertEqual(runs[run_id]["attribution"], {"recorded": True, "how": {self.w1: ["wrote"]}})
        audits = [line for line in lines if line["kind"] == "audit" and line["action"] == "run.finished"
                  and line["record_id"] == run_id]
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["fields"]["work_ids"], [self.w1])
        self.assertEqual(audits[0]["fields"]["attribution"], {"recorded": True})

    def test_table_exists_on_an_older_home(self):
        self.op.db.execute("DROP TABLE run_works")
        self.op.close()
        reopened = Store(self.home)
        self.addCleanup(reopened.close)
        reopened.db.execute("SELECT run_id, work_id, how, first_at FROM run_works").fetchall()
        self.op = reopened


if __name__ == "__main__":
    unittest.main()
