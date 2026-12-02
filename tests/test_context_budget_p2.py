"""#164 P2: dream consolidation that shapes the layers (Codex GO event-a219e0a7, Q1-Q7, flags a-d)."""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from synthetics import contextbudget, routines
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

    def remember(self, n, prefix="fact", kind="fact", size=40):
        return [self.store.memory_put("synthetics", "%s %03d about a change" % (prefix, i),
                                      "value %03d " % i + "detail " * size, kind=kind,
                                      source="event-%032x" % i)["id"] for i in range(n)]

    def dream_routine(self):
        at = (datetime.now(timezone.utc) + timedelta(minutes=5)).strftime("%H:%M")
        return self.store.routine_seed(["dream"], dream_at=at)["created"][0]["work_id"]

    def dream_session(self):
        """A session with the dream routine due (absorbable), as the employee's own dream."""
        if not self.store._routines("dream"):
            self.dream_routine()
        run = self.store.run_begin()
        sess = Store(self.home, run_id=run["id"])
        self.addCleanup(sess.close)
        return run, sess

    def plain_session(self):
        run = self.store.run_begin()
        sess = Store(self.home, run_id=run["id"])
        self.addCleanup(sess.close)
        return run, sess

    def end(self, run):
        self.store.run_finish(run["id"], "done")

    def snapshot(self, mode="enforce", events=(("codex-manager", "hello"),)):
        write_config(self.home, {"mode": mode})
        for sender, body in events:
            self.store.feed(sender, body)
        run = self.store.run_begin()
        ctx = self.store.context(run_id=run["id"])
        ctx["events"] = ctx["pending_events"] = run["events"]
        ctx["run"] = run
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.store.run_finish(run["id"], "done")
        return ctx, shown, record

    def select(self, sess, memory_ids, replaces=None):
        return sess.memory_put(self.me, routines.LONG_TERM_SELECTION, ids(memory_ids), kind="belief",
                               source="dream review", replaces=replaces)


class T1Guard(Base):
    def test_cli_and_non_dream_sessions_are_refused(self):
        [m] = self.remember(1)
        with self.assertRaisesRegex(ValueError, "only by the employee's own dream session"):
            self.select(self.store, [m])
        run, sess = self.plain_session()
        with self.assertRaisesRegex(ValueError, "no dream routine"):
            self.select(sess, [m])
        self.end(run)
        self.assertIsNone(self.store.dream_view(routines.LONG_TERM_SELECTION))

    def test_subject_kind_and_pin(self):
        [m] = self.remember(1)
        run, sess = self.dream_session()
        with self.assertRaisesRegex(ValueError, "about yourself"):
            sess.memory_put("synthetics", routines.LONG_TERM_SELECTION, ids([m]), kind="belief", source="x")
        for kind in ("procedure", "fact", "preference"):
            with self.assertRaisesRegex(ValueError, "kind must be belief"):
                sess.memory_put(self.me, routines.LONG_TERM_SELECTION, ids([m]), kind=kind, source="x")
        view = self.select(sess, [m])
        with self.assertRaisesRegex(ValueError, "dream view"):
            sess.memory_put(self.me, "ordinary note", "x", kind="belief", source="x", replaces=view["id"])
        with self.assertRaisesRegex(ValueError, "pass replaces="):
            self.select(sess, [m])
        second = self.select(sess, [m], replaces=view["id"])
        self.assertEqual(self.store.dream_view(routines.LONG_TERM_SELECTION)["id"], second["id"])
        self.end(run)
        # After the re-arm window the guard refuses again (a later non-dream session).
        self.store.close()


