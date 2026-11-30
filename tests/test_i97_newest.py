"""#97 r1: an empty query-mode memory_search page with candidates also lists the newest few (at most 3) under
"newest", fitted to max_bytes and never cut; they are not matches. Codex GO with conditions event-b1e23bf1."""

import json
import re

from synthetics import floortools, mcp
from synthetics.store import Store
from tests.test_i97_empty_result import Case, KEYS


class Newest(Case):
    def test_f1_one_memory_home_lists_it(self):
        larch = self.larch()
        out = self.mem({"query": "Aster role team"})
        self.assertEqual(out["memories"], [])
        self.assertEqual([m["id"] for m in out["newest"]], [larch["id"]])
        self.assertEqual(out["newest"][0]["value"], "The project code name is Larch.")
        self.assertEqual(out["empty"], Store.MEMORY_EMPTY_NEWEST % 1)
        self.assertIn("not matches", out["empty"])

    def test_f2_hit_page_has_no_newest(self):
        self.larch()
        text = self.call("memory_search", {"query": "Larch"})
        self.assertEqual(set(json.loads(text)), KEYS)
        self.assertEqual(set(self.s.memory_search("Larch", limit=1, max_bytes=32000)), KEYS)

    def test_f3_small_budget_fits_or_drops_newest(self):
        big = "x" * 1500
        for i in range(3):
            self.s.memory_put("topic", "shelf %d" % i, big, source="t")
        out = self.s.memory_search("zzzz", max_bytes=1024)
        self.assertEqual((out["memories"], out["capped"]), ([], False))
        self.assertNotIn("newest", out)  # no memory fits whole: none is cut
        self.assertEqual(out["empty"], Store.MEMORY_EMPTY % 3)
        out = self.s.memory_search("zzzz", max_bytes=4200)
        self.assertEqual(len(out["newest"]), 1)
        self.assertLessEqual(len(json.dumps(out).encode()), 4200 - Store.PAGE_ENVELOPE)
        for m in out["newest"]:
            self.assertEqual(m["value"], big)

    def test_f4_empty_home_has_no_newest(self):
        out = self.mem({"query": "Aster"})
        self.assertNotIn("newest", out)
        self.assertEqual(out["empty"], Store.MEMORY_NONE)

    def test_f5_subject_filter_limits_newest(self):
        self.s.memory_put("topic", "a", "one", source="t")
        other = self.s.memory_put(self.me, "b", "two", source="t")
        out = self.mem({"query": "zzzz", "subject": "topic"})
        self.assertEqual([m["subject"] for m in out["newest"]], ["topic"])
        self.assertNotIn(other["id"], [m["id"] for m in out["newest"]])
        out = self.mem({"query": "zzzz", "subject": "nobody-here"})
        self.assertNotIn("newest", out)
        self.assertEqual(out["empty"], Store.MEMORY_EMPTY % 2)

    def test_f6_superseded_only_when_asked(self):
        old = self.larch()["id"]
        new = self.s.memory_put("topic", "project code name", "Now Birch.", source="t", replaces=old)["id"]
        self.assertEqual([m["id"] for m in self.mem({"query": "zzzz"})["newest"]], [new])
        both = [m["id"] for m in self.mem({"query": "zzzz", "include_superseded": True})["newest"]]
        self.assertEqual(set(both), {old, new})

    def test_f7_text_names_only_meeting_tools(self):
        offered = set(floortools.READ_ONLY)
        every_tool = {t["name"] for t in mcp.TOOLS} | {"roster_get"}
        words = set(re.findall(r"[a-z_]+", Store.MEMORY_EMPTY_NEWEST))
        self.assertLessEqual(words & every_tool, offered)
        self.assertNotIn("roster_get", Store.MEMORY_EMPTY_NEWEST)
        self.assertEqual(Store.MEMORY_EMPTY_NEWEST.count("%d"), 1)

    def test_f8_big_home_caps_newest_at_three_newest_first(self):
        ids = [self.s.memory_put("topic", "shelf %d" % i, "box %d" % i, source="t")["id"] for i in range(50)]
        text = self.call("memory_search", {"query": "zzzz"})
        out = json.loads(text)
        self.assertEqual([m["id"] for m in out["newest"]], ids[::-1][:3])
        self.assertLessEqual(len(text.encode()), 32000)
        self.assertEqual(len(self.mem({"query": "zzzz", "limit": 2})["newest"]), 2)
        self.assertEqual(out["active_total"], 50)
