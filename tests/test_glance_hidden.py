"""A find whose every hit is hidden is not plain success: status found_hidden_only, ok false, visible_hits, a sentence.

Noteling's exit 0 means "at least one match in the read, hidden included" (Quill, noteling#219); per-hit `visible`
exists since Noteling 0.10.5. Reports are built like Rowan's Walmart run on 0.10.24 (33 hidden "Add to cart" copies,
900-element cap, truncated). Fake reader only; no screen."""

import json
import tempfile
import unittest
from pathlib import Path

from synthetics import glance, lookout, sharedstatus
from synthetics.mcp import Server
from synthetics.store import Store
from tests.test_glance import HIT, PAGE, PAGE_WORDS, Fake

HIDDEN = dict(HIT, visible=False, frame=[0, 0, 0, 0])
BASE_ROW_KEYS = {"id", "run_id", "at", "ok", "exit", "status", "counts", "find", "browser"}
HEAD = "but none is on screen (all hidden or off-screen), so don't tell the human it's in view."
TRUNCATED = ("Noteling matched 33 copies of that name, but none is on screen (all hidden or off-screen), so don't "
             "tell the human it's in view. The read stopped at Noteling's element limit, so the page holds more than "
             "was read; the one on screen may be in the part not read.")
ONE_ELSE = ("Noteling matched 1 copy of that name, but none is on screen (all hidden or off-screen), so don't tell "
            "the human it's in view. It may be further down the page, behind a closed menu, or a hidden carousel copy.")


def found(hits, match="exact", **extra):
    value = {"name": "Add to cart", "match": match, "count": len(hits), "unique": len(hits) == 1, "hits": hits}
    value.update(extra)
    return value


def report(find, truncated=False, loading=False, exit_code=0):
    return {"ok": exit_code == 0, "exit": exit_code, "find": find,
            "page": dict(PAGE, elements=900, truncated=truncated, loading=loading)}


class HiddenOnlyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.store = Store(self.home)
        self.store.initialize("Rowan", "maintainer")
        self.run = self.store.run_begin()["id"]
        self.bound = Store(self.home, run_id=self.run)
        self.server = Server(self.bound, run_id=self.run)
        self.addCleanup(setattr, glance, "reader", None)
        (self.home / glance.OPT_IN).write_text('{"enabled": true}', encoding="utf-8")

    def tearDown(self):
        self.bound.close()
        self.store.close()
        self.tmp.cleanup()

    def glance(self, rep, **arguments):
        glance.reader = Fake(rep)
        arguments.setdefault("find", "Add to cart")
        if arguments["find"] is None:
            del arguments["find"]
        return self.server.call("screen_glance", arguments)

    def row(self):
        return glance.recent(self.store)[0]

    # T1 Walmart shape: 33 hidden copies on a truncated read
    def test_33_hidden_copies_on_a_truncated_read_are_found_hidden_only(self):
        result = self.glance(report(found([HIDDEN] * 33), truncated=True), role="button")
        self.assertEqual(result["status"], "found_hidden_only")
        self.assertIs(result["ok"], False)
        self.assertEqual(result["exit"], 0)
        self.assertEqual(result["visible_hits"], 0)
        self.assertEqual(result["explanation"], TRUNCATED)
        self.assertEqual(len(result["find"]["hits"]), 33)   # the hits still reach the employee
        row = self.row()
        self.assertEqual((row["status"], row["ok"], row["exit"]), ("found_hidden_only", False, 0))

    # T2 not truncated, not loading; one copy says "1 copy" (Codex Q4)
    def test_one_hidden_copy_says_1_copy_and_further_down(self):
        result = self.glance(report(found([HIDDEN])))
        self.assertEqual(result["status"], "found_hidden_only")
        self.assertEqual(result["explanation"], ONE_ELSE)
        self.assertNotIn("1 copies", result["explanation"])

    def test_two_hidden_copies_say_copies(self):
        result = self.glance(report(found([HIDDEN] * 2)))
        self.assertTrue(result["explanation"].startswith("Noteling matched 2 copies of that name, " + HEAD))

    # T3
    def test_loading_page_gets_the_loading_clause(self):
        result = self.glance(report(found([HIDDEN] * 2), loading=True))
        self.assertTrue(result["explanation"].endswith(" The page was still loading; a later glance may see more."))
        both = self.glance(report(found([HIDDEN] * 2), loading=True, truncated=True))
        self.assertTrue(both["explanation"].endswith("may be in the part not read."))   # truncated wins

    # T4 one visible among 33 stays ok (guard on status; visible_hits is new)
    def test_one_visible_copy_stays_ok_with_visible_hits(self):
        result = self.glance(report(found([HIDDEN] * 32 + [HIT]), truncated=True))
        self.assertEqual((result["status"], result["ok"]), ("ok", True))
        self.assertEqual(result["visible_hits"], 1)
        self.assertNotIn("explanation", result)
        single = self.glance(report(found([HIT])))
        self.assertEqual((single["status"], single["visible_hits"]), ("ok", 1))

    # T5 Noteling's own count wins over the hits when it is usable
    def test_notelings_visible_count_wins_over_the_hits(self):
        result = self.glance(report(found([HIDDEN] * 2 + [HIT], visible=0)))
        self.assertEqual((result["status"], result["visible_hits"]), ("found_hidden_only", 0))
        self.assertIn("3 copies", result["explanation"])
        other = self.glance(report(found([HIDDEN] * 3, visible=2)))
        self.assertEqual((other["status"], other["ok"], other["visible_hits"]), ("ok", True, 2))

    # T6 an unusable count is ignored and the hits decide
    def test_an_unusable_visible_count_falls_back_to_the_hits(self):
        for bad in (True, False, -1, 4, "0", 0.0, None, [0]):
            with self.subTest(visible=bad):
                hidden = self.glance(report(found([HIDDEN] * 3, visible=bad)))
                self.assertEqual((hidden["status"], hidden["visible_hits"]), ("found_hidden_only", 0))
                shown = self.glance(report(found([HIDDEN, HIT, HIDDEN], visible=bad)))
                self.assertEqual((shown["status"], shown["visible_hits"]), ("ok", 1))

    # T7 (guard) hits not a list and no usable count: unknown, no flag, no visible_hits
    def test_no_hit_list_and_no_count_flags_nothing(self):
        for hits in (None, "x", {"visible": False}):
            with self.subTest(hits=hits):
                value = found([HIDDEN] * 2)
                value["hits"] = hits
                result = self.glance(report(value))
                self.assertEqual((result["status"], result["ok"]), ("ok", True))
                self.assertNotIn("visible_hits", result)
        counted = found([HIDDEN] * 2, visible=0)
        counted["hits"] = None
        flagged = self.glance(report(counted))   # Noteling's own count is enough
        self.assertEqual((flagged["status"], flagged["visible_hits"]), ("found_hidden_only", 0))

    def test_hit_visible_must_be_true_not_truthy(self):
        result = self.glance(report(found([dict(HIT, visible=1), dict(HIT, visible="yes")])))
        self.assertEqual((result["status"], result["visible_hits"]), ("found_hidden_only", 0))

    # T8 stored row, status.json and Lookout show the status; no new keys; no page words
    def test_status_json_and_lookout_show_found_hidden_only_without_new_keys(self):
        result = self.glance(report(found([HIDDEN] * 33, match="alike"), truncated=True))
        status = sharedstatus.read(self.home)
        rows = {g["id"]: g for g in status["glances"]}
        self.assertEqual(rows[result["glance_id"]]["status"], "found_hidden_only")
        self.assertIs(rows[result["glance_id"]]["ok"], False)
        self.assertEqual(set(rows[result["glance_id"]]), BASE_ROW_KEYS)
        self.assertEqual(set(self.row()), BASE_ROW_KEYS)
        html = lookout.team_page(self.home.parent, agents={})
        self.assertIn("found_hidden_only", html)
        stored = "\n".join([row[0] for t in ("glances", "audit") for row in self.store.db.execute(
            "SELECT data FROM %s" % t)] + [json.dumps(status), html])
        for needle in PAGE_WORDS:
            self.assertNotIn(needle, stored)

    # T9
    def test_tool_description_says_found_hidden_only(self):
        text = glance.TOOLS[0]["description"]
        self.assertIn("found_hidden_only (ok false)", text)
        self.assertIn("visible_hits", text)

    # T10 (guard) other exits and no-find reads are unchanged
    def test_other_exits_and_plain_reads_are_unchanged(self):
        plain = self.glance({"ok": True, "exit": 0, "page": dict(PAGE)}, find=None)
        self.assertEqual((plain["status"], plain["ok"]), ("ok", True))
        self.assertNotIn("visible_hits", plain)
        missing = self.glance(report(found([]), exit_code=1))
        self.assertEqual(missing["status"], "not_found")
        self.assertNotIn("visible_hits", missing)
        partial = self.glance(report(found([HIDDEN] * 2), truncated=True, exit_code=5))
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["explanation"], glance.SENTENCES[5])
        self.assertNotIn("visible_hits", partial)
        zero = self.glance(report(dict(found([]), count=0, match="none")))
        self.assertEqual(zero["status"], "ok")
        self.assertNotIn("visible_hits", zero)

    # T11 an alike match that is all hidden is flagged too
    def test_alike_hidden_only_is_flagged(self):
        result = self.glance(report(found([HIDDEN] * 4, match="alike")))
        self.assertEqual((result["status"], result["visible_hits"]), ("found_hidden_only", 0))
        self.assertIn("4 copies", result["explanation"])


if __name__ == "__main__":
    unittest.main()