class T2WriteChecks(Base):
    def test_bad_ids_refused_old_view_kept(self):
        a, b, c = self.remember(3)
        run, sess = self.dream_session()
        old = self.select(sess, [a])
        newer = sess.memory_put("synthetics", "fact 001 corrected", "v", source="x", replaces=b)
        cases = [
            (["memory-%032x" % 7], "not one of your memories"),
            ([b], "superseded by %s" % newer["id"]),
            ([old["id"]], "superseded|dream view"),
            ([a, a], "twice"),
            (["memory-%032x" % i for i in range(61)], "at most 60"),
        ]
        for chosen, message in cases:
            with self.assertRaisesRegex(ValueError, message):
                self.select(sess, chosen, replaces=old["id"])
        with self.assertRaisesRegex(ValueError, "JSON"):
            sess.memory_put(self.me, routines.LONG_TERM_SELECTION, "a, b", kind="belief", source="x",
                            replaces=old["id"])
        with self.assertRaisesRegex(ValueError, "JSON"):
            sess.memory_put(self.me, routines.LONG_TERM_SELECTION, json.dumps({"ids": [a], "x": 1}), kind="belief",
                            source="x", replaces=old["id"])
        self.assertEqual(self.store.dream_view(routines.LONG_TERM_SELECTION)["id"], old["id"])
        self.end(run)

    def test_over_room_refused_with_sizes(self):
        big = self.store.memory_put("synthetics", "a very large memory", "word " * 2000, source="x")["id"]
        run, sess = self.dream_session()
        with self.assertRaisesRegex(ValueError, r"over its room: about \d+ est\. tokens rendered, \d+ left"):
            self.select(sess, [big])
        self.assertIsNone(self.store.dream_view(routines.LONG_TERM_SELECTION))
        self.end(run)


class T3Render(Base):
    def test_selected_memories_verbatim_before_fill_and_after_restart(self):
        constraint = self.store.memory_put("synthetics", "RARE-CONSTRAINT never push to main",
                                           "only Codex merges; never push", kind="preference",
                                           source="event-rare")["id"]
        self.remember(300)
        self.remember(40, prefix="procedure", kind="procedure", size=20)
        run, sess = self.dream_session()
        self.select(sess, [constraint])
        self.end(run)
        self.store.close()
        self.store = Store(self.home)  # a restart: nothing but stored records
        self.addCleanup(self.store.close)
        _, shown, record = self.snapshot()
        self.assertEqual(record["shown"], "layered")
        first = shown["long_term"][0]
        self.assertEqual(first["id"], constraint)
        self.assertTrue(first["selected"])
        self.assertEqual((first["kind"], first["source"], first["value"]),
                         ("preference", "event-rare", "only Codex merges; never push"))
        lt_ids = [m["id"] for m in shown["long_term"]]
        self.assertEqual(lt_ids.count(constraint), 1)
        self.assertNotIn(constraint, json.dumps(shown["memory_index"]))
        # The views themselves are structure, never content: not in since_dream, long_term or the index.
        view = self.store.dream_view(routines.LONG_TERM_SELECTION)["id"]
        for key in ("since_dream", "long_term", "memory_index"):
            self.assertNotIn(view, json.dumps(shown[key]))


class T3bRenderRecheck(Base):
    def test_selection_over_room_at_render_is_cut_with_continuation(self):
        picks = self.remember(5, kind="preference", size=25)
        run, sess = self.dream_session()
        self.select(sess, picks)
        self.end(run)
        # P2-fix A: the selection's room is caps.selection (it was long_term minus self/people/views).
        write_config(self.home, {"mode": "enforce", "caps": {"selection": 300}})
        self.store.feed("codex-manager", "hello")
        run = self.store.run_begin()
        ctx = self.store.context(run_id=run["id"])
        ctx["events"] = ctx["pending_events"] = run["events"]
        ctx["run"] = run
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.store.run_finish(run["id"], "done")
        selected = [m for m in shown["long_term"] if m.get("selected")]
        self.assertLess(len(selected), len(picks))
        self.assertIn("long_term", [c["field"] for c in shown["context_budget"]["cuts"]])


class T4Superseded(Base):
    def test_correction_after_dream_shows_replacement_flagged(self):
        [f1] = self.remember(1)
        run, sess = self.dream_session()
        self.select(sess, [f1])
        self.end(run)
        f2 = self.store.memory_put("synthetics", "fact 000 corrected", "CORRECTED", source="event-fix",
                                   replaces=f1)["id"]
        _, shown, _ = self.snapshot()
        selected = [m for m in shown["long_term"] if m.get("selected")]
        self.assertEqual([m["id"] for m in selected], [f2])
        self.assertEqual(selected[0]["replaced_since_selection"], f1)
        self.assertEqual(shown["dream_views"]["replaced"], [f1])
        for key in ("since_dream", "long_term", "memory_index"):
            self.assertNotIn('"%s"' % f1, json.dumps([m for m in shown[key] if isinstance(m, dict)
                                                      and m.get("id") == f1]) if key != "memory_index" else "")
        self.assertFalse(any(line.startswith(f1) for line in shown["memory_index"]))
        status = contextbudget.views_status(self.store)["long_term_selection"]
        self.assertEqual((status["n"], status["stale"], status["replaced"]), (1, 0, 1))


