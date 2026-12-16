"""#164 total refit (Codex GO event-4b2054cd, proposal reviews/i164-total/PROPOSAL.md): layered() trims each layer to
its own cap, and the caps add up to more than the total, so 6 of 102 enforce sessions went over the total by 235-1357
est. tokens. In enforce mode an over-total view is now rebuilt once with the project digest cap lowered first, then
the index cap, each by the overflow + 2% (+ a 100-token reserve for the refit's own notes) and never below half its cap. Work, rest, routines and events never yield.
Conditions: (1) every second-pass cut is in context_budget.cuts with its tool and args; (2) the record says a refit
happened and which caps it used; (3) measure mode is unchanged; still over after both floors keeps the reason."""
import json
import unittest

from synthetics import contextbudget

from tests.test_context_budget_writegrant import Base, render, write_config


class Refit(Base):
    def setUp(self):
        super().setUp()
        self.store.entity_put("synthetics", "Synthetics", "project")
        self.grant("synth", "write")
        for i in range(90):  # ~90 * 150 B: well over the 4000-token project cap
            self.lesson("synth", "LESSON-%03d " % i + "always check the evidence before acting on it " * 3)
        for i in range(150):  # the index fills its 1000-token cap
            self.store.memory_put("synthetics", "fact %03d about a merged change and its sha" % i,
                                  "value %03d " % i + "detail " * 20, source="event-%032x" % i)
        for i in range(3):  # work rows that must stay whole
            self.store.work_put(title="WORK-%d keep this row" % i, description="d" * 100, note="n" * 100)
        self.ctx = self.clock_session()

    def prepare(self, **budget):
        write_config(self.home, dict({"mode": "enforce", "total": 200000}, **budget))
        return contextbudget.prepare(self.store, self.ctx, render)

    def natural(self):
        """The layered total with no total pressure, and that view."""
        shown, record = self.prepare()
        self.assertNotIn("refit", record)
        return record["layered"]["total"]["est_tokens"], shown, record

    @staticmethod
    def rest(view):
        return {k: v for k, v in view.items() if contextbudget._layer_of(k) in ("work", "rest", "routines", "events")
                and k != "context_budget"}


class A_FitsWithProjectCut(Refit):
    def test_saved_indentation_avoids_total_refit(self):
        est, first, _ = self.natural()
        old = len(json.dumps(first, ensure_ascii=False, indent=2).encode())
        self.assertGreater(old, (est + 10) * 3)
        shown, record = self.prepare(total=est + 10)
        self.assertNotIn("refit", record)
        self.assertEqual(shown["project_knowledge"], first["project_knowledge"])
        self.assertEqual(record["layered"]["total"]["bytes"], len(render(shown).encode()))

    def test_over_by_1000_comes_back_under_by_the_project_digest(self):
        est, first, first_rec = self.natural()
        self.assertGreater(first_rec["layered"]["layers"]["project"]["est_tokens"], 3500)
        shown, record = self.prepare(total=est - 1000)
        self.assertFalse(record["layered"]["total"]["over"], record["layered"]["total"])
        self.assertNotIn("overflow_reason", record)
        self.assertIs(record["refit"], True)
        self.assertGreater(record["layered"]["total"]["cap"] - record["layered"]["total"]["est_tokens"], 0)
        caps = record["refit_caps"]
        self.assertTrue(2000 <= caps["project"] < 4000, caps)
        self.assertEqual(caps["index"], 1000)  # the project room alone covered it
        self.assertGreater(record["refit_from"], est - 1000)
        # the project layer actually shrank, below its own cap; the actionable layers are untouched
        layers = record["layered"]["layers"]
        self.assertLess(layers["project"]["est_tokens"], first_rec["layered"]["layers"]["project"]["est_tokens"] - 900)
        self.assertEqual(layers["project"]["cap"], 4000)  # accounting keeps the configured caps
        self.assertEqual(self.rest(shown), self.rest(first))
        self.assertEqual(shown["memory_index"], first["memory_index"])

    def test_1_second_pass_cut_is_in_cuts_with_tool_args_and_count(self):
        est, first, _ = self.natural()
        shown, record = self.prepare(total=est - 1000)
        kept = len(shown["project_knowledge"][0]["lines"])
        more = shown["project_knowledge"][0]["more"]
        cuts = [c for c in shown["context_budget"]["cuts"] if c["field"] == "project_knowledge"]
        self.assertEqual(len(cuts), 1)
        cut = cuts[0]
        self.assertEqual(cut["continue_with"], "project_memory_search")
        self.assertEqual(cut["args"], [{"project": "synth", "query": ""}])
        self.assertIn("%d of %d digest lines left out" % (more, kept + more), cut["what"])
        self.assertIn("refit", cut["what"])
        self.assertIn(str(record["refit_caps"]["project"]), cut["what"])

    def test_2_section_shows_the_refit_and_record_is_countable(self):
        est, _, _ = self.natural()
        shown, record = self.prepare(total=est - 1000)
        self.assertEqual(shown["context_budget"]["refit"], {"from_est": record["refit_from"],
                                                            "caps": record["refit_caps"]})
        json.dumps(record)  # stored as JSON on runs.context_budget


