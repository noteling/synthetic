"""Cost visibility V1 + S2 (plan r0, Codex GO 12-12): `usage` says why a home's cost grew and what to change."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import capture, costwhy
from synthetics.cli import main
from synthetics.store import Store
from tests.humans_fixture import HOST_HUMANS, write_host_humans

TODAY = "2026-12-12"
CFG = capture.parse_humans(HOST_HUMANS)
COLLEAGUE = "employee-" + "c" * 32
ROUTINE = "work-" + "1" * 32
COMPACT = "work-" + "2" * 32
TASK = "work-" + "3" * 32
TASK2 = "work-" + "4" * 32
TASK3 = "work-" + "5" * 32
TASK4 = "work-" + "6" * 32
HOME = "/h"


def msg(sender, **extra):
    return dict({"kind": "message", "source": "fieldpost", "sender": sender}, **extra)


def due(work_id):
    return {"kind": "work_due", "source": "clock", "sender": "clock", "work_id": work_id}


def job(work_id):
    return {"kind": "job_exit", "source": "runtime", "sender": "runtime", "work_id": work_id}


def run(day, cost, events=(), **extra):
    record = {"started_at": "%sT10:00:00Z" % day, "status": "finished", "cost": cost, "events": list(events)}
    record.update(extra)
    return record


def routine_work(work_id, kind, idle_skip=None, status="waiting"):
    routine = {"kind": kind}
    if idle_skip is not None:
        routine["idle_skip"] = idle_skip
    return {"id": work_id, "title": "Routine: %s" % kind, "status": status, "routine": routine}


WORKS = {ROUTINE: routine_work(ROUTINE, "hourly-check"), COMPACT: routine_work(COMPACT, "compact"),
         TASK: {"id": TASK, "title": "Ship the thing", "status": "ready"},
         TASK2: {"id": TASK2, "title": "Second", "status": "ready"},
         TASK3: {"id": TASK3, "title": "Third", "status": "ready"},
         TASK4: {"id": TASK4, "title": "Fourth", "status": "ready"}}
ENFORCE = {"context_budget": {"mode": "enforce"}}


def why(runs, works=None):
    return costwhy.why(runs, WORKS if works is None else works, CFG, home=HOME, today=TODAY)


def ids(view):
    return [s["id"] for s in view["suggestions"]]


class Week(unittest.TestCase):
    def test_this_week_against_last_week(self):
        view = why([run("2026-11-28", 1.0), run("2026-12-05", 4.0), run("2026-12-06", 3.0), run(TODAY, 2.0)])
        week = view["week"]
        self.assertEqual((week["from"], week["to"]), ("2026-12-06", TODAY))
        self.assertEqual((week["runs"], week["cost_usd"]), (2, 5.0))
        self.assertEqual((week["last_week"]["runs"], week["last_week"]["cost_usd"], week["last_week"]["from"]),
                         (1, 4.0, "2026-11-29"))
        self.assertFalse(week["partial_week"])
        self.assertEqual(week["change_pct"], 25.0)

    def test_under_14_days_is_a_partial_week_with_no_change(self):
        week = why([run("2026-11-30", 4.0), run(TODAY, 2.0)])["week"]
        self.assertTrue(week["partial_week"])
        self.assertIsNone(week["change_pct"])

    def test_first_run_on_the_first_day_of_last_week_is_not_partial(self):
        week = why([run("2026-11-29", 4.0), run(TODAY, 2.0)])["week"]
        self.assertFalse(week["partial_week"])
        self.assertEqual(week["change_pct"], -50.0)

    def test_unknown_cost_is_counted_not_zero(self):
        week = why([run(TODAY, None), run(TODAY, 1.5), run(TODAY, "x")])["week"]
        self.assertEqual((week["runs"], week["cost_usd"], week["unknown_cost_runs"]), (3, 1.5, 2))

    def test_running_and_future_runs_are_left_out(self):
        week = why([run(TODAY, 1.0, status="running"), run("2026-12-13", 1.0), run(TODAY, 2.0)])["week"]
        self.assertEqual((week["runs"], week["cost_usd"]), (1, 2.0))

    def test_tokens_are_summed_and_bad_tokens_ignored(self):
        week = why([run(TODAY, 1.0, tokens={"input": 2, "output": 3}), run(TODAY, 1.0, tokens={"input": -1}),
                    run(TODAY, 1.0, tokens={"input": 5})])["week"]
        self.assertEqual(week["tokens"], {"input": 7, "output": 3})


class Background(unittest.TestCase):
    receipt = msg(COLLEAGUE, level="background")

    def test_scheduled_trial_carried_a_receipt(self):
        r = run(TODAY, None, [due(TASK), self.receipt], woke_by="normal")
        self.assertEqual(costwhy.run_waker(r, CFG, WORKS), ("scheduled", None))

    def test_ready_work_with_only_receipts(self):
        r = run(TODAY, None, [self.receipt], woke_by="work")
        self.assertEqual(costwhy.run_waker(r, CFG, WORKS), ("work", None))

    def test_recorded_work_is_not_an_unclassified_wake(self):
        view = why([run(TODAY, None, woke_by="work"), run(TODAY, 1.0)])
        buckets = {item["waker"]: item for item in view["woke_by"]}
        self.assertEqual(set(buckets), {"work", "other"})
        self.assertEqual(buckets["work"]["unknown_cost_runs"], 1)
        self.assertIn("work", buckets["work"]["label"])
        self.assertEqual(view["not_tied_to_one_work"]["runs"], 2)

    def test_expiry_counts_but_advice_cannot_help(self):
        r = run(TODAY, None, [self.receipt], woke_by="background")
        self.assertEqual(costwhy.run_waker(r, CFG, WORKS), ("colleague", None))
        self.assertNotIn("repeated_wakes", ids(why([r] * 20)))

    def test_legacy_mixed_has_no_level_summary(self):
        r = run(TODAY, None, [self.receipt, job(TASK)])
        self.assertEqual(costwhy.run_waker(r, CFG, WORKS), ("job", None))

    def test_credit_the_actionable_sender(self):
        other = "employee-" + "b" * 32
        r = run(TODAY, None, [self.receipt, msg(other)], woke_by="normal")
        item, = [s for s in why([r] * 20)["suggestions"] if s["id"] == "repeated_wakes"]
        self.assertIn(other, item["evidence"])


class WokeBy(unittest.TestCase):
    def waker(self, events):
        return costwhy.run_waker({"events": events}, CFG, WORKS)

    def test_a_human_sender_is_a_person(self):
        self.assertEqual(self.waker([msg("david")]), ("person", None))

    def test_an_operator_relay_is_a_person(self):
        self.assertEqual(self.waker([msg("codex-desktop", source="codex-desktop-1")]), ("person", None))

    def test_an_employee_is_a_colleague(self):
        self.assertEqual(self.waker([msg(COLLEAGUE)]), ("colleague", None))

    def test_a_board_post_is_a_colleague_even_from_a_human_id(self):
        self.assertEqual(self.waker([msg("david", source="board:synthetics")]), ("colleague", None))

    def test_an_answer_is_read_like_a_message(self):
        self.assertEqual(self.waker([dict(msg("david"), kind="answer")]), ("person", None))

    def test_a_job_exit(self):
        self.assertEqual(self.waker([job(TASK)]), ("job", None))

    def test_a_routine_due_names_its_kind(self):
        self.assertEqual(self.waker([due(ROUTINE)]), ("routine", "hourly-check"))

    def test_other_due_work_is_scheduled(self):
        self.assertEqual(self.waker([due(TASK)]), ("scheduled", None))

    def test_a_reminder_is_scheduled(self):
        self.assertEqual(self.waker([{"kind": "reminder", "work_id": TASK}]), ("scheduled", None))

    def test_a_source_update(self):
        self.assertEqual(self.waker([{"kind": "source_update", "source": "/docs"}]), ("source", None))

    def test_no_events_is_other(self):
        self.assertEqual(self.waker([]), ("other", None))

    def test_an_unknown_kind_is_other(self):
        self.assertEqual(self.waker([{"kind": "meeting"}]), ("other", None))

    def test_a_person_wins_over_a_job_and_a_routine(self):
        self.assertEqual(self.waker([due(ROUTINE), job(TASK), msg("david")]), ("person", None))

    def test_a_job_wins_over_a_routine(self):
        self.assertEqual(self.waker([due(ROUTINE), job(TASK)]), ("job", None))

    def test_shares_add_up_and_order_by_cost(self):
        view = why([run(TODAY, 1.0, [msg("david")]), run(TODAY, 3.0, [due(ROUTINE)]), run(TODAY, 0.0, [])])
        rows = [(r["waker"], r["runs"], r["cost_usd"], r["share"]) for r in view["woke_by"]]
        self.assertEqual(rows, [("routine:hourly-check", 1, 3.0, 0.75), ("person", 1, 1.0, 0.25),
                                ("other", 1, 0.0, 0.0)])
        self.assertEqual(view["woke_by"][0]["label"], "routine: hourly-check")


class ByWork(unittest.TestCase):
    def test_attribution_woke_names_the_work(self):
        record = {"work_ids": [TASK2, TASK], "attribution": {"how": {TASK2: ["wrote"], TASK: ["woke", "wrote"]}}}
        self.assertEqual(costwhy.run_work(record), TASK)

    def test_attribution_without_woke_is_not_tied_even_if_an_event_names_one(self):
        record = {"work_ids": [TASK], "attribution": {"how": {TASK: ["wrote"]}}, "events": [job(TASK)]}
        self.assertIsNone(costwhy.run_work(record))

    def test_old_record_falls_back_to_the_event_work(self):
        self.assertEqual(costwhy.run_work({"events": [job(TASK)]}), TASK)

    def test_old_record_uses_a_valid_found_work_ref(self):
        ref = {"id": TASK, "valid": True, "found": True}
        self.assertEqual(costwhy.run_work({"events": [msg(COLLEAGUE, work_ref=ref)]}), TASK)

    def test_a_work_ref_not_found_is_not_tied(self):
        ref = {"id": TASK, "valid": True, "found": False}
        self.assertIsNone(costwhy.run_work({"events": [msg(COLLEAGUE, work_ref=ref)]}))

    def test_top_three_rest_and_not_tied(self):
        runs = [run(TODAY, 4.0, [job(TASK)]), run(TODAY, 1.0, [job(TASK)]), run(TODAY, 3.0, [job(TASK2)]),
                run(TODAY, 2.0, [job(TASK3)]), run(TODAY, 1.0, [job(TASK4)]), run(TODAY, 1.0, [msg("david")])]
        view = why(runs)
        self.assertEqual([(w["work_id"], w["title"], w["runs"], w["cost_usd"]) for w in view["top_works"]],
                         [(TASK, "Ship the thing", 2, 5.0), (TASK2, "Second", 1, 3.0), (TASK3, "Third", 1, 2.0)])
        self.assertEqual((view["other_works"]["runs"], view["other_works"]["cost_usd"]), (1, 1.0))
        untied = view["not_tied_to_one_work"]
        self.assertEqual((untied["runs"], untied["cost_usd"], untied["share"]), (1, 1.0, round(1 / 12, 3)))


class Loading(unittest.TestCase):
    FIRST = {"input_tokens": 2, "cache_creation_input_tokens": 30, "cache_read_input_tokens": 8}

    def test_first_call_against_run_total(self):
        runs = [run(TODAY, 1.0, tokens={"input": 50, "output": 50}, context_budget={"first_call": self.FIRST}),
                run(TODAY, 1.0, executor="codex", tokens={"input": 9}, context_budget={"first_call": self.FIRST}),
                run(TODAY, 1.0, tokens={"input": 9})]
        load = why(runs)["loading"]
        self.assertEqual((load["load_tokens"], load["total_tokens"], load["load_share"]), (40, 100, 0.4))
        self.assertEqual((load["runs_measured"], load["runs_unknown"]), (1, 2))

    def test_a_bad_first_call_is_unknown(self):
        bad = dict(self.FIRST, input_tokens=True)
        load = why([run(TODAY, 1.0, tokens={"input": 5}, context_budget={"first_call": bad})])["loading"]
        self.assertEqual((load["runs_measured"], load["runs_unknown"], load["load_share"]), (0, 1, None))


def hourly(n, **extra):
    return [run(TODAY, 0.5, [due(ROUTINE)], **dict(ENFORCE, **extra)) for _ in range(n)]


class Suggestions(unittest.TestCase):
    def test_idle_routine_fires_at_24_hourly_runs_with_skip_off(self):
        view = why(hourly(24))
        item = [s for s in view["suggestions"] if s["id"] == "idle_routine"][0]
        self.assertEqual(item["command"], "synthetics --home /h routine idle-skip hourly-check on")
        self.assertEqual(item["kind"], "fix")
        self.assertIn("24 hourly-check runs this week, $12.00", item["evidence"])

    def test_idle_routine_not_below_24(self):
        self.assertNotIn("idle_routine", ids(why(hourly(23))))

    def test_idle_routine_not_when_skip_is_on(self):
        works = dict(WORKS, **{ROUTINE: routine_work(ROUTINE, "hourly-check", idle_skip=True)})
        self.assertNotIn("idle_routine", ids(why(hourly(30), works)))

    def test_idle_routine_ignores_a_closed_routine_with_skip_on(self):
        works = dict(WORKS, **{ROUTINE: routine_work(ROUTINE, "hourly-check", idle_skip=True, status="done")})
        self.assertIn("idle_routine", ids(why(hourly(30), works)))

    def test_cost_defaults_when_not_enforce(self):
        view = why([run(TODAY, 1.0, context_budget={"mode": "measure"})])
        item = [s for s in view["suggestions"] if s["id"] == "cost_defaults"][0]
        self.assertEqual(item["command"], "synthetics --home /h upgrade cost-defaults")
        self.assertIn("context budget is measure, not enforce", item["evidence"])
        self.assertNotIn("no compact routine", item["evidence"])

    def test_cost_defaults_when_no_compact_routine(self):
        works = {k: v for k, v in WORKS.items() if k != COMPACT}
        item = [s for s in why([run(TODAY, 1.0, **ENFORCE)], works)["suggestions"] if s["id"] == "cost_defaults"][0]
        self.assertEqual(item["evidence"], "no compact routine")

    def test_cost_defaults_reads_the_latest_run(self):
        runs = [run("2026-12-11", 1.0, context_budget={"mode": "off"}), run(TODAY, 1.0, **ENFORCE)]
        self.assertNotIn("cost_defaults", ids(why(runs)))

    def test_no_cost_defaults_when_enforce_and_compact(self):
        self.assertNotIn("cost_defaults", ids(why([run(TODAY, 1.0, **ENFORCE)])))

    def test_repeated_wakes_name_the_sender_and_the_action(self):
        view = why([run(TODAY, 0.1, [msg(COLLEAGUE)], **ENFORCE) for _ in range(20)])
        item = [s for s in view["suggestions"] if s["id"] == "repeated_wakes"][0]
        self.assertEqual(item["kind"], "advice")
        self.assertIsNone(item["command"])
        self.assertIn("Ask %s to send receipts and status notes as background" % COLLEAGUE, item["says"])
        self.assertIn("20 wakes from %s" % COLLEAGUE, item["evidence"])

    def test_repeated_wakes_not_below_20_and_never_for_a_person(self):
        runs = [run(TODAY, 0.1, [msg(COLLEAGUE)], **ENFORCE) for _ in range(19)]
        runs += [run(TODAY, 0.1, [msg("david")], **ENFORCE) for _ in range(30)]
        self.assertNotIn("repeated_wakes", ids(why(runs)))

    def oversized(self, over, under):
        layers = {"work": {"est_tokens": 7000, "cap": 5000}, "rest": {"est_tokens": 4100, "cap": 4000},
                  "memory": {"est_tokens": 9500, "cap": 9000}, "index": {"est_tokens": 100, "cap": 1000}}
        big = {"mode": "enforce", "layered": {"total": {"over": True}, "layers": layers}}
        small = {"mode": "enforce", "layered": {"total": {"over": False}, "layers": {}}}
        return ([run(TODAY, 1.0, context_budget=big) for _ in range(over)]
                + [run(TODAY, 1.0, context_budget=small) for _ in range(under)])

    def test_oversized_load_names_the_furthest_layer(self):
        item = [s for s in why(self.oversized(5, 5))["suggestions"] if s["id"] == "oversized_load"][0]
        self.assertIn("5 of 10 wakes over the snapshot cap", item["evidence"])
        self.assertIn("the work layer is the furthest over its cap (7000 est. tokens, cap 5000)", item["evidence"])

    def test_oversized_load_needs_half(self):
        self.assertNotIn("oversized_load", ids(why(self.oversized(4, 6))))

    def test_oversized_load_needs_10_runs(self):
        self.assertNotIn("oversized_load", ids(why(self.oversized(9, 0))))

    def test_last_week_never_fires_a_suggestion(self):
        old = [run("2026-12-01", 0.5, [due(ROUTINE)], **ENFORCE) for _ in range(30)]
        self.assertEqual(why(old + [run(TODAY, 0.1, **ENFORCE)])["suggestions"], [])


class Text(unittest.TestCase):
    def test_plain_lines(self):
        runs = [run("2026-11-29", 2.0)] + hourly(24)
        text = why(runs)["text"]
        self.assertEqual(text[0], "Last 7 days (2026-12-06 to 2026-12-12): $12.00 over 24 runs. "
                                  "The 7 days before: $2.00 (+500.0%).")
        self.assertIn("Woken by routine: hourly-check: 24 runs, $12.00 (100%).", text)
        self.assertTrue(any(line.startswith("Suggestion: Let the hourly-check skip") and
                            line.endswith("Run: synthetics --home /h routine idle-skip hourly-check on")
                            for line in text))

    def test_unmeasured_is_not_a_saving(self):
        view = why([run("2026-11-29", 4.0), run(TODAY, None, [job(TASK)]), run(TODAY, None)])
        self.assertEqual(view["week"]["change_pct"], -100.0)  # JSON compares known subtotals.
        lines = view["text"]
        self.assertIn("cost unknown over 2 runs", lines[0])
        self.assertIn("The 7 days before: $4.00", lines[0])
        self.assertIn("no comparison", lines[0])
        self.assertNotIn("%", lines[0])
        self.assertNotIn("$0.00", " ".join(lines))
        self.assertIn("Work Ship the thing: 1 runs, cost unknown.", lines)
        self.assertIn("Not tied to one work: 1 runs, cost unknown.", lines)

    def test_missing_on_either_side(self):
        old = run("2026-11-29", 4.0)
        now = run(TODAY, 1.0)
        for day, amount in [("2026-11-29", "$4.00"), (TODAY, "$1.00")]:
            with self.subTest(day=day):
                lines = why([old, now, run(day, None)])["text"]
                self.assertIn(amount + " known (1 of 2 runs unmeasured)", lines[0])
                self.assertNotIn("%", lines[0])
                if day == TODAY:
                    self.assertNotIn("%", " ".join(lines))
                    self.assertIn("$1.00 known", lines[1])
        head = why([run("2026-11-29", None), now])["text"][0]
        self.assertIn("The 7 days before: cost unknown", head)

    def test_measured_zero_is_real(self):
        head = why([run("2026-11-29", 4.0), run(TODAY, 0.0)])["text"][0]
        self.assertIn("$0.00 over 1 runs", head)
        self.assertIn("(-100.0%)", head)

    def test_unmeasured_suggestion_evidence(self):
        runs = [run(TODAY, None, [due(ROUTINE)]) for _ in range(24)]
        runs += [run(TODAY, None, [msg(COLLEAGUE)]) for _ in range(20)]
        evidence = {s["id"]: s["evidence"] for s in why(runs)["suggestions"]}
        for key in ("idle_routine", "repeated_wakes"):
            self.assertIn("cost unknown", evidence[key])

    def test_partial_week_line(self):
        self.assertIn("Partial week: under 14 days of runs, so no comparison.", why([run(TODAY, 1.0)])["text"][0])


def owner_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("SYNTHETICS_")}


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "a"
        with Store(self.home) as store:
            store.initialize("Morgan", "developer")
            write_host_humans(self.home)
            run_ = store.run_begin(event_ids=[])
            store.run_finish(run_["id"], "x", cost=1.25)
            record = store.run_get(run_["id"])
            record["events"] = [msg("david")]
            store._save("runs", record, "test.why")

    def call(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, owner_env(), clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_usage_carries_why(self):
        code, out, err = self.call(["--home", str(self.home), "usage"])
        self.assertEqual(code, 0, err)
        why_ = json.loads(out)["why"]
        self.assertEqual((why_["week"]["runs"], why_["week"]["cost_usd"]), (1, 1.25))
        self.assertEqual([r["waker"] for r in why_["woke_by"]], ["person"])
        self.assertTrue(why_["text"][0].startswith("Last 7 days"))

    def test_session_snapshot_does_not_carry_why(self):
        with Store(self.home) as store:
            self.assertNotIn("why", store.context()["usage"])
            self.assertNotIn("why", store.usage())


class CounterCoverage(unittest.TestCase):
    def test_partial_and_zero(self):
        view = why([run(TODAY, None, tokens={"input": 0, "output": 3}),
                    run(TODAY, None, tokens={"input": 1000}), run(TODAY, None)])
        self.assertEqual(view["week"].get("token_runs"), {"input": 2, "output": 1})
        self.assertIn("Tokens this week: input 1,000 (2/3 runs), output 3 (1/3 runs).", view["text"])

    def test_invalid_and_running(self):
        week = why([run(TODAY, None, tokens={"input": 1, "output": True}),
                    run(TODAY, None, tokens={"input": 8}, status="running")])["week"]
        self.assertEqual(week.get("token_runs"), {})

    def test_prior_window(self):
        view = why([run("2026-11-29", None, tokens={"cached_input": 4}), run(TODAY, None)])
        self.assertEqual(view["week"]["last_week"].get("token_runs"), {"cached_input": 1})
        self.assertIn("Tokens previous week: cached_input 4 (1/1 runs).", view["text"])
        self.assertIn("Tokens this week: not measured.", view["text"])

    def test_no_telemetry(self):
        self.assertIn("Tokens this week: not measured.", why([run(TODAY, 1)])["text"])
