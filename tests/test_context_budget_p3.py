"""#164 P3: overflow compaction of the working layer with hysteresis, the views_status bound and the compaction
fields P4 counts (P3-P0 r0, Codex GO event-c40a28fa: Q1-Q7 + A1-A4; build after his r3 ruling event-7e1d150d)."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from synthetics import compaction, contextbudget, routines, sharedstatus
from synthetics.promptcontext import render_context
from synthetics.store import Store, timestamp

UTC = timezone.utc


def render(ctx):
    return render_context(ctx, preamble="")


def at(text):
    return routines.parse(text)


SETTINGS = dict(compaction.DEFAULTS)


def decide(state, now, demand, cap=1000, enforce=True, ready=False, open_=True, dream_rearmed=None, dream_wake=None,
           settings=None):
    return compaction.decide(state, now=now, demand=demand, cap=cap, settings=settings or SETTINGS, enforce=enforce,
                             routine_ready=ready, routine_open=open_, dream_rearmed_at=dream_rearmed,
                             dream_wake_at=dream_wake, parse_time=routines.parse)


class Base(unittest.TestCase):
    CAP = 300

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "employee"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.me = self.store.initialize("Vesper", "Maintainer")["id"]
        self.store.entity_put("synthetics", "Synthetics", "project")
        self.config("enforce")
        self.n = 0

    def config(self, mode, **extra):
        budget = {"mode": mode, "caps": {"working": self.CAP}}
        budget.update(extra)
        (Path(self.home) / "runtime.json").write_text(json.dumps({"context_budget": budget}))

    def note(self, k=1, size=30):
        made = []
        for _ in range(k):
            self.n += 1
            made.append(self.store.memory_put("synthetics", "finding %03d about the build" % self.n,
                                              "detail %03d " % self.n + "word " * size,
                                              source="event-%032x" % self.n)["id"])
        return made

    def session(self):
        run = self.store.run_begin()
        sess = Store(self.home, run_id=run["id"])
        self.addCleanup(sess.close)
        return run, sess

    def quiet_session(self):
        run, _ = self.session()
        self.store.run_finish(run["id"], "done")
        return self.store.run_get(run["id"])

    def seed(self, *kinds):
        out = {}
        if "dream" in kinds:
            later = (datetime.now(UTC) + timedelta(hours=12)).strftime("%H:%M")
            out["dream"] = self.store.routine_seed(["dream"], dream_at=later)["created"][0]["work_id"]
        if "compact" in kinds:
            out["compact"] = self.store.routine_seed(["compact"])["created"][0]["work_id"]
        return out

    def compact_work(self):
        return self.store._routines("compact")[-1]

    def state(self):
        return self.store.compaction_state()

    def edit_state(self, **fields):
        with self.store._tx():
            state = self.store.compaction_state()
            state.update(fields)
            self.store._compaction_save(state)

    def backdate_routine(self, kind, hours, field="last_rearmed_at"):
        with self.store._tx():
            work = self.store._routines(kind)[-1]
            routine = dict(work["routine"])
            routine[field] = timestamp(datetime.now(UTC) - timedelta(hours=hours))
            self.store._save("works", dict(work, routine=routine), "test.backdate")

    def dream(self, wc_text="goals: ship P3", backdate=6):
        """One dream session that writes the working context and re-arms (backdated so no cooldown applies)."""
        work = self.store._routines("dream")[-1]
        with self.store._tx():  # fire it now
            w = self.store._get("works", work["id"])
            w.update(status="ready", wake_at=None)
            self.store._save("works", w, "test.fire")
        run, sess = self.session()
        item = [i for i in sess.routines_due(sess.run_get(run["id"])) if i["kind"] == "dream"][0]
        current = self.store._working_context()
        wc = sess.memory_put(self.me, routines.WORKING_CONTEXT, wc_text, kind="belief", source="dream review",
                             replaces=current["id"] if current else None)
        sess.routine_rearm(work["id"], "dream review", cycle=item["cycle"])
        self.store.run_finish(run["id"], "dream done")
        if backdate:
            self.backdate_routine("dream", backdate)
        return wc, item

    def compact_session(self, write=True, fail=False, text=None):
        run, sess = self.session()
        item = [i for i in sess.routines_due(sess.run_get(run["id"])) if i["kind"] == "compact"][0]
        wc = None
        if fail:
            self.store.run_fail(run["id"], "interrupted")
            return item, None, self.store.run_get(run["id"])
        if write:
            current = self.store._working_context()
            cited = " ".join(line[0] for line in item["input"]["ids"][:2])
            wc = sess.memory_put(self.me, routines.WORKING_CONTEXT, text or "rewritten goals", kind="belief",
                                 source="compaction absorbed " + cited,
                                 replaces=current["id"] if current else None)
        sess.routine_rearm(item["work_id"], "compaction review", cycle=item["cycle"])
        self.store.run_finish(run["id"], "compacted")
        return item, wc, self.store.run_get(run["id"])


# ---------------------------------------------------------------------------------------------------------------

class T1Demand(Base):
    def test_demand_numbers_only_and_measure_unchanged(self):
        self.config("measure")
        self.note(5)
        run, _ = self.session()
        ctx = self.store.context(run_id=run["id"])
        before = render(ctx)
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.assertIs(shown, ctx)
        self.assertEqual(render(shown), before)
        demand = record["demand"]
        self.assertEqual(set(demand), {"working", "long_term", "project"})
        for value in demand.values():
            self.assertEqual(len(value), 2)
            self.assertTrue(all(isinstance(v, int) for v in value))
        self.assertEqual(demand["working"][1], self.CAP)
        self.assertGreater(demand["working"][0], self.CAP)
        self.store.run_finish(run["id"], "done")

    def test_off_records_nothing(self):
        self.config("off")
        run, _ = self.session()
        ctx = self.store.context(run_id=run["id"])
        self.assertIsNone(contextbudget.prepare(self.store, ctx, render)[1])
        self.store.run_finish(run["id"], "done")
        self.assertNotIn("compaction_check", self.store.run_get(run["id"]))

    def test_status_ratio_and_record_only_keys(self):
        self.note(5)
        run = self.quiet_session()
        self.assertIn("compaction_check", run)
        later, _ = self.session()
        ctx = self.store.context(run_id=later["id"])
        for row in ctx["recent_runs"]:
            self.assertNotIn("compaction_check", row)
            self.assertNotIn("compaction", row)
        _, record = contextbudget.prepare(self.store, ctx, render)
        self.store.run_context_budget(later["id"], record)
        summary = contextbudget.status_summary(self.store.context_budget_latest())
        self.assertAlmostEqual(summary["working_demand_ratio"], record["demand"]["working"][0] / float(self.CAP), 2)
        self.store.run_finish(later["id"], "done")


class T2Measure(Base):
    def test_would_fire_recorded_no_routine_change(self):
        self.config("measure")
        work = self.seed("compact")["compact"]
        self.note(6)
        before = self.store._get("works", work)
        run = self.quiet_session()
        state = self.state()
        self.assertEqual(state["would_fire_today"], 1)
        self.assertEqual(run["compaction_check"]["action"], "would_fire")
        self.assertEqual(self.store._get("works", work), before)
        self.assertEqual(self.store.routines_due(), [])
        hour = datetime.now(UTC).strftime("%H")  # A4: the UTC hour
        self.assertEqual(state["would_fire_hours"], {hour: 1})
        # the cooldown spaces records on a measure home (no disarm: demand never drops there)
        self.quiet_session()
        self.assertEqual(self.state()["would_fire_today"], 1)
        self.edit_state(would_last_at=timestamp(datetime.now(UTC) - timedelta(hours=5)))
        self.quiet_session()
        self.assertEqual(self.state()["would_fire_today"], 2)


class T3EnforceFire(Base):
    def test_fires_once_then_compacts(self):
        work = self.seed("compact")["compact"]
        self.assertEqual(self.store._get("works", work)["wake_at"], None)
        self.note(6)
        run = self.quiet_session()
        self.assertEqual(run["compaction_check"]["action"], "fire")
        self.assertEqual(self.compact_work()["status"], "ready")
        due = [i for i in self.store.routines_due() if i["kind"] == "compact"]
        self.assertEqual(len(due), 1)
        self.assertGreater(due[0]["input"]["since_count"], 0)
        self.assertTrue(due[0]["guidance"].startswith("A short mid-day rewrite"))
        self.assertIsNone(due[0]["rearm_wake_at"])
        self.note(1)
        item, wc, crun = self.compact_session()
        self.assertEqual(self.compact_work()["status"], "waiting")
        self.assertIsNone(self.compact_work()["wake_at"])
        self.assertEqual(crun["compaction"]["written"], True)
        self.assertLess(crun["compaction"]["demand_after"], crun["compaction"]["demand_before"])
        self.assertEqual(self.state()["count_today"], 1)

    def test_hysteresis(self):
        now = at("2026-12-02T10:00:00Z")
        state = compaction.fresh_state()
        state, action = decide(state, now, 950)
        self.assertEqual(action, "fire")
        state, action = decide(state, now + timedelta(hours=5), 920)
        self.assertIsNone(action)  # still disarmed at 0.92
        state, action = decide(state, now + timedelta(hours=5, minutes=5), 640)
        self.assertTrue(state["armed"])
        state, action = decide(state, now + timedelta(hours=5, minutes=10), 950)
        self.assertEqual(action, "fire")


class T4Bounds(Base):
    def test_cooldown_max_per_day_dream_guard_and_rearm(self):
        now = at("2026-12-02T06:00:00Z")
        state = compaction.fresh_state()
        state, action = decide(state, now, 950)
        self.assertEqual(action, "fire")
        state["armed"] = True
        state, action = decide(state, now + timedelta(hours=3, minutes=59), 950)
        self.assertIsNone(action)  # cooldown
        state, action = decide(state, now + timedelta(hours=4), 950)
        self.assertEqual(action, "fire")
        state["armed"] = True
        state, action = decide(state, now + timedelta(hours=8), 950)
        self.assertEqual(action, "would_fire")  # third crossing of the day: recorded only
        self.assertEqual(state["count_today"], 2)
        fresh, action = decide(compaction.fresh_state(), now, 950, dream_wake="2026-12-02T07:30:00Z")
        self.assertIsNone(action)  # the dream is due within 2 h
        fresh, action = decide(compaction.fresh_state(), now, 950, dream_rearmed="2026-12-02T03:00:00Z")
        self.assertIsNone(action)  # 4 h since the dream's re-arm
        # never stacked: a fired or quarantined compact routine blocks another fire
        fresh, action = decide(compaction.fresh_state(), now, 950, ready=True)
        self.assertIsNone(action)
        self.assertTrue(fresh["armed"])
        # a new UTC day resets the day's count
        state["armed"] = True
        state, action = decide(state, now + timedelta(days=1), 950)
        self.assertEqual(action, "fire")

    def test_dream_run_rearms_and_is_not_counted(self):
        self.seed("dream", "compact")
        self.dream()
        self.note(6)
        self.quiet_session()
        self.assertFalse(self.state()["armed"])
        self.compact_session(write=False)  # ineffective, disarmed
        self.assertFalse(self.state()["armed"])
        self.dream()
        state = self.state()
        self.assertTrue(state["armed"])
        self.assertIsNone(state["ineffective"])
        self.assertEqual(state["count_today"], 1)


class T5Quiet(Base):
    def test_below_high_never_fires(self):
        self.seed("compact")
        self.note(1, size=5)
        for _ in range(3):
            run = self.quiet_session()
            self.assertIsNone(run["compaction_check"]["action"])
        self.assertEqual(self.compact_work()["status"], "waiting")

    def test_long_term_overflow_never_triggers(self):
        """Q1: only the working layer triggers; long_term is over by design (old procedures, curated by the dream)."""
        self.config("enforce", caps={"working": self.CAP, "long_term": 100})
        self.seed("dream", "compact")
        for i in range(30):
            self.store.memory_put(self.me, "procedure %02d" % i, "always do step %02d " % i + "carefully " * 20,
                                  kind="procedure", source="event-%032x" % (500 + i))
        self.dream()
        self.note(1, size=5)
        run, _ = self.session()
        _, record = contextbudget.prepare(self.store, self.store.context(run_id=run["id"]), render)
        self.store.run_finish(run["id"], "done")
        lt, working = record["demand"]["long_term"], record["demand"]["working"]
        self.assertGreater(lt[0], lt[1])
        self.assertLess(working[0], 0.9 * working[1])
        self.assertIsNone(self.store.run_get(run["id"])["compaction_check"]["action"])
        self.assertEqual(self.compact_work()["status"], "waiting")

    def test_no_compact_routine_never_fires(self):
        self.note(6)
        run = self.quiet_session()
        self.assertEqual(run["compaction_check"]["action"], "would_fire")
        self.assertEqual(self.store._routines("compact"), [])
        self.assertEqual(self.store.routines_due(), [])


class T6Window(Base):
    def test_working_context_only_then_closed(self):
        self.seed("compact")
        self.note(6)
        self.quiet_session()
        run, sess = self.session()
        item = [i for i in sess.routines_due(sess.run_get(run["id"])) if i["kind"] == "compact"][0]
        chosen = self.note(1)
        with self.assertRaisesRegex(ValueError, "no dream routine in routines_due"):
            sess.memory_put(self.me, routines.LONG_TERM_SELECTION, json.dumps({"ids": chosen}), kind="belief",
                            source="x")
        wc = sess.memory_put(self.me, routines.WORKING_CONTEXT, "goals", kind="belief", source="compaction")
        sess.routine_rearm(item["work_id"], "compaction review", cycle=item["cycle"])
        with self.assertRaisesRegex(ValueError, "closed at routine_rearm in this session"):
            sess.memory_put(self.me, routines.WORKING_CONTEXT, "again", kind="belief", source="x", replaces=wc["id"])
        self.store.run_finish(run["id"], "done")
        review = self.compact_work()["routine"]["last_review"]
        self.assertEqual(review["views"], {routines.WORKING_CONTEXT: wc["id"]})

    def test_closed_without_due_routine(self):
        self.seed("compact")
        run, sess = self.session()
        with self.assertRaisesRegex(ValueError, "no dream routine in routines_due"):
            sess.memory_put(self.me, routines.WORKING_CONTEXT, "goals", kind="belief", source="x")
        self.store.run_finish(run["id"], "done")


class T7Interrupted(Base):
    def test_failed_compaction_keeps_old_view_and_records(self):
        self.seed("dream", "compact")
        wc, _ = self.dream()
        self.store.work_put(title="ship P3", status="ready")
        self.note(6)
        self.quiet_session()
        works = [w for w in self.store._all("works") if not w.get("routine")]
        questions, messages = self.store._all("questions"), self.store._all("messages")
        self.compact_session(fail=True)
        self.assertEqual(self.store._working_context()["id"], wc["id"])
        work = self.compact_work()
        self.assertTrue(work["routine"]["quarantine"])
        self.assertEqual([w for w in self.store._all("works") if not w.get("routine")], works)
        self.assertEqual(self.store._all("questions"), questions)
        notices = [m for m in self.store._all("messages") if m not in messages]
        self.assertLessEqual(len(notices), 1)  # one notice when a manager route exists, none otherwise
        # no second fire while quarantined
        self.note(3)
        run = self.quiet_session()
        self.assertIsNone(run["compaction_check"]["action"])
        # a restart keeps the state
        self.store.close()
        again = Store(self.home)
        self.addCleanup(again.close)
        self.assertTrue(again._routines("compact")[-1]["routine"]["quarantine"])
        self.assertEqual(again.compaction_state()["count_today"], 1)


class T8Ineffective(Base):
    def test_ineffective_disarms_until_dream_with_one_line(self):
        self.seed("dream", "compact")
        self.dream()
        self.note(6)
        self.quiet_session()
        _, _, crun = self.compact_session(write=False)
        self.assertTrue(crun["compaction"]["ineffective"])
        state = self.state()
        line = compaction.ineffective_line(state)
        self.assertRegex(line, r"^compaction left working at \d\.\d\d of cap \(was \d\.\d\d\); off until "
                                r"tonight's dream$")
        self.assertNotIn("memory-", line)
        self.edit_state(last_at=timestamp(datetime.now(UTC) - timedelta(hours=5)))
        run = self.quiet_session()
        self.assertIsNone(run["compaction_check"]["action"])
        self.assertEqual(self.compact_work()["status"], "waiting")
        status = compaction.status(self.state())
        self.assertTrue(status["ineffective"])
        self.assertEqual(status["ineffective_line"], line)
        self.dream()
        self.assertFalse(compaction.status(self.state())["ineffective"])

    def test_line_without_before(self):
        self.assertEqual(compaction.ineffective_line({"ineffective": {"after": 0.81}}),
                         "compaction left working at 0.81 of cap; off until tonight's dream")


class T9Paused(Base):
    def test_provider_refusal_checks_nothing_and_never_stacks(self):
        self.seed("compact")
        self.note(6)
        run, _ = self.session()
        self.store.run_fail(run["id"], "quota", provider={"kind": "quota", "status": 429})
        self.assertNotIn("compaction_check", self.store.run_get(run["id"]))
        self.assertEqual(self.compact_work()["status"], "waiting")
        self.quiet_session()
        self.assertEqual(self.compact_work()["status"], "ready")
        dues = [e for e in self.store._all("events") if e.get("kind") == "work_due"]
        self.assertEqual(len(dues), 1)


class T10Views(Base):
    def test_sql_filter_matches_scan_with_stale_replaced_and_digests(self):
        self.seed("dream")
        work = self.store._routines("dream")[-1]
        with self.store._tx():
            w = self.store._get("works", work["id"])
            w.update(status="ready", wake_at=None)
            self.store._save("works", w, "test.fire")
        keep = self.note(3)
        run, sess = self.session()
        sess.memory_put(self.me, routines.LONG_TERM_SELECTION, json.dumps({"ids": keep}), kind="belief",
                        source="dream review")
        projects = []
        for i in range(7):
            name = "proj%d" % i
            self.store.entity_put(name, name, "project")
            from synthetics.projects import ProjectStore
            with ProjectStore(self.home.parent / "projects" / name / "memory.sqlite3", name) as ps:
                ps.grant(self.me, "read", by="operator")
            projects.append(name)
            sess.memory_put(name, routines.PROJECT_DIGEST, json.dumps({"ids": []}), kind="belief", source="dream")
        self.store.run_finish(run["id"], "done")
        # replaced: the first pick is corrected; stale: a pick removed from the table
        self.store.memory_put("synthetics", "finding 001 corrected", "fixed", source="event-x", replaces=keep[0])
        with self.store._tx():
            self.store.db.execute("DELETE FROM memories WHERE id=?", (keep[1],))
        original, tables = self.store._all, []
        self.store._all = lambda table, *a, **k: (tables.append(table), original(table, *a, **k))[1]
        try:
            bounded = contextbudget.views_status(self.store)
        finally:
            self.store._all = original
        self.assertNotIn("memories", tables)  # D5: view rows by SQL filter, no full memory scan
        scanned = contextbudget.views_from(self.store._all("memories"))
        self.assertEqual(bounded, scanned)
        sel = bounded["long_term_selection"]
        self.assertEqual((sel["n"], sel["stale"], sel["replaced"]), (3, 1, 1))
        self.assertEqual(bounded["project_digests_total"], 7)
        self.assertEqual(len(bounded["project_digests"]), 5)
        self.assertEqual([row["project"] for row in bounded["project_digests"]], projects[::-1][:5])
        from synthetics import doctor
        report = doctor.diagnose(self.home)
        self.assertEqual(report["context_budget"]["views"], bounded)


class T11Fields(Base):
    def test_compaction_record_and_status(self):
        self.seed("dream", "compact")
        self.dream()
        self.note(6)
        trigger = self.quiet_session()
        item, wc, crun = self.compact_session()
        fields = crun["compaction"]
        self.assertEqual(fields["routine"], item["work_id"])
        self.assertEqual(fields["trigger_run"], trigger["id"])
        self.assertEqual(fields["cap"], self.CAP)
        for key in ("demand_before", "demand_after", "listed", "cited"):
            self.assertIsInstance(fields[key], int)
        self.assertEqual(fields["cited"], 2)
        self.assertEqual(crun["compaction_check"]["action"], "compacted")
        built = sharedstatus.build(self.store)
        counters = built["context_budget"]["compaction"]
        self.assertEqual(counters["count_today"], 1)
        self.assertIn("would_fire_hours", counters)
        self.assertFalse(counters["ineffective"])


class T12Settings(Base):
    def test_bad_settings_fall_back(self):
        self.config("enforce", compaction={"high": 2, "low": "x", "cooldown_hours": 0, "max_per_day": True,
                                           "extra": 1})
        config = contextbudget.load(self.home)
        self.assertEqual(config["compaction"], compaction.DEFAULTS)
        text = " ".join(config["problems"])
        for name in ("high", "low", "cooldown_hours", "max_per_day", "extra"):
            self.assertIn("compaction.%s" % name, text)
        self.seed("compact")
        self.note(6)
        run = self.quiet_session()
        self.assertEqual(run["status"], "finished")
        self.assertEqual(run["compaction_check"]["action"], "fire")

    def test_good_settings_and_zero_per_day(self):
        self.config("enforce", compaction={"high": 0.8, "low": 0.5, "cooldown_hours": 1, "max_per_day": 0})
        config = contextbudget.load(self.home)
        self.assertEqual(config["compaction"], {"high": 0.8, "low": 0.5, "cooldown_hours": 1, "max_per_day": 0})
        self.assertEqual(config["problems"], [])
        self.seed("compact")
        self.note(6)
        self.assertEqual(self.quiet_session()["compaction_check"]["action"], "would_fire")

    def test_broken_check_never_fails_the_run(self):
        self.seed("compact")
        orig = contextbudget.working_demand
        contextbudget.working_demand = lambda *a, **k: 1 / 0
        try:
            run = self.quiet_session()
        finally:
            contextbudget.working_demand = orig
        self.assertEqual(run["status"], "finished")
        self.assertEqual(run["compaction_check"], {"error": "ZeroDivisionError"})


class A1DreamInput(Base):
    def test_dream_sees_every_memory_since_previous_dream(self):
        self.seed("dream", "compact")
        self.dream()
        early = self.note(6)
        self.quiet_session()
        self.compact_session()
        late = self.note(1)
        # a normal session: since_dream starts at the compaction's working context (Codex Q5)
        run, _ = self.session()
        ctx = self.store.context(run_id=run["id"])
        view, _ = contextbudget.layered(self.store, ctx, contextbudget.parse({"caps": {"working": 50000}}))
        shown = {m["id"] for m in view["since_dream"]["memories"]}
        self.assertTrue(set(late) <= shown)
        self.assertFalse(set(early) & shown)
        self.store.run_finish(run["id"], "done")
        # the next dream: since_dream starts at the previous dream's re-arm
        work = self.store._routines("dream")[-1]
        with self.store._tx():
            w = self.store._get("works", work["id"])
            w.update(status="ready", wake_at=None)
            self.store._save("works", w, "test.fire")
        run, sess = self.session()
        ctx = self.store.context(run_id=run["id"])
        item = [i for i in ctx["routines_due"] if i["kind"] == "dream"][0]
        self.assertEqual(item["since_dream_from"], work["routine"]["last_rearmed_at"])
        view, _ = contextbudget.layered(self.store, ctx, contextbudget.parse({"caps": {"working": 50000}}))
        shown = {m["id"] for m in view["since_dream"]["memories"]}
        self.assertTrue(set(early + late) <= shown)
        self.assertGreaterEqual(item["layers"]["since_dream"], len(early) + len(late))
        self.store.run_finish(run["id"], "done")


class A2Carried(Base):
    def test_input_bounded_and_uncited_memory_stays(self):
        self.seed("dream", "compact")
        self.dream()
        made = self.note(40, size=10)
        self.quiet_session()
        item = [i for i in self.store.routines_due() if i["kind"] == "compact"][0]
        given = item["input"]
        self.assertLessEqual(len(json.dumps(given, ensure_ascii=False, indent=2).encode()), compaction.INPUT_BYTES)
        self.assertEqual(len(given["ids"]) + given["more"], given["since_count"])
        self.assertGreater(given["more"], 0)
        self.assertEqual(given["ids"][0][0], made[-1])  # newest first
        _, wc, crun = self.compact_session()
        self.assertEqual(crun["compaction"]["cited"], 2)
        self.assertEqual(crun["compaction"]["listed"], len(given["ids"]))
        uncited = made[0]
        memory = self.store._find("memories", uncited)
        self.assertIsNone(memory["superseded_by"])
        hits = self.store.memory_search(uncited)
        found = hits["memories"] if isinstance(hits, dict) else hits
        self.assertEqual(found[0]["id"], uncited)
        run, _ = self.session()
        ctx = self.store.context(run_id=run["id"])
        view, _ = contextbudget.layered(self.store, ctx, contextbudget.parse({"caps": {"index": 50000}}))
        self.assertTrue(any(line.startswith(uncited) for line in view["memory_index"]))
        self.store.run_finish(run["id"], "done")


class LookoutLines(unittest.TestCase):
    def test_counters_and_ineffective_problem(self):
        from synthetics import lookout
        quiet = {"compaction": {"armed": True, "count_today": 1, "would_fire_today": 2, "day": "2026-12-02",
                                "would_fire_hours": {"09": 1, "13": 1}, "last_ratio": 0.41, "ineffective": False,
                                "ineffective_line": None}}
        line = lookout._budget_compaction_line(quiet)
        self.assertIn("id='context-compaction' class='muted'", line)
        self.assertIn("1 compaction, would have fired 2 times (hours 09:00 x1, 13:00 x1)", line)
        bad = {"compaction": dict(quiet["compaction"], ineffective=True, armed=False,
                                  ineffective_line="compaction left working at 0.81 of cap; off until tonight's dream")}
        line = lookout._budget_compaction_line(bad)
        self.assertIn("class='bad'", line)
        self.assertIn("compaction left working at 0.81 of cap; off until tonight", line)
        self.assertEqual(lookout._budget_compaction_line({}), "")

    def test_problems_line_only_when_ineffective(self):
        from synthetics import lookout

        def member(compaction_status):
            return {"name": "Vesper", "slug": "vesper",
                    "live": {"service": {"loaded": True, "worker_alive": True, "mismatch": None},
                             "session": {"state": "idle"}},
                    "status": {"context_budget": {"mode": "enforce", "compaction": compaction_status}}}
        bad = {"ineffective": True, "armed": False,
               "ineffective_line": "compaction left working at 0.81 of cap; off until tonight's dream"}
        lines = lookout.problems([member(bad)], [])
        hits = [line for line in lines if "#context-compaction" in line[1]]
        self.assertEqual(hits, [("Vesper: compaction left working at 0.81 of cap; off until tonight's dream.",
                                 "/e/vesper#context-compaction")])
        quiet = lookout.problems([member({"ineffective": False, "armed": True})], [])
        self.assertFalse([line for line in quiet if "#context-compaction" in line[1]])


if __name__ == "__main__":
    unittest.main()