class B_StillOverKeepsReason(Refit):
    def test_beyond_both_floors_stays_over_with_reason_and_floor_caps(self):
        est, first, first_rec = self.natural()
        shown, record = self.prepare(total=est - 6000)
        self.assertTrue(record["layered"]["total"]["over"])
        self.assertTrue(record.get("overflow_reason"))
        self.assertIs(record["refit"], True)
        self.assertEqual(record["refit_caps"], {"project": 2000, "index": 500})
        self.assertLess(record["layered"]["total"]["est_tokens"], first_rec["layered"]["total"]["est_tokens"] - 2000)
        index_cuts = [c for c in shown["context_budget"]["cuts"] if c["field"] == "memory_index"]
        self.assertEqual(len(index_cuts), 1)
        self.assertEqual(index_cuts[0]["continue_with"], "memory_search")
        self.assertIn("refit", index_cuts[0]["what"])
        self.assertIn("500", index_cuts[0]["what"])
        self.assertEqual(self.rest(shown), self.rest(first))


class C_NoRefitWhenUnder(Refit):
    def test_under_total_has_no_second_pass(self):
        est, first, first_rec = self.natural()
        shown, record = self.prepare(total=est + 50)
        self.assertFalse(record["layered"]["total"]["over"])
        for key in ("refit", "refit_caps", "refit_from"):
            self.assertNotIn(key, record)
        self.assertNotIn("refit", shown["context_budget"])
        self.assertFalse(any("refit" in c["what"] for c in shown["context_budget"]["cuts"]))


class D_MeasureUnchanged(Refit):
    def test_3_measure_mode_is_byte_identical_and_never_refits(self):
        est, _, _ = self.natural()
        write_config(self.home, {"mode": "measure", "total": est - 1000})
        before = render(self.ctx)
        shown, record = contextbudget.prepare(self.store, self.ctx, render)
        self.assertIs(shown, self.ctx)
        self.assertEqual(render(shown), before)
        self.assertTrue(record["layered"]["total"]["over"])
        for key in ("refit", "refit_caps", "refit_from"):
            self.assertNotIn(key, record)


class E_Plan(unittest.TestCase):
    """The cap arithmetic on its own: overflow + 2% + the 100-token reserve, project first, floors at half."""
    caps = dict(contextbudget.DEFAULT_CAPS)

    def plan(self, over, project, index):
        acc = {"total": {"est_tokens": 28000 + over, "cap": 28000, "over": over > 0},
               "layers": {"project": {"est_tokens": project}, "index": {"est_tokens": index}}}
        return contextbudget.refit_caps(self.caps, acc)

    def test_project_takes_it_all_when_it_can(self):
        self.assertEqual(self.plan(1000, 4000, 1000), {"project": 4000 - 1120, "index": 1000})

    def test_project_below_cap_counts_from_its_use(self):
        self.assertEqual(self.plan(100, 3000, 1000), {"project": 3000 - 202, "index": 1000})

    def test_project_floor_then_index(self):
        self.assertEqual(self.plan(2200, 4000, 1000), {"project": 2000, "index": 1000 - 344})

    def test_both_floors(self):
        self.assertEqual(self.plan(5000, 4000, 1000), {"project": 2000, "index": 500})

    def test_small_project_gives_nothing(self):
        self.assertEqual(self.plan(300, 1500, 1000), {"project": 4000, "index": 1000 - 406})

    def test_not_over_is_none(self):
        self.assertIsNone(self.plan(0, 4000, 1000))


if __name__ == "__main__":
    unittest.main()
