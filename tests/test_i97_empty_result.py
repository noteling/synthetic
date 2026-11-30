"""#97: an empty memory_search page in query mode says the memory isn't empty (active_total, subject_total, a fixed
"empty" text). Non-empty pages, since= pages and plain Store lists are unchanged. Codex GO event-8613fcb4."""

import json
import re
import tempfile
import unittest
from pathlib import Path

from synthetics import floortools, mcp
from synthetics.floormeeting import Meeting
from synthetics.roster import CompanyStore
from synthetics.store import Store
from tests.test_f2_compact_search import Case as F2Case
from tests.test_roster_tools import ROWAN, person

KEYS = {"memories", "capped"}


class Case(F2Case):
    def larch(self):
        return self.s.memory_put("topic", "project code name", "The project code name is Larch.", source="t")

    def mem(self, arguments):
        return json.loads(self.call("memory_search", arguments))


class EmptyPage(Case):
    def test_1_self_query_in_one_memory_home(self):
        self.larch()
        out = self.mem({"query": "Aster role team"})
        self.assertEqual(out["memories"], [])
        self.assertEqual(out["active_total"], 1)
        self.assertNotIn("subject_total", out)
        self.assertEqual(out["empty"], Store.MEMORY_EMPTY_NEWEST % 1)  # r1: the newest is listed (test_i97_newest)
        self.assertIn("not an empty memory (1 active)", out["empty"])

    def test_2_hit_page_is_byte_identical_and_has_no_new_keys(self):
        self.larch()
        self.assertEqual(self.mem({"query": "Alex"})["active_total"], 1)
        text = self.call("memory_search", {"query": "Larch"})
        out = json.loads(text)
        self.assertEqual(set(out), KEYS)
        self.assertEqual(len(out["memories"]), 1)
        self.assertFalse(out["capped"])
        many = self.s.memory_search("Larch", limit=1, max_bytes=32000)
        self.assertEqual(set(many), KEYS)

    def test_3_subject_total(self):
        for i in range(30):
            self.s.memory_put("topic", "shelf %d" % i, "box %d" % i, source="t")
        out = self.mem({"query": "anything", "subject": self.me})
        self.assertEqual((out["subject_total"], out["active_total"]), (0, 30))
        out = self.mem({"query": "zzzz", "subject": "topic"})
        self.assertEqual((out["subject_total"], out["active_total"]), (30, 30))

    def test_4_empty_home(self):
        out = self.mem({"query": "Aster"})
        self.assertEqual(out["active_total"], 0)
        self.assertEqual(out["empty"], Store.MEMORY_NONE)
        self.assertEqual(self.mem({})["empty"], Store.MEMORY_NONE)

    def test_5_since_pages_and_plain_lists_unchanged(self):
        self.larch()
        page = self.s.memory_search("zzzz", since="2000-01-01T00:00:00Z", max_bytes=32000)
        self.assertFalse({"active_total", "subject_total", "empty"} & set(page))
        self.assertEqual(self.s.memory_search("zzzz"), [])

    def test_6_superseded_not_counted_unless_asked(self):
        old = self.larch()["id"]
        self.s.memory_put("topic", "project code name", "Now Birch.", source="t", replaces=old)
        self.assertEqual(self.mem({"query": "zzzz"})["active_total"], 1)
        self.assertEqual(self.mem({"query": "zzzz", "include_superseded": True})["active_total"], 2)

    def test_8_text_names_only_meeting_tools(self):
        offered = set(floortools.READ_ONLY)
        every_tool = {t["name"] for t in mcp.TOOLS} | {"roster_get"}
        for text in (Store.MEMORY_EMPTY, Store.MEMORY_NONE, Store.MEMORY_EMPTY_NEWEST):
            words = set(re.findall(r"[a-z_]+", text))
            self.assertLessEqual(words & every_tool, offered, text)
            self.assertNotIn("roster_get", text)
        self.assertIn("entities", Store.MEMORY_EMPTY)
        self.assertEqual(Store.MEMORY_EMPTY.count("%d"), 1)


class AliasSubject(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = Store(root / "manager")
        self.addCleanup(self.store.close)
        self.me = self.store.initialize("Codex", "manager")["id"]
        with CompanyStore.at_root(root) as co:
            co.append([person(ROWAN, "Rowan", "Noteling maintainer"), person(self.me, "Codex", "manager"),
                       {"kind": "alias", "body": {"alias": "rowan", "id": ROWAN, "source": "operator statement",
                                                  "certainty": "stated"}}], author="operator", operator=True)
        with self.store._tx():  # a pre-roster memory filed under the alias string
            self.store._save("memories", {"id": "memory-" + "a" * 32, "subject": "rowan", "predicate": "p",
                                          "value": "v", "kind": "fact", "source": "s", "replaces": None,
                                          "created_at": "2026-11-17T00:00:00Z", "superseded_by": None},
                             "memory.created")

    def test_subject_total_uses_the_alias_set(self):
        for given in (ROWAN, "Rowan", "rowan"):
            out = self.store.memory_search("zzzz", subject=given, max_bytes=32000)
            self.assertEqual((out["memories"], out["subject_total"], out["active_total"]), ([], 1, 1), given)


class MeetingRun(unittest.TestCase):
    def test_7_meeting_server_returns_the_same_keys(self):
        class Fake:
            def submit(self, turn):
                pass
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "aster"
        store = Store(home)
        self.addCleanup(store.close)
        store.initialize("Aster", "engineer")
        store.entity_put("topic", "Topic", "project")
        store.memory_put("topic", "project code name", "Larch.", source="t")
        store.meeting_begin("m1", "stand")
        hold = store.meeting_attach("m1")
        run = store.meeting_run_begin("m1", hold["token"])
        bound = Store(home, run_id=run["id"])
        self.addCleanup(bound.close)
        server = mcp.Server(bound, run_id=run["id"])
        Meeting(home, "m1", Fake()).begin()
        out = server.call("memory_search", {"query": "Aster role team"})
        self.assertEqual((out["memories"], out["active_total"]), ([], 1))
        self.assertEqual(out["empty"], Store.MEMORY_EMPTY_NEWEST % 1)
        self.assertEqual([m["value"] for m in out["newest"]], ["Larch."])


if __name__ == "__main__":
    unittest.main()