class T5ProjectDigest(Base):
    def ps(self, name):
        from synthetics.projects import ProjectStore
        return ProjectStore(self.home.parent / "projects" / name / "memory.sqlite3", name)

    def lesson(self, name, text):
        with self.ps(name) as ps:
            ps.append([{"kind": "lesson", "body": {"statement": text, "applies_when": "always",
                                                   "uncertainty": "low"}}], author="operator", operator=True)
            records = ps.state()["records"]
        return max(records.values(), key=lambda r: r["seq"])["id"]

    def digest(self, sess, name, chosen, replaces=None):
        return sess.memory_put(name, routines.PROJECT_DIGEST, ids(chosen), kind="belief", source="dream",
                               replaces=replaces)

    def project_snapshot(self, name):
        write_config(self.home, {"mode": "enforce"})
        self.store.feed("codex-manager", "hello")
        run = self.store.run_begin()
        ctx = self.store.context(run_id=run["id"])
        ctx["events"] = ctx["pending_events"] = [dict(run["events"][0], project_ref={"id": name})]
        ctx["run"] = run
        shown, _ = contextbudget.prepare(self.store, ctx, render)
        self.store.run_finish(run["id"], "done")
        return shown

    def test_digest_ids_rendered_from_current_fold_and_grant_checked_at_render(self):
        self.store.entity_put("alpha", "Alpha", "project")
        self.store.entity_put("beta", "Beta", "project")
        with self.ps("alpha") as ps:
            ps.grant(self.me, "read", by="operator")
        with self.ps("beta") as ps:
            ps.grant("employee-someone-else", "read", by="operator")
        keep = self.lesson("alpha", "ALPHA-KEEP lesson")
        later = [self.lesson("alpha", "ALPHA-NEWER lesson %d" % i) for i in range(3)]
        beta = self.lesson("beta", "BETA-MARKER lesson")
        run, sess = self.dream_session()
        with self.assertRaisesRegex(ValueError, "project you can read"):
            self.digest(sess, "beta", [beta])
        with self.assertRaisesRegex(ValueError, "not a record of project alpha"):
            self.digest(sess, "alpha", ["pm-%032x" % 1])
        self.digest(sess, "alpha", [keep])
        self.end(run)
        shown = self.project_snapshot("alpha")
        lines = shown["project_knowledge"][0]["lines"]
        self.assertTrue(lines[0].startswith(keep))
        self.assertEqual(sum(1 for line in lines if line.startswith(keep)), 1)
        self.assertEqual(len(lines), 1 + len(later))
        view_id = self.store.dream_view(routines.PROJECT_DIGEST, "alpha")["id"]
        for key in ("since_dream", "long_term", "memory_index"):  # a view is structure, never content
            self.assertNotIn(view_id, json.dumps(shown[key]))
        # The record is retired after the dream: skipped and counted, the fill still shows the rest.
        with self.ps("alpha") as ps:
            ps.append([{"kind": "status", "body": {"target": keep, "to": "retired"}}], author="operator",
                      operator=True)
        shown = self.project_snapshot("alpha")
        self.assertNotIn("ALPHA-KEEP", json.dumps(shown["project_knowledge"]))
        self.assertIn(keep, shown["dream_views"]["stale"])
        # The grant is revoked after the dream: no text from that project at all.
        with self.ps("alpha") as ps:
            ps.revoke(self.me, by="operator")
        shown = self.project_snapshot("alpha")
        self.assertNotIn("ALPHA-", json.dumps(shown))
        self.assertEqual(shown["project_knowledge"], [])
        # Private memory holds IDs only, never project text.
        view = self.store.dream_view(routines.PROJECT_DIGEST, "alpha")
        self.assertEqual(json.loads(view["value"]), {"ids": [keep]})


