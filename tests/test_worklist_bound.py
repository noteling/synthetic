"""#64: the MCP work_list is a bounded page of trimmed rows (Codex rulings event-7b9e5dc1)."""
import base64
import json
from pathlib import Path
import tempfile
import unittest

from synthetics.mcp import Server
from synthetics.store import Store


def size(value):
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


class WorkListBound(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Aster", "maintainer")
        self.server = Server(self.store)

    def put(self, title, **fields):
        return self.store.work_put(title, key="k-" + title[:40] + str(len(title)), **fields)

    def follow(self, args):
        ids, pages, page = [], 0, self.server.call("work_list", args)
        while True:
            pages += 1
            self.assertLessEqual(size(page), args.get("max_bytes", 32000))
            ids += [row["id"] for row in page["entries"]]
            if not page["next_cursor"]:
                return ids, pages, page
            extra = {"max_bytes": args["max_bytes"]} if "max_bytes" in args else {}
            page = self.server.call("work_list", dict(extra, cursor=page["next_cursor"]))

    def test_large_home_pages_under_32000_and_covers_every_work_once(self):
        evidence = [{"level": "attempted", "ref": "https://example.com/e%d" % i} for i in range(20)]
        made = []
        for i in range(300):
            work = self.put("work %03d" % i, note="n" * 2048, evidence=evidence)
            made.append(work["id"])
        self.assertGreater(size(self.store.work_list()), 32000)  # the unbounded store list this replaces
        ids, pages, last = self.follow({})
        self.assertGreater(pages, 1)
        self.assertEqual(sorted(ids), sorted(made))
        self.assertEqual(len(ids), len(set(ids)))
        row = last["entries"][-1]
        self.assertEqual((row["note_len"], row["note_truncated"], len(row["note"])), (2048, True, 300))
        self.assertEqual(row["evidence_count"], 20)
        self.assertNotIn("evidence", row)
        self.assertEqual(len(self.store.work_get(row["id"])["note"]), 2048)  # work_get stays the full read

    def test_huge_title_is_cut_so_the_row_stays_under_1024_bytes(self):
        self.put("T" * 10240)
        page = self.server.call("work_list", {"max_bytes": 1024})
        (row,) = page["entries"]
        self.assertLess(size(row), 1024)
        self.assertEqual((row["title_len"], row["title_truncated"], len(row["title"])), (10240, True, 300))

    def test_every_text_field_is_cut_and_a_row_too_big_for_a_small_budget_is_refused(self):
        self.put("T" * 400, waiting_for="w" * 5000, status="waiting", description="d" * 300, note="n" * 301)
        (row,) = self.server.call("work_list", {})["entries"]
        self.assertEqual((row["waiting_for_len"], len(row["waiting_for"])), (5000, 300))
        self.assertEqual((row["note_len"], len(row["note"])), (301, 300))
        self.assertEqual(row["description"], "d" * 300)
        self.assertNotIn("description_truncated", row)
        # Rows are cut, never chunked: one that doesn't fit max_bytes is refused, naming work_get.
        with self.assertRaisesRegex(ValueError, "cannot fit the next row.*work_get " + row["id"]):
            self.server.call("work_list", {"max_bytes": 1024})

    def test_default_is_open_rows_in_engine_order_with_closed_count(self):
        low = self.put("low", priority=1)
        high = self.put("high", priority=5)
        waiting = self.put("wait", priority=3, status="waiting", waiting_for="x", wake_at="2999-01-01T00:00:00Z")
        old = self.put("old closed")
        self.store.work_put(id=old["id"], status="cancelled", cancel_reason="r")
        new = self.put("new closed")
        self.store.work_put(id=new["id"], status="cancelled", cancel_reason="r")
        page = self.server.call("work_list", {})
        self.assertEqual([r["id"] for r in page["entries"]], [high["id"], waiting["id"], low["id"]])
        self.assertEqual((page["status"], page["total"], page["closed_count"]), ("open", 3, 2))
        every = self.server.call("work_list", {"status": "all"})
        self.assertEqual([r["id"] for r in every["entries"]],
                         [high["id"], waiting["id"], low["id"], new["id"], old["id"]])
        closed = self.server.call("work_list", {"status": "cancelled"})
        self.assertEqual([r["id"] for r in closed["entries"]], [new["id"], old["id"]])
        self.assertEqual([r["id"] for r in self.server.call("work_list", {"status": "waiting"})["entries"]],
                         [waiting["id"]])

    def test_changed_work_makes_the_cursor_stale_and_bad_arguments_are_refused(self):
        for i in range(12):
            self.put("w%d" % i, note="x" * 300)
        page = self.server.call("work_list", {"max_bytes": 1024})
        self.assertTrue(page["next_cursor"])
        self.server.call("work_list", {"max_bytes": 1024, "cursor": page["next_cursor"]})  # unchanged: accepted
        self.store.work_put(id=page["entries"][0]["id"], note="changed")
        with self.assertRaisesRegex(ValueError, "Stale continuation cursor"):
            self.server.call("work_list", {"max_bytes": 1024, "cursor": page["next_cursor"]})
        with self.assertRaisesRegex(ValueError, "cursor cannot be combined"):
            self.server.call("work_list", {"status": "open", "cursor": page["next_cursor"]})
        with self.assertRaisesRegex(ValueError, "status|enum|one of"):
            self.server.call("work_list", {"status": "finished"})
        with self.assertRaisesRegex(ValueError, "max_bytes|minimum|maximum"):
            self.server.call("work_list", {"max_bytes": 50000})
        with self.assertRaisesRegex(ValueError, "Invalid continuation cursor"):
            self.server.call("work_list", {"cursor": "bm90LWEtY3Vyc29y"})

    def test_identical_calls_give_identical_bytes_and_the_cursor_has_no_clock(self):
        for i in range(12):
            self.put("w%d" % i, note="x" * 300)
        first = json.dumps(self.server.call("work_list", {"max_bytes": 1024}))
        second = json.dumps(self.server.call("work_list", {"max_bytes": 1024}))
        self.assertEqual(first, second)
        state = json.loads(base64.urlsafe_b64decode(json.loads(first)["next_cursor"]))
        self.assertEqual(set(state), {"v", "status", "hash", "index"})

    def test_page_refuses_unknown_status_without_the_schema(self):
        from synthetics import worklist
        with self.assertRaisesRegex(ValueError, "Unknown status"):
            worklist.page(self.store, {"status": "finished"})

    def test_store_work_list_is_unchanged(self):
        self.put("full", note="n" * 2048)
        (work,) = self.store.work_list()
        self.assertEqual(len(work["note"]), 2048)
        self.assertNotIn("note_truncated", work)


if __name__ == "__main__":
    unittest.main()
