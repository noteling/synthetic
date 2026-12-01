"""#64: compact MCP work_put echo (C1) and bounded MCP work_get (C2). Codex GO event-092cbf6d (A1-A4)."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synthetics.mcp import Server, TOOLS
from synthetics.store import Store

ROOT = Path(__file__).resolve().parents[1]
NOTE = "Freeze r0 checked: SHA256SUMS 0 failures, suites py3.14/py3.9 rc 0, mutants killed; see logs for detail."


def size(value):
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "employee"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Vesper", "Maintainer")
        self.ws = self.store.workspace
        self.server = Server(self.store)

    def items(self, n, start=0):
        out = []
        for i in range(start, start + n):
            if i % 2 == 0:
                path = self.ws / "reviews" / ("probe-%03d" % i) / "logs" / ("run-%03d.txt" % i)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("ok %d\n" % i)
                ref = str(path)
            else:
                ref = self.store.feed("employee-x", "evidence message %d" % i, source="fieldpost")["id"]
            out.append({"level": "observed", "ref": ref, "note": "%d %s" % (i, NOTE)})
        return out

    def big_work(self, n=150):
        work = self.store.work_put("P100 act: first live click on fixture", description="D" * 1200, note="N" * 1500,
                                   priority=100)
        for item in self.items(n):
            self.store.work_put(id=work["id"], evidence=[item])
        return work["id"]


class EchoTests(Base):
    def test_t1_status_only_update_on_150_items_is_compact(self):
        wid = self.big_work(150)
        out = self.server.call("work_put", {"id": wid, "note": "status-only update", "status": "ready"})
        self.assertLess(size(out), 4096)
        self.assertEqual(out["id"], wid)
        self.assertEqual(out["status"], "ready")
        self.assertEqual(out["evidence_count"], 150)
        self.assertEqual(out["evidence_added"], [])
        self.assertEqual(out["evidence_added_count"], 0)
        self.assertEqual(out["set"], ["note", "status"])
        self.assertEqual(out["title"], "P100 act: first live click on fixture")
        self.assertEqual(out["priority"], 100)
        self.assertEqual(out["full_record"], "work_get")
        self.assertNotIn("note", out)  # A1: never a field that reads as the work's own note
        self.assertNotIn("evidence", out)
        self.assertNotIn("description", out)

    def test_t2_one_relative_file_item_echoed_in_stored_form(self):
        (self.ws / "reviews").mkdir(parents=True, exist_ok=True)
        (self.ws / "reviews" / "test.log").write_text("665 OK\n")
        absolute = str((self.ws / "reviews" / "test.log").resolve())
        wid = self.big_work(4)
        out = self.server.call("work_put", {"id": wid, "status": "done",
                                            "evidence": [{"level": "observed", "ref": "reviews/test.log"}]})
        self.assertEqual(out["status"], "done")
        self.assertEqual(out["evidence_count"], 5)
        self.assertEqual(out["evidence_added_count"], 1)
        added = out["evidence_added"][0]
        self.assertEqual(added["ref"], absolute)
        self.assertEqual(added["ref_kind"], "file")
        self.assertEqual(added["check"]["path"], absolute)
        self.assertEqual(out["resolved"], {"reviews/test.log": absolute})
        self.assertNotIn("evidence_added_truncated", out)

    def test_t3_150_items_in_one_call_cut_newest_kept(self):
        work = self.store.work_put("Bulk")
        batch = self.items(150)
        out = self.server.call("work_put", {"id": work["id"], "evidence": batch})
        self.assertLess(size(out), 4096)
        self.assertEqual(out["evidence_count"], 150)
        self.assertEqual(out["evidence_added_count"], 150)
        self.assertTrue(out["evidence_added_truncated"])
        self.assertGreater(len(out["evidence_added"]), 0)
        self.assertLessEqual(size(out["evidence_added"]), 3000)
        self.assertEqual(out["evidence_added"][-1]["note"], batch[-1]["note"])  # newest kept, in stored order
        stored = self.store.work_get(work["id"])["evidence"]
        self.assertEqual(out["evidence_added"], stored[-len(out["evidence_added"]):])

    def test_t4_replay_with_same_key_is_compact(self):
        wid = self.big_work(150)
        args = {"id": wid, "note": "replayed", "key": "k1"}
        first = self.server.call("work_put", args)
        again = self.server.call("work_put", dict(args))
        self.assertLess(size(again), 4096)
        self.assertEqual(again["evidence_count"], 150)
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(again["updated_at"], first["updated_at"])
        self.assertEqual(again["set"], ["note"])

    def test_t5_waiting_fields_and_long_waiting_for_cut(self):
        work = self.store.work_put("Ask")
        question = self.store.question_ask("codex-manager", "Q?", key="q1", work_id=work["id"])
        long_text = "w" * 400 + " " + question["id"]
        out = self.server.call("work_put", {"id": work["id"], "status": "waiting", "waiting_for": long_text,
                                            "wake_at": "2099-01-01T00:00:00Z"})
        self.assertEqual(out["waiting_question_ids"], [question["id"]])
        self.assertTrue(out["wake_at"].startswith("2099-01-01T00:00:00"))
        self.assertEqual(len(out["waiting_for"]), 300)
        self.assertEqual(out["waiting_for_len"], len(long_text))
        self.assertTrue(out["waiting_for_truncated"])

    def test_t5b_reopened_work_echoes_evidence_floor(self):
        wid = self.big_work(3)
        self.store.work_put(id=wid, status="done", evidence=[self.items(1, start=10)[0]])
        out = self.server.call("work_put", {"id": wid, "status": "ready"})
        self.assertEqual(out["evidence_count"], 4)
        self.assertEqual(out["evidence_floor"], 4)  # A2: earlier evidence can't close it again
        self.assertIn("reopened_at", out)
        plain = self.server.call("work_put", {"id": self.store.work_put("Fresh")["id"], "note": "n"})
        self.assertNotIn("evidence_floor", plain)

    def test_t6_errors_unchanged(self):
        wid = self.store.work_put("Bare", note="no evidence")["id"]
        for args in ({"id": wid, "status": "done"}, {"id": wid, "status": "cancelled"},
                     {"id": wid, "status": "waiting"}):
            with self.assertRaises(ValueError) as mcp_error:
                self.server.call("work_put", args)
            fields = {k: v for k, v in args.items()}
            with self.assertRaises(ValueError) as store_error:
                self.store.work_put(**fields)
            self.assertEqual(str(mcp_error.exception), str(store_error.exception))

    def test_t7_store_and_cli_keep_the_full_record(self):
        wid = self.big_work(150)
        record = self.store.work_put(id=wid, note="store call")
        self.assertEqual(len(record["evidence"]), 150)
        self.assertEqual(record["description"], "D" * 1200)
        self.store.close()
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        env.pop("SYNTHETICS_SESSION_RUN", None)
        out = subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.home), "work", "update", wid,
                              "--note", "cli call"], capture_output=True, text=True, env=env, cwd=str(ROOT))
        self.assertEqual(out.returncode, 0, out.stderr)
        printed = json.loads(out.stdout)
        self.assertEqual(len(printed["evidence"]), 150)
        self.assertEqual(printed["note"], "cli call")

    def test_t10_receipt_hashes_compact_text_and_yield_kept(self):
        self.store.feed("david", "hello")
        run = self.store.run_begin()
        pending = self.store.meeting_begin("m1", "stand", grace=45)
        self.assertEqual(pending["yield_run"], run["id"])
        with Store(self.home, run_id=run["id"]) as bound:
            server = Server(bound, run_id=run["id"])
            value = server.call("work_put", {"title": "save my next step"})
            got = server.call("work_get", {"id": value["id"]})
        self.assertIn("a meeting is starting", value["yield"])
        self.assertIn("a meeting is starting", got["yield"])
        self.assertNotIn("evidence", value)
        lines = (self.home / "runs" / (run["id"] + ".mcp.jsonl")).read_text().splitlines()
        receipt = json.loads(lines[0])
        text = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.assertEqual(receipt["result"]["sha256"], hashlib.sha256(text).hexdigest())
        self.assertEqual(receipt["result"]["id"], value["id"])

    def test_t11_descriptions_name_work_get(self):
        tools = {tool["name"]: tool for tool in TOOLS}
        self.assertIn("work_get reads the whole work", tools["work_put"]["description"])
        self.assertIn("evidence_next_cursor", tools["work_get"]["description"])
        self.assertIn("max_bytes", tools["work_get"]["inputSchema"]["properties"])
        self.assertIn("evidence_cursor", tools["work_get"]["inputSchema"]["properties"])
        prompt = (ROOT / "synthetics" / "prompts" / "employee.md").read_text(encoding="utf-8")
        self.assertIn("work_get reads one whole work and pages long evidence", prompt)


class GetTests(Base):
    def test_t8_large_work_pages_every_item_once(self):
        wid = self.big_work(150)
        stored = self.store.work_get(wid)["evidence"]
        first = self.server.call("work_get", {"id": wid})
        self.assertLessEqual(size(first), 32000)
        self.assertEqual(first["evidence_total"], 150)
        self.assertTrue(first["evidence_partial"])  # A3: a page is never the whole history
        self.assertEqual(first["evidence"], stored[first["evidence_from"]:])
        self.assertEqual(first["description"], "D" * 1200)  # fits: not cut
        seen = list(first["evidence"])
        page, pages = first, 1
        while page["evidence_next_cursor"]:
            page = self.server.call("work_get", {"id": wid, "evidence_cursor": page["evidence_next_cursor"],
                                                 "max_bytes": 8000})
            self.assertLessEqual(size(page), 8000)
            self.assertTrue(page["evidence_partial"])
            self.assertEqual(page["evidence_total"], 150)
            seen = page["evidence"] + seen
            pages += 1
            self.assertLess(pages, 100)
        self.assertEqual(seen, stored)
        self.assertEqual(page["evidence_from"], 0)

    def test_t8_bad_cursor_and_budget_refused(self):
        wid = self.big_work(150)
        other = self.big_work(1)
        first = self.server.call("work_get", {"id": wid})
        for args in ({"id": other, "evidence_cursor": first["evidence_next_cursor"]},
                     {"id": wid, "evidence_cursor": "garbage"},
                     {"id": wid, "max_bytes": 100}):
            with self.assertRaises(ValueError):
                self.server.call("work_get", args)

    def test_t8_small_budget_cuts_description_and_note(self):
        wid = self.big_work(10)
        page = self.server.call("work_get", {"id": wid, "max_bytes": 2048})
        self.assertLessEqual(size(page), 2048)
        self.assertEqual(page["description_len"], 1200)
        self.assertTrue(page["note_truncated"])
        self.assertTrue(page["evidence_partial"])
        self.assertGreater(len(page["evidence"]), 0)

    def test_t9_small_work_identical_to_store(self):
        wid = self.big_work(3)
        self.assertEqual(json.dumps(self.server.call("work_get", {"id": wid}), ensure_ascii=False),
                         json.dumps(self.store.work_get(wid), ensure_ascii=False))
        self.assertEqual(json.dumps(self.server.call("work_get", {"id": wid, "max_bytes": 32000}),
                                    ensure_ascii=False),
                         json.dumps(self.store.work_get(wid), ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