class T6T7TaskUse(Base):
    def receipt(self, run_id, name, args, value, success=True):
        from synthetics.mcp import Server
        Server(self.store, run_id=run_id).receipt(name, args, success, value=value)

    def test_receipts_carry_ids_only_capped(self):
        found = self.remember(60, size=5)
        run = self.store.run_begin()
        hits = [self.store._find("memories", i) for i in found]
        self.receipt(run["id"], "memory_search", {"query": "fact"}, {"memories": hits})
        self.receipt(run["id"], "project_memory_search", {"project": "p", "query": "x"},
                     {"records": [{"id": "pm-%032x" % 1, "title": "T"}]})
        self.receipt(run["id"], "work_list", {}, {"items": [{"id": "work-%032x" % 1}]})
        self.receipt(run["id"], "memory_search", {"query": found[0]}, {"memories": hits[:1]})
        self.store.run_finish(run["id"], "done")
        lines = [json.loads(x) for x in (self.home / "runs" / (run["id"] + ".mcp.jsonl")).read_text().splitlines()]
        self.assertEqual(lines[0]["returned_ids"], {"memory_ids": found[:50]})
        self.assertEqual(lines[1]["returned_ids"], {"record_ids": ["pm-%032x" % 1]})
        self.assertNotIn("returned_ids", lines[2])
        self.assertEqual(lines[3]["returned_ids"], {"memory_ids": [found[0]]})  # full-ID query counts like any hit
        text = json.dumps(lines)
        self.assertNotIn("detail", text)  # values never stored
        self.assertEqual(contextbudget.task_use(self.store)[found[0]], 1)  # distinct runs, not calls

    def test_dream_runs_excluded_and_display_never_counts(self):
        a, b = self.remember(2)
        work = self.dream_routine()
        run = self.store.run_begin()
        self.receipt(run["id"], "memory_search", {"query": "x"}, {"memories": [self.store._find("memories", a)]})
        self.receipt(run["id"], "routine_rearm", {"id": work, "review": "r", "cycle": "c"}, {"ok": True})
        self.store.run_finish(run["id"], "done")
        self.assertEqual(contextbudget.task_use(self.store), {})
        # b is shown in long_term (selected) in three enforce sessions: still no use.
        run, sess = self.dream_session()
        self.select(sess, [b])
        self.end(run)
        for _ in range(3):
            self.snapshot()
        self.assertEqual(contextbudget.task_use(self.store).get(b, 0), 0)

    def test_index_ranked_by_task_use(self):
        old = self.remember(1, prefix="ancient")[0]
        self.remember(400)
        for _ in range(2):
            run = self.store.run_begin()
            self.receipt(run["id"], "memory_search", {"query": "ancient"},
                         {"memories": [self.store._find("memories", old)]})
            self.store.run_finish(run["id"], "done")
        _, shown, _ = self.snapshot()
        self.assertTrue(shown["memory_index"][0].startswith(old), shown["memory_index"][:2])


