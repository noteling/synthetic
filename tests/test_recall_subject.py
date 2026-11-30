"""#135 recall R1: a query-mode memory_search page with matches also counts the other active memories filed under a
match's subject (more_on_subject, at most 3 subjects) and names the exact subject= call (more). Codex GO with
rulings event-27a72c6c: active only under the page's superseded/alias/subjects= rules; at most 3 entries even with
500 memories under one subject, page within max_bytes; the hint names the exact call."""

import json
import tempfile
import unittest
from pathlib import Path

from synthetics.roster import CompanyStore
from synthetics.store import Store
from tests.test_i97_empty_result import KEYS, Case
from tests.test_roster_tools import ROWAN, person


class MoreOnSubject(Case):
    def setUp(self):
        super().setUp()
        for name in ["larch", "birch", "solo"] + ["subj%d" % i for i in range(6)]:
            self.s.entity_put(name, name, "project")

    def larch_home(self):
        """The #135 fixture shape: m1 names Larch; m2, m3 are about Larch but share no word with an identity query."""
        m1 = self.s.memory_put("larch", "Aster works on project", "Aster role: engineer on Larch.", source="t")
        m2 = self.s.memory_put("larch", "M2 milestone", "M2 (SQLite sync) shipped on 11-26.", source="t")
        m3 = self.s.memory_put("larch", "open finding", "CSV export drops SKU column.", source="t")
        return m1, m2, m3

    def test_r1_hit_page_counts_the_rest_of_the_subject(self):
        m1, _, _ = self.larch_home()
        out = self.mem({"query": "Aster role"})
        self.assertEqual([m["id"] for m in out["memories"]], [m1["id"]])
        self.assertEqual(out["more_on_subject"], {"larch": 2})
        self.assertEqual(out["more"], Store.MEMORY_MORE % '"larch"')
        self.assertIn('call memory_search with subject="larch"', out["more"])
        self.assertNotIn("newest", out)
        self.assertNotIn("empty", out)

    def test_r2_hint_call_returns_the_counted_memories(self):
        self.larch_home()
        out = self.mem({"query": "Aster role"})
        subject = next(iter(out["more_on_subject"]))
        follow = self.mem({"subject": subject})
        values = " ".join(m["value"] for m in follow["memories"])
        self.assertIn("SQLite", values)
        self.assertIn("SKU", values)
        self.assertEqual(len(follow["memories"]), 1 + out["more_on_subject"][subject])

    def test_r3_no_key_when_nothing_else_on_subject(self):
        self.larch_home()
        self.s.memory_put("solo", "lonely fact", "Only one about solo.", source="t")
        out = self.mem({"query": "lonely"})
        self.assertEqual(set(out), KEYS)
        out = self.mem({"query": "M2 SQLite"})  # also matches by rank: page is not filled by every-word hits only
        self.assertTrue(out["memories"])

    def test_r4_active_only(self):
        _, m2, _ = self.larch_home()
        self.s.memory_put("larch", "M2 milestone", "M2 did not ship on 11-26; it slipped to December.", source="t",
                          replaces=m2["id"])
        out = self.mem({"query": "Aster role"})
        self.assertEqual(out["more_on_subject"], {"larch": 2})  # m3 + m4; m2 is superseded
        out = self.mem({"query": "Aster role", "include_superseded": True})
        self.assertEqual(out["more_on_subject"]["larch"], 2)

    def test_r5_subject_filter_and_page_members_excluded(self):
        self.larch_home()
        self.s.memory_put("birch", "Aster also", "Aster role elsewhere.", source="t")
        self.s.memory_put("birch", "birch two", "Second birch.", source="t")
        out = self.mem({"query": "Aster role", "subject": "larch"})
        self.assertEqual(set(out["more_on_subject"]), {"larch"})
        out = self.mem({"query": "Aster role"})
        self.assertEqual(out["more_on_subject"], {"larch": 2, "birch": 1})
        out = self.mem({"query": "Aster role", "limit": 30})
        on_page = {m["id"] for m in out["memories"]}
        self.assertEqual(sum(out["more_on_subject"].values()),
                         sum(1 for m in self.s._all("memories") if m["subject"] in out["more_on_subject"]
                             and m["id"] not in on_page and not m.get("superseded_by")))

    def test_r7_big_subject_stays_three_entries_within_budget(self):
        for s in range(6):
            for i in range(500 if s == 0 else 20):
                self.s.memory_put("subj%d" % s, "fact %d" % i, "note number %d about subj%d" % (i, s), source="t")
            self.s.memory_put("subj%d" % s, "anchor", "Zebra anchor for subj%d" % s, source="t")
        out = self.mem({"query": "Zebra anchor"})
        self.assertEqual(len(out["memories"]), 6)
        self.assertLessEqual(len(out["more_on_subject"]), Store.MEMORY_MORE_SUBJECTS)
        self.assertEqual(next(iter(out["more_on_subject"])), "subj0")
        self.assertEqual(out["more_on_subject"]["subj0"], 500)
        self.assertIn('subject="subj0"', out["more"])
        text = self.call("memory_search", {"query": "Zebra anchor"})
        self.assertLessEqual(len(text.encode()), 32000)
        small = self.s.memory_search("Zebra anchor", max_bytes=1024)
        if "more" in small:
            self.assertLessEqual(len(json.dumps(small, ensure_ascii=False).encode()), 1024 - Store.PAGE_ENVELOPE)
        self.assertEqual(small["memories"], Store._fit(self.s.memory_search("Zebra anchor", limit=30)[:30], 1024,
                                                        Store._json_size, None))

    def test_r8_dropped_before_memories_under_tight_budget(self):
        self.s.memory_put("larch", "Zebra hit", "x" * 300, source="t")
        for i in range(3):
            self.s.memory_put("larch", "other %d" % i, "o", source="t")
        roomy = self.s.memory_search("Zebra", max_bytes=2048)
        self.assertEqual((len(roomy["memories"]), roomy["more_on_subject"]), (1, {"larch": 3}))
        # Grow the one hit until page + keys no longer fit: the memory stays whole, both keys go together.
        for n in range(300, 2000, 20):
            self.s.memory_put("larch", "Zebra hit", "x" * n, source="t", replaces=self.s.memory_search(
                "Zebra hit", max_bytes=32000)["memories"][0]["id"])
            page = self.s.memory_search("Zebra", max_bytes=2048)
            self.assertEqual(len(page["memories"]), 1)
            self.assertEqual("more" in page, "more_on_subject" in page)
            if "more" in page:
                self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()),
                                     2048 - Store.PAGE_ENVELOPE)
            else:
                break
        else:
            self.fail("keys never dropped")
        self.assertEqual(page["memories"][0]["value"], "x" * n)

    def test_r9_non_query_pages_unchanged(self):
        self.larch_home()
        self.assertNotIn("more_on_subject", self.mem({}))
        self.assertNotIn("more_on_subject", self.mem({"limit": 1}))  # newest listing, not a query: unchanged
        self.assertNotIn("more_on_subject", self.mem({"subject": "larch"}))
        self.assertNotIn("more_on_subject", self.mem({"query": "Aster", "since": "2000-01-01T00:00:00Z"}))
        self.assertIsInstance(self.s.memory_search("Aster role"), list)  # plain Store list unchanged


class AliasCount(unittest.TestCase):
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
                                          "value": "reviews Noteling", "kind": "fact", "source": "s",
                                          "replaces": None, "created_at": "2026-11-17T00:00:00Z",
                                          "superseded_by": None}, "memory.created")
        self.store.memory_put(ROWAN, "Quokka", "Rowan's Quokka note.", source="t")
        self.store.memory_put(ROWAN, "third", "Another.", source="t")

    def test_r6_alias_labels_count_as_one_subject(self):
        out = self.store.memory_search("Quokka", max_bytes=32000)
        self.assertEqual(out["more_on_subject"], {ROWAN: 2})
        out = self.store.memory_search("Quokka", subject="rowan", max_bytes=32000)
        self.assertEqual(out["more_on_subject"], {ROWAN: 2})
