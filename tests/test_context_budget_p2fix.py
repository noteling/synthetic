"""#164 P2-fix: the dream selection's own room and refusal texts that a model can act on (Codex GO event-3d2e9b0d:
A + D, d1 for all three dream writes, d2 guidance, d3 last_review.views; additions 1 and 3)."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from synthetics import contextbudget, routines
from synthetics.mcp import Server
from synthetics.promptcontext import render_context
from synthetics.store import Store


def render(ctx):
    return render_context(ctx, preamble="")


def write_config(home, budget):
    (Path(home) / "runtime.json").write_text(json.dumps({"context_budget": budget}))


def ids(value):
    return json.dumps({"ids": list(value)})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "employee"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.me = self.store.initialize("Vesper", "Maintainer")["id"]
        self.store.entity_put("synthetics", "Synthetics", "project")

    def big_self(self):
        """A Vesper-like self file: many self-subject notes, rendered up to its 4 KB cap."""
        for i in range(40):
            self.store.memory_put(self.me, "how I work %02d: always check the thing" % i,
                                  "standing rule %02d " % i + "keep it set " * 12, kind="procedure",
                                  source="event-%032x" % (1000 + i))
        sections = self.store._roster_sections(self.store.identity(), [], [], [])
        return len(json.dumps(sections["self"], ensure_ascii=False, indent=2).encode())

    def picks(self, n, size=40, prefix="pick"):
        return [self.store.memory_put("synthetics", "%s %02d rare constraint" % (prefix, i),
                                      "value %02d " % i + "detail " * size, kind="preference",
                                      source="event-%032x" % i)["id"] for i in range(n)]

    def dream_routine(self):
        at = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%H:%M")
        return self.store.routine_seed(["dream"], dream_at=at)["created"][0]["work_id"]

    def dream_session(self):
        work = self.store._routines("dream")[0]["id"] if self.store._routines("dream") else self.dream_routine()
        run = self.store.run_begin()
        sess = Store(self.home, run_id=run["id"])
        self.addCleanup(sess.close)
        return work, run, sess

    def due(self, sess, run):
        return [i for i in sess.routines_due(sess.run_get(run["id"])) if i["kind"] == "dream"][0]

    def rearm(self, sess, run, work):
        return sess.routine_rearm(work, "dream review", cycle=self.due(sess, run)["cycle"])

    def end(self, run):
        self.store.run_finish(run["id"], "done")

    def select(self, sess, chosen, replaces=None):
        return sess.memory_put(self.me, routines.LONG_TERM_SELECTION, ids(chosen), kind="belief",
                               source="dream review", replaces=replaces)


class T1Room(Base):
    def test_selection_room_independent_of_self_file(self):
        self.assertGreater(self.big_self(), 3500)  # a self file near its 4 KB cap (~1 300 est. tokens)
        chosen = self.picks(4, size=40)
        _, run, sess = self.dream_session()
        needed, room = contextbudget.selection_room(sess, routines.LONG_TERM_SELECTION, self.me, chosen)
        self.assertEqual(room, 1000)
        self.assertGreater(needed, 600)  # would not fit next to the self file under the shared 2 000 cap
        view = self.select(sess, chosen)
        self.assertEqual(json.loads(view["value"])["ids"], chosen)
        more = self.picks(4, size=60, prefix="extra")
        with self.assertRaisesRegex(ValueError, "over its room"):
            self.select(sess, chosen + more, replaces=view["id"])
        self.end(run)

    def test_cap_is_operator_tunable(self):
        chosen = self.picks(2, size=60)
        write_config(self.home, {"mode": "measure", "caps": {"selection": 200}})
        _, run, sess = self.dream_session()
        with self.assertRaisesRegex(ValueError, r"200 left \(context_budget\.caps\.selection\)"):
            self.select(sess, chosen)
        self.end(run)


class T2RefusalText(Base):
    def test_room_fit_prefix_costs_and_order_hint(self):
        chosen = self.picks(12, size=60)
        _, run, sess = self.dream_session()
        fit = contextbudget.selection_fit(sess, routines.LONG_TERM_SELECTION, self.me, chosen)
        with self.assertRaises(ValueError) as caught:
            self.select(sess, chosen)
        text = str(caught.exception)
        self.assertIn("1000 left (context_budget.caps.selection)", text)
        self.assertRegex(text, r"In your order the first %d IDs fit \(about %d\)" % (fit["fit"], fit["fit_tokens"]))
        self.assertTrue(0 < fit["fit"] < 12)
        for ident, cost in fit["costs"][:10]:
            self.assertIn("%s %d" % (ident, cost), text)
        self.assertNotIn(chosen[10], text)
        self.assertIn("+2 more", text)
        self.assertIn("nothing was saved", text)
        self.assertIn("Write it again BEFORE routine_rearm: routine_rearm closes the dream window.", text)
        # The fitting prefix it names is accepted as is.
        self.select(sess, chosen[:fit["fit"]])
        self.end(run)


class T3PostRearm(Base):
    def test_post_rearm_text_for_all_three_dream_writes(self):
        [m] = self.picks(1)
        work, run, sess = self.dream_session()
        self.rearm(sess, run, work)
        writes = {
            routines.LONG_TERM_SELECTION: lambda: self.select(sess, [m]),
            routines.WORKING_CONTEXT: lambda: sess.memory_put(self.me, routines.WORKING_CONTEXT, "ctx",
                                                              kind="belief", source="x"),
            routines.PROJECT_DIGEST: lambda: sess.memory_put("synthetics", routines.PROJECT_DIGEST,
                                                             ids(["pm-x"]), kind="belief", source="x"),
        }
        for predicate, write in writes.items():
            with self.assertRaises(ValueError) as caught:
                write()
            self.assertEqual(str(caught.exception),
                             "%s: the dream window closed at routine_rearm in this session; the %s was not saved. "
                             "The next dream can write it." % (predicate, predicate))
        self.end(run)
        # Another session (not the one that re-armed) keeps today's text.
        other = self.store.run_begin()
        later = Store(self.home, run_id=other["id"])
        self.addCleanup(later.close)
        for predicate in (routines.LONG_TERM_SELECTION, routines.WORKING_CONTEXT):
            with self.assertRaisesRegex(ValueError, "this session has no dream routine in routines_due"):
                if predicate == routines.WORKING_CONTEXT:
                    later.memory_put(self.me, predicate, "ctx", kind="belief", source="x")
                else:
                    self.select(later, [m])
        self.end(other)


class T4ViewsWritten(Base):
    def test_refused_write_leaves_null_written_view_named(self):
        big = self.store.memory_put("synthetics", "a very large memory", "word " * 2000, source="x")["id"]
        work, run, sess = self.dream_session()
        context = sess.memory_put(self.me, routines.WORKING_CONTEXT, "ctx", kind="belief", source="x")
        with self.assertRaisesRegex(ValueError, "over its room"):
            self.select(sess, [big])
        out = self.rearm(sess, run, work)
        views = out["routine"]["last_review"]["views"]
        self.assertEqual(views, {"working_context": context["id"], "long_term_selection": None,
                                 "project_digests": {}})
        self.assertEqual(self.store._get("works", work)["routine"]["last_review"]["views"], views)
        self.end(run)

    def test_valid_then_post_rearm_refusal_keeps_valid_id(self):
        """Codex addition 3: a valid selection, then routine_rearm, then a refused post-rearm write."""
        a, b = self.picks(2)
        work, run, sess = self.dream_session()
        view = self.select(sess, [a])
        out = self.rearm(sess, run, work)
        with self.assertRaisesRegex(ValueError, "window closed at routine_rearm"):
            self.select(sess, [a, b], replaces=view["id"])
        self.end(run)
        stored = self.store._get("works", work)["routine"]["last_review"]["views"]
        self.assertEqual(stored["long_term_selection"], view["id"])
        self.assertEqual(out["routine"]["last_review"]["views"]["long_term_selection"], view["id"])
        self.assertEqual(self.store.dream_view(routines.LONG_TERM_SELECTION)["id"], view["id"])

    def test_view_from_an_earlier_dream_is_not_claimed(self):
        [a] = self.picks(1)
        work, run, sess = self.dream_session()
        self.select(sess, [a])
        self.rearm(sess, run, work)
        self.end(run)
        # The next dream: the routine is due again; nothing written this time.
        w = self.store._get("works", work)
        r = dict(w["routine"])
        soon = (datetime.now(timezone.utc) + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        r["anchor_at"] = soon
        self.store._routine_save(w, r, soon, "test.due", wake_at=soon)
        work2, run2, sess2 = self.dream_session()
        out = self.rearm(sess2, run2, work2)
        self.assertIsNone(out["routine"]["last_review"]["views"]["long_term_selection"])
        self.end(run2)
        cons = contextbudget.consolidation_from(self.store._routines())
        self.assertIsNone(cons["views_written"]["long_term_selection"])

    def test_other_routines_carry_no_views(self):
        seeded = self.store.routine_seed(["hourly-check"], first={"hourly-check": "+1"})["created"][0]["work_id"]
        run = self.store.run_begin()
        sess = Store(self.home, run_id=run["id"])
        self.addCleanup(sess.close)
        due = [i for i in sess.routines_due(sess.run_get(run["id"])) if i["kind"] == "hourly-check"][0]
        out = sess.routine_rearm(seeded, "no change", cycle=due["cycle"])
        self.assertNotIn("views", out["routine"]["last_review"])
        self.end(run)


class T5Render(Base):
    def test_selection_renders_up_to_its_cap_beside_a_large_self(self):
        self.big_self()
        chosen = self.picks(4, size=40)
        work, run, sess = self.dream_session()
        self.select(sess, chosen)
        self.end(run)
        for i in range(30):
            self.store.memory_put("synthetics", "proc %02d" % i, "step " * 80, kind="procedure", source="x")
        write_config(self.home, {"mode": "enforce"})
        self.store.feed("codex-manager", "hello")
        run = self.store.run_begin()
        ctx = self.store.context(run_id=run["id"])
        ctx["events"] = ctx["pending_events"] = run["events"]
        ctx["run"] = run
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.store.run_finish(run["id"], "done")
        selected = [m["id"] for m in shown["long_term"] if m.get("selected")]
        self.assertEqual(selected, chosen)
        fill = [m for m in shown["long_term"] if not m.get("selected")]
        fixed = sum(len(json.dumps(shown[k], ensure_ascii=False, indent=2).encode())
                    for k in contextbudget.MEMORY_KEYS["long_term"] if k in shown and k != "long_term")
        fill_bytes = sum(len(json.dumps(m, ensure_ascii=False, indent=2).encode()) + 4 for m in fill)
        self.assertLessEqual(fill_bytes, 2000 * 3.0 - fixed)  # the fill keeps long_term minus self/people/views
        layer = record["layered"]["layers"]["long_term"]
        self.assertEqual(layer["cap"], 3000)
        self.assertFalse(layer["over"])
        self.assertNotIn("selection", record["layered"]["layers"])


class T6Config(Base):
    def test_defaults_and_bad_selection_cap(self):
        c = contextbudget.parse(None)
        self.assertEqual((c["caps"]["selection"], c["caps"]["memory"], c["total"]), (1000, 11000, 28000))  # #164 follow-up Q1
        bad = contextbudget.parse({"caps": {"selection": "lots"}})
        self.assertEqual(bad["caps"]["selection"], 1000)
        self.assertTrue(any("caps.selection" in p for p in bad["problems"]))
        self.assertEqual(contextbudget.parse({"caps": {"selection": 500}})["caps"]["selection"], 500)

    def test_doctor_reports_bad_selection_cap(self):
        from synthetics import doctor
        write_config(self.home, {"mode": "measure", "caps": {"selection": -5}})
        report = doctor.diagnose(self.home, launchd=lambda label: (False, None))
        found = [f for f in report["findings"] if f.get("code") == "context_budget_config"]
        self.assertTrue(any("caps.selection" in json.dumps(f) for f in found), found)
        self.assertEqual(report["context_budget"]["caps"]["selection"], 1000)


class T7Layers(Base):
    def test_dream_layers_carry_selection_room_within_bound(self):
        write_config(self.home, {"mode": "measure", "caps": {"selection": 800}})
        layers = contextbudget.dream_layers(self.store)
        self.assertEqual(layers["selection_room"], {"long_term_selection": 800, "project_digest": 1333})
        self.assertLessEqual(len(json.dumps(layers, ensure_ascii=False, indent=2).encode()),
                             contextbudget.LAYERS_INPUT_BYTES)


class T8Mcp(Base):
    def test_refusal_texts_reach_the_tool_result(self):
        chosen = self.picks(12, size=60)
        work, run, sess = self.dream_session()
        server = Server(sess, run_id=run["id"])
        args = {"subject": self.me, "predicate": routines.LONG_TERM_SELECTION, "value": ids(chosen),
                "kind": "belief", "source": "dream"}
        reply = server.respond({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "memory_put", "arguments": args}})
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("BEFORE routine_rearm", reply["result"]["content"][0]["text"])
        rearm = server.respond({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "routine_rearm", "arguments": {"work_id": work, "review": "r",
                                                   "cycle": self.due(sess, run)["cycle"]}}})
        value = json.loads(rearm["result"]["content"][0]["text"])
        self.assertIsNone(value["routine"]["last_review"]["views"]["long_term_selection"])
        again = server.respond({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                "params": {"name": "memory_put", "arguments": dict(args, value=ids(chosen[:1]))}})
        self.assertIn("window closed at routine_rearm in this session", again["result"]["content"][0]["text"])
        self.end(run)


class T9Guidance(unittest.TestCase):
    def test_step_3b_and_4_lines(self):
        text = (Path(routines.__file__).parent / "prompts" / "routines.md").read_text(encoding="utf-8")
        dream = text.split("## dream", 1)[1]
        self.assertIn("Write every view, and rewrite any refused one, before step 4: routine_rearm closes the dream "
                      "window, and later writes in this session are refused and not saved.", dream)
        self.assertIn("4. After the views, record coverage and re-arm", dream)
        self.assertIn("`layers.selection_room`", dream)


class Visibility(Base):
    def test_lookout_line_shows_what_the_dream_saved(self):
        from synthetics import lookout
        [a] = self.picks(1)
        work, run, sess = self.dream_session()
        self.select(sess, [a])
        self.rearm(sess, run, work)
        self.end(run)
        budget = dict(views=contextbudget.views_status(self.store),
                      consolidation=contextbudget.consolidation_from(self.store._routines()))
        line = lookout._budget_views_line(budget)
        self.assertIn("saved by that dream: long_term_selection", line)
        none = dict(budget, consolidation=dict(budget["consolidation"], views_written={
            "working_context": None, "long_term_selection": None, "project_digests": {}}))
        self.assertIn("saved by that dream: no view", lookout._budget_views_line(none))


if __name__ == "__main__":
    unittest.main()