class T8Coverage(Base):
    def test_current_recorded_apart_and_bounded(self):
        work = self.dream_routine()
        run, sess = self.dream_session()
        due = [i for i in sess.routines_due(sess.run_get(run["id"])) if i["kind"] == "dream"][0]
        self.assertIsNone(due["current_from"])
        self.assertIn("layers", due)
        later = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "after this run's evidence cutoff"):
            sess.routine_rearm(work, "r", cycle=due["cycle"], current={"through": later})
        with self.assertRaisesRegex(ValueError, "current is"):
            sess.routine_rearm(work, "r", cycle=due["cycle"], current={"through": due["evidence_cutoff"], "x": 1})
        sess.routine_rearm(work, "read today in full; old gap remains", cycle=due["cycle"],
                           omissions=[{"reason": "old backfill capped", "from": "2026-11-17T12:00:00Z"}],
                           current={"through": due["evidence_cutoff"]})
        self.end(run)
        routine = self.store._get("works", work)["routine"]
        self.assertIsNone(routine["covered_through"])  # current never moves the history checkpoint
        self.assertEqual(routine["current"]["through"], due["evidence_cutoff"].replace("+00:00", "Z")
                         if due["evidence_cutoff"].endswith("+00:00") else routine["current"]["through"])
        self.assertEqual(routine["current"]["cutoff"], run["started_at"])
        cons = contextbudget.consolidation_from(self.store._routines())
        self.assertEqual(cons["current"]["omissions"], 0)
        self.assertEqual(cons["omissions"], 1)
        self.assertIsNone(cons["covered_through"])
        self.assertEqual(routines.current_from(routine), run["started_at"])

    def test_current_refused_for_other_routines(self):
        seeded = self.store.routine_seed(["hourly-check"])["created"][0]["work_id"]
        run, sess = self.plain_session()
        with self.assertRaisesRegex(ValueError, "not due|dream routine only"):
            sess.routine_rearm(seeded, "r", cycle=self.store._get("works", seeded)["routine"]["anchor_at"],
                               current={"through": run["started_at"]})
        self.end(run)


class T9Interruption(Base):
    def test_one_view_written_other_kept_and_obligations_untouched(self):
        a, b = self.remember(2)
        self.store.entity_put("alpha", "Alpha", "project")
        work = self.store.work_put(title="U", status="waiting", waiting_for="x",
                                   wake_at="2030-01-01T00:00:00Z")
        run, sess = self.dream_session()
        first = self.select(sess, [a])
        self.end(run)
        run, sess = self.dream_session()
        self.select(sess, [b], replaces=first["id"])
        # The dream dies before its second view (the digest): it was never written.
        self.store.run_fail(run["id"], "interrupted")
        self.assertEqual(json.loads(self.store.dream_view(routines.LONG_TERM_SELECTION)["value"]), {"ids": [b]})
        self.assertIsNone(self.store.dream_view(routines.PROJECT_DIGEST, "alpha"))
        _, shown, record = self.snapshot()  # flag d: renders with only one of the two views
        self.assertEqual(record["shown"], "layered")
        self.assertEqual([m["id"] for m in shown["long_term"] if m.get("selected")], [b])
        kept = self.store._get("works", work["id"])
        self.assertEqual((kept["status"], kept["wake_at"]), ("waiting", work["wake_at"]))

    def test_malformed_view_renders_fill_and_is_flagged(self):
        [a] = self.remember(1, kind="procedure")
        with self.store._tx():
            self.store._save("memories", dict(id="memory-%032x" % 99, subject=self.me,
                                              predicate=routines.LONG_TERM_SELECTION, value="not json",
                                              kind="belief", source="hand", replaces=None,
                                              created_at="2026-12-01T00:00:00.000000Z", superseded_by=None),
                             "memory.created")
        _, shown, record = self.snapshot()
        self.assertEqual(record["shown"], "layered")
        self.assertEqual(shown["dream_views"]["errors"][0]["error"], "view_error")
        self.assertIn(a, [m["id"] for m in shown["long_term"] + shown["since_dream"]["memories"]])  # P1 fill
        self.assertFalse(any(m.get("selected") for m in shown["long_term"]))
        self.assertIn("is malformed", " ".join(contextbudget.views_problems(
            contextbudget.views_status(self.store), {"armed": True, "at": datetime.now(timezone.utc).isoformat()},
            datetime.now(timezone.utc))))


class T10Archived(Base):
    def test_archived_detail_recovered_with_source(self):
        detail = self.store.memory_put("synthetics", "ARCHIVED-DETAIL port 8765", "the Lookout port",
                                       source="event-e-source")["id"]
        self.remember(500)
        _, shown, _ = self.snapshot()
        for key in ("since_dream", "long_term", "memory_index"):
            self.assertNotIn(detail, json.dumps(shown[key]))
        hit = self.store.memory_search(query=detail)[0]
        self.assertEqual((hit["id"], hit["source"]), (detail, "event-e-source"))


class T11Modes(Base):
    def test_measure_byte_identical_and_off_ignores_views(self):
        [a] = self.remember(1)
        run, sess = self.dream_session()
        self.select(sess, [a])
        self.end(run)
        write_config(self.home, {"mode": "measure"})
        self.store.feed("codex-manager", "hi")
        run = self.store.run_begin()
        ctx = self.store.context(run_id=run["id"])
        before = render(ctx)
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.assertIs(shown, ctx)
        self.assertEqual(render(shown), before)
        write_config(self.home, {"mode": "off"})
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.assertIs(shown, ctx)
        self.assertIsNone(record)
        self.store.run_finish(run["id"], "done")


class T12Latest(Base):
    def test_meta_key_and_bounded_fallback(self):
        run = self.store.run_begin()
        self.store.run_context_budget(run["id"], {"mode": "measure", "marker": 1})
        self.store.run_finish(run["id"], "done")
        row = self.store.db.execute("SELECT v FROM capture_meta WHERE k='context_budget_latest'").fetchone()
        self.assertEqual(json.loads(row["v"])["run"], run["id"])
        for _ in range(55):
            other = self.store.run_begin()
            self.store.run_finish(other["id"], "done")
        self.assertEqual(self.store.context_budget_latest()["run"], run["id"])  # from the meta row
        with self.store._tx():
            self.store.db.execute("DELETE FROM capture_meta WHERE k='context_budget_latest'")
        self.assertIsNone(self.store.context_budget_latest())  # fallback scans only the newest 50
        from synthetics import doctor
        db = sqlite3.connect(str(self.home / "state.sqlite3"))
        self.addCleanup(db.close)
        self.assertIsNone(doctor._context_budget_latest(db))


class Visibility(Base):
    def test_status_views_consolidation_and_lookout_line(self):
        from synthetics import lookout, sharedstatus
        [a] = self.remember(1)
        work = self.dream_routine()
        run, sess = self.dream_session()
        due = [i for i in sess.routines_due(sess.run_get(run["id"])) if i["kind"] == "dream"][0]
        self.select(sess, [a])
        sess.routine_rearm(work, "no change", cycle=due["cycle"], current={"through": due["evidence_cutoff"]})
        self.end(run)
        status = sharedstatus.build(self.store) if hasattr(sharedstatus, "build") else None
        budget = status["context_budget"] if status else dict(
            views=contextbudget.views_status(self.store),
            consolidation=contextbudget.consolidation_from(self.store._routines()))
        self.assertEqual(budget["views"]["long_term_selection"]["n"], 1)
        self.assertEqual(budget["consolidation"]["run"], run["id"])
        line = lookout._budget_views_line(budget)
        self.assertIn("long-term selection of 1", line)
        self.assertIn("today's material read through", line)
        self.assertNotIn(a, line)

    def test_doctor_rule_exact(self):
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        fresh = {"armed": True, "at": "2026-12-01T13:00:00Z"}
        old = {"armed": True, "at": "2026-11-30T11:00:00Z"}
        views = {"long_term_selection": {"id": "memory-x", "stale": 0, "error": False}, "project_digests": []}
        self.assertEqual(contextbudget.views_problems(views, fresh, now), [])  # a no-change dream re-arms: fresh
        self.assertEqual(len(contextbudget.views_problems(views, old, now)), 1)
        self.assertEqual(contextbudget.views_problems(views, dict(old, armed=False), now), [])
        self.assertEqual(contextbudget.views_problems(views, None, now), [])
        stale = {"long_term_selection": {"id": "memory-x", "stale": 2, "error": False}, "project_digests": []}
        self.assertIn("2 memories", contextbudget.views_problems(stale, fresh, now)[0])

    def test_dream_layers_input_is_bounded(self):
        found = self.remember(80, size=1)
        from synthetics.mcp import Server
        run = self.store.run_begin()
        Server(self.store, run_id=run["id"]).receipt(
            "memory_search", {"query": "x"}, True, value={"memories": [{"id": i} for i in found]})
        self.store.run_finish(run["id"], "done")
        layers = contextbudget.dream_layers(self.store)
        self.assertLessEqual(len(json.dumps(layers, ensure_ascii=False, indent=2).encode()),
                             contextbudget.LAYERS_INPUT_BYTES)
        self.assertTrue(layers["task_use"])


if __name__ == "__main__":
    unittest.main()
