"""#164 P1: context_budget modes off | measure | enforce (Codex GO event-f7216409, Q1-Q10)."""
import json
import tempfile
import unittest
from pathlib import Path

from synthetics import contextbudget, runtime
from synthetics.promptcontext import render_context
from synthetics.store import Store


def render(ctx):
    return render_context(ctx, preamble="")


def write_config(home, budget):
    (Path(home) / "runtime.json").write_text(json.dumps({"context_budget": budget}))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "employee"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Vesper", "Maintainer")
        self.store.entity_put("synthetics", "Synthetics", "project")

    def fill(self, facts=120, procedures=20):
        for i in range(facts):
            self.store.memory_put("synthetics", "fact %03d about a merged change and its sha" % i,
                                  "value %03d " % i + "detail " * 60, source="event-%032x" % i)
        for i in range(procedures):
            self.store.memory_put("synthetics", "procedure %03d: always check before writing" % i,
                                  "step " * 40, kind="procedure", source="file %d" % i)

    def session(self, events=()):
        for sender, body in events:
            self.store.feed(sender, body)
        run = self.store.run_begin()
        ctx = self.store.context(run_id=run["id"])
        ctx["events"] = ctx["pending_events"] = run["events"]
        ctx["run"] = run
        return run, ctx


class Config(Base):
    def test_defaults_and_mode_default_enforce(self):
        c = contextbudget.parse(None)
        self.assertEqual(c["mode"], "enforce")  # 0.2.1 cost defaults C1 (was measure)
        self.assertEqual(c["R"], 3.0)
        self.assertEqual(c["total"], 28000)  # #164 follow-up Q1
        self.assertEqual(c["caps"]["memory"], 11000)  # P2-fix A: + selection 1000
        self.assertEqual(c["problems"], [])

    def test_bad_values_fall_back_and_are_reported(self):
        c = contextbudget.parse({"mode": "loud", "R": 0, "total": True, "caps": {"work": -1, "nope": 5}, "x": 1})
        self.assertEqual(c["mode"], "enforce")  # 0.2.1 cost defaults C1 (was measure)
        self.assertEqual(c["R"], 3.0)
        self.assertEqual(c["total"], 28000)  # #164 follow-up Q1
        self.assertEqual(c["caps"]["work"], 5000)
        self.assertEqual(len(c["problems"]), 6)
        self.assertEqual(contextbudget.parse("measure")["mode"], "enforce")  # not an object: the default

    def test_runtime_key_never_invalidates_config_and_is_not_self_service(self):
        self.assertIn("context_budget", runtime.OPTIONAL)
        self.assertNotIn("context_budget", runtime.SELF_SERVICE)
        self.assertEqual(runtime._optional("context_budget", "garbage"), "garbage")
        settings = runtime.parse_assignments(['context_budget={"mode": "enforce"}'])
        self.assertEqual(settings, {"context_budget": {"mode": "enforce"}})
        with self.assertRaises(ValueError):
            runtime.parse_assignments(["context_budget={not json"])

    def test_load_reads_runtime_json(self):
        write_config(self.home, {"mode": "enforce", "R": 3.5})
        c = contextbudget.load(self.home)
        self.assertEqual((c["mode"], c["R"]), ("enforce", 3.5))


class Modes(Base):
    def test_off_records_nothing_and_returns_same(self):
        write_config(self.home, {"mode": "off"})
        run, ctx = self.session([("codex-manager", "hello")])
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.assertIs(shown, ctx)
        self.assertIsNone(record)

    def test_measure_leaves_snapshot_byte_identical(self):
        write_config(self.home, {"mode": "measure"})  # 0.2.1: measure is explicit now
        self.fill()
        run, ctx = self.session([("codex-manager", "x" * 20000)])
        before = render(ctx)
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.assertEqual(render(shown), before)
        self.assertNotIn("context_budget", shown)
        self.assertEqual(record["mode"], "measure")
        self.assertEqual(record["shown"], "full")
        self.assertIsInstance(record["layered"]["total"]["est_tokens"], int)
        self.assertLess(record["layered"]["total"]["bytes"], record["full"]["total"]["bytes"])

    def test_measure_record_is_not_shown_in_later_snapshots(self):
        run, ctx = self.session([("codex-manager", "hello")])
        _, record = contextbudget.prepare(self.store, ctx, render)
        self.store.run_context_budget(run["id"], record)
        self.store.run_finish(run["id"], "done")
        later = self.store.context()
        self.assertTrue(later["recent_runs"])
        self.assertNotIn("context_budget", later["recent_runs"][0])
        self.assertEqual(self.store.context_budget_latest()["run"], run["id"])

    def test_enforce_shows_layers_within_caps_and_continuations(self):
        self.fill(facts=300, procedures=40)
        write_config(self.home, {"mode": "enforce"})
        run, ctx = self.session([("codex-manager", "x" * 20000)])
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.assertEqual(record["shown"], "layered")
        self.assertNotIn("memories", shown)
        for key in ("since_dream", "long_term", "project_knowledge", "memory_index", "context_budget"):
            self.assertIn(key, shown)
        layers = record["layered"]["layers"]
        for name in ("working", "long_term", "index", "memory"):
            self.assertFalse(layers[name]["over"], (name, layers[name]))
        cuts = shown["context_budget"]["cuts"]
        self.assertTrue(cuts)
        for cut in cuts:
            self.assertIn(cut["continue_with"], ("memory_search", "work_get", "event_get", "thread_history",
                                                 "employee_context", "project_memory_search"))
            self.assertTrue(cut["args"])
            self.assertTrue(all(isinstance(a, dict) for a in cut["args"]))
        self.assertEqual(shown["context_budget"]["method"], contextbudget.METHOD)
        self.assertTrue(shown["memory_context_truncated"])

    def test_enforce_since_dream_shows_newer_memories(self):
        self.fill(facts=10, procedures=0)
        write_config(self.home, {"mode": "enforce"})
        run, ctx = self.session()
        ctx["working_context"] = {"id": "memory-" + "0" * 32, "kind": "belief", "value": "dream",
                                  "created_at": "2000-01-01T00:00:00Z"}
        newest = self.store.memory_put("synthetics", "answer arrived after the dream", "Codex said yes",
                                       source="event-x")
        shown, _ = contextbudget.prepare(self.store, ctx, render)
        ids = [m["id"] for m in shown["since_dream"]["memories"]]
        self.assertEqual(ids[0], newest["id"])

    def test_enforce_long_event_is_head_with_pointer_never_dropped(self):
        write_config(self.home, {"mode": "enforce"})
        run, ctx = self.session([("codex-manager", "é" * 9000)])
        shown, _ = contextbudget.prepare(self.store, ctx, render)
        self.assertEqual(len(shown["events"]), 1)
        event = shown["events"][0]
        self.assertTrue(event["body_truncated"])
        self.assertEqual(event["body_len"], 9000)
        self.assertLessEqual(len(event["body"].encode("utf-8")), contextbudget.EVENT_BODY_BYTES)
        self.assertEqual(event["body_next"]["tool"], "event_get")
        self.assertTrue(any(c["continue_with"] == "event_get" and any(a.get("id") == event["id"] for a in c["args"])
                            for c in shown["context_budget"]["cuts"]))
        self.assertEqual(len(ctx["events"][0]["body"]), 9000)  # the full snapshot is untouched

    def test_enforce_work_keeps_waits_and_marks_partial_evidence(self):
        write_config(self.home, {"mode": "enforce"})
        work = self.store.work_put("W", description="d" * 2000, note="n" * 3000, status="waiting",
                                   waiting_for="Codex", wake_at="2030-01-01T00:00:00Z", priority=7)
        paths = []
        for i in range(5):
            path = self.store.workspace / ("log-%d.txt" % i)
            path.write_text("x")
            paths.append(str(path))
        self.store.work_put(id=work["id"], evidence=[{"level": "observed", "ref": p} for p in paths])
        run, ctx = self.session()
        shown, _ = contextbudget.prepare(self.store, ctx, render)
        row = next(w for w in shown["work"] if w["id"] == work["id"])
        self.assertEqual((row["status"], row["waiting_for"], row["wake_at"], row["priority"]),
                         ("waiting", "Codex", "2030-01-01T00:00:00.000000Z", 7))
        self.assertEqual(row["evidence_count"], 5)
        self.assertEqual(len(row["evidence"]), 2)
        self.assertTrue(row["evidence_partial"])
        self.assertTrue(row["text_cut"])
        self.assertTrue(any(c["continue_with"] == "work_get" and any(a.get("id") == work["id"] for a in c["args"])
                            for c in shown["context_budget"]["cuts"]))

    def test_enforce_failure_falls_back_to_full(self):
        write_config(self.home, {"mode": "enforce"})
        run, ctx = self.session([("codex-manager", "hello")])
        original = contextbudget.layered
        contextbudget.layered = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            shown, record = contextbudget.prepare(self.store, ctx, render)
        finally:
            contextbudget.layered = original
        self.assertIs(shown, ctx)
        self.assertEqual(record["shown"], "full")
        self.assertEqual(record["layered_error"], "RuntimeError")


class Accounting(Base):
    def test_total_is_rendered_bytes_and_overhead_visible(self):
        run, ctx = self.session([("codex-manager", "hello")])
        config = contextbudget.parse(None)
        rendered = len(render(ctx).encode("utf-8"))
        acc = contextbudget.account(ctx, config, rendered_bytes=rendered)
        self.assertEqual(acc["total"]["bytes"], rendered)
        self.assertEqual(acc["total"]["est_tokens"], -(-rendered // 3))
        self.assertGreaterEqual(acc["overhead_bytes"], 0)
        self.assertEqual(acc["method"], "estimate (utf8 bytes / R)")


class Projects(Base):
    """Q6: max 3 readable projects; an ungranted project never contributes text."""

    def ps(self, name):
        from synthetics.projects import ProjectStore
        return ProjectStore(self.home.parent / "projects" / name / "memory.sqlite3", name)

    def lesson(self, name, text):
        with self.ps(name) as ps:
            ps.append([{"kind": "lesson", "body": {"statement": text, "applies_when": "always", "uncertainty": "low"}}],
                      author="operator", operator=True)

    def test_digest_from_granted_project_only(self):
        me = self.store.identity()["id"]
        with self.ps("alpha") as ps:
            ps.grant(me, "read", by="operator")
        with self.ps("beta") as ps:
            ps.grant("employee-someone-else", "read", by="operator")
        self.lesson("alpha", "ALPHA-MARKER lesson")
        self.lesson("beta", "BETA-MARKER lesson")
        write_config(self.home, {"mode": "enforce"})
        run, ctx = self.session([("codex-manager", "hello")])
        ctx["events"] = [dict(ctx["events"][0], project_ref={"id": "beta"}),
                         dict(ctx["events"][0], id="event-other", project_ref={"id": "alpha"})]
        shown, _ = contextbudget.prepare(self.store, ctx, render)
        text = json.dumps(shown["project_knowledge"])
        self.assertIn("ALPHA-MARKER", text)
        self.assertNotIn("BETA-MARKER", json.dumps(shown))
        self.assertEqual([p["project"] for p in shown["project_knowledge"]], ["alpha"])

    def test_at_most_three_projects(self):
        me = self.store.identity()["id"]
        events = []
        run, ctx = self.session([("codex-manager", "hello")])
        for i in range(5):
            name = "p%d" % i
            with self.ps(name) as ps:
                ps.grant(me, "read", by="operator")
            self.lesson(name, "lesson %d" % i)
            events.append(dict(ctx["events"][0], id="event-%d" % i, created_at="2026-12-0%dT00:00:00Z" % (i + 1),
                               project_ref={"id": name}))
        ctx["events"] = events
        names = contextbudget.relevant_projects(self.store, ctx, me)
        self.assertEqual(names, ["p4", "p3", "p2"])


class Telemetry(Base):
    def test_first_call_usage_integers_only_once(self):
        from synthetics import ledgerline
        path = self.home / "runs" / "run-x.stream.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        reducer = ledgerline.StreamReducer(path)
        usage = {"input_tokens": 12, "cache_creation_input_tokens": 30000, "cache_read_input_tokens": 5,
                 "output_tokens": 7, "service_tier": "standard"}
        reducer.feed(json.dumps({"type": "assistant", "message": {"usage": usage, "content": []}}))
        reducer.feed(json.dumps({"type": "assistant", "message": {"usage": dict(usage, input_tokens=99),
                                                                   "content": []}}))
        reducer.close()
        facts = [json.loads(line) for line in path.read_text().splitlines()]
        first = [f for f in facts if f["kind"] == "first_call"]
        self.assertEqual(len(first), 1)
        self.assertEqual(ledgerline.stream_first_call(self.home, "run-x"),
                         {"input_tokens": 12, "cache_creation_input_tokens": 30000, "cache_read_input_tokens": 5})
        self.assertNotIn("service_tier", first[0])

    def test_run_finish_attaches_first_call_and_status_summary(self):
        from synthetics import ledgerline, sharedstatus
        write_config(self.home, {"mode": "measure"})  # 0.2.1: measure is explicit now
        run, ctx = self.session([("codex-manager", "hello")])
        _, record = contextbudget.prepare(self.store, ctx, render)
        self.store.run_context_budget(run["id"], record)
        (self.home / "runs").mkdir(exist_ok=True)
        reducer = ledgerline.StreamReducer(self.home / "runs" / (run["id"] + ".stream.jsonl"))
        reducer.feed(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 3,
                                 "cache_creation_input_tokens": 40, "cache_read_input_tokens": 0}, "content": []}}))
        reducer.close()
        self.store.run_finish(run["id"], "done")
        latest = self.store.context_budget_latest()
        self.assertEqual(latest["record"]["first_call"]["cache_creation_input_tokens"], 40)
        status = sharedstatus.build(self.store)["context_budget"]
        self.assertEqual(status["first_call_tokens"], 43)
        self.assertEqual(status["mode"], "measure")
        self.assertEqual(status["shown"], "full")
        self.assertIsInstance(status["layered"]["est_tokens"], int)
        self.assertNotIn("hello", json.dumps(status))


class Doctor(Base):
    def test_bad_config_is_a_doctor_line_and_defaults_apply(self):
        from synthetics import doctor
        write_config(self.home, {"mode": "loud"})
        report = doctor.diagnose(self.home, launchd=lambda label: (False, None))
        codes = [f["code"] for f in report["findings"] if f["level"] == "warning"]
        self.assertIn("context_budget_config", codes)
        self.assertEqual(report["context_budget"]["mode"], "enforce")  # 0.2.1 cost defaults C1 (was measure)


class Threads(Base):
    def test_thread_items_trimmed_newest_kept_with_continuation(self):
        write_config(self.home, {"mode": "enforce"})
        for i in range(40):
            self.store.feed("codex-manager", "t%02d " % i + "x" * 1500, thread="thread-main")
        drained = self.store.run_begin()
        self.store.run_finish(drained["id"], "drained")
        self.store.feed("codex-manager", "newest", thread="thread-main")
        run = self.store.run_begin()
        ctx = self.store.context(run_id=run["id"])
        ctx["events"] = ctx["pending_events"] = run["events"]
        ctx["run"] = run
        full_items = ctx["threads"]["thread-main"]["items"]
        shown, record = contextbudget.prepare(self.store, ctx, render)
        thread = shown["threads"]["thread-main"]
        self.assertLess(len(thread["items"]), len(full_items))
        self.assertTrue(thread["truncated"])
        self.assertEqual(thread["items"][-1], full_items[-1])
        cuts = [c for c in shown["context_budget"]["cuts"] if c["continue_with"] == "thread_history"]
        self.assertEqual(len(cuts), 1)
        self.assertEqual(cuts[0]["args"], [{"thread": "thread-main", "limit": 50}])
        self.assertFalse(record["layered"]["layers"]["events"]["over"])


class EngineSessions(unittest.TestCase):
    """The engine applies the mode: measure gives the brain today's snapshot and records; enforce gives layers."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "employee"
        with Store(self.home) as store:
            store.initialize("Vesper", "Maintainer")

    def run_session(self, body):
        from types import SimpleNamespace
        from synthetics.engine import Engine
        seen = {}

        class Brain:
            def run(self, context):
                seen["context"] = context
                return SimpleNamespace(summary="ok", cost=0.01)
        with Store(self.home) as store:
            store.feed("codex-manager", body)
        Engine(self.home, Brain()).run(max_turns=1)
        with Store(self.home) as store:
            return seen["context"], store.context_budget_latest()

    def test_explicit_measure_brain_gets_full_snapshot_and_run_keeps_accounting(self):
        write_config(self.home, {"mode": "measure"})  # 0.2.1: was the default, now explicit
        context, latest = self.run_session("x" * 9000)
        self.assertIn("memories", context)
        self.assertNotIn("context_budget", context)
        self.assertEqual(len(context["events"][0]["body"]), 9000)
        self.assertEqual(latest["record"]["mode"], "measure")
        self.assertEqual(latest["record"]["shown"], "full")
        self.assertEqual(latest["run"], context["run"]["id"])

    def test_enforce_brain_gets_layered_view(self):
        write_config(self.home, {"mode": "enforce"})
        context, latest = self.run_session("x" * 9000)
        self.assertNotIn("memories", context)
        self.assertEqual(context["context_budget"]["mode"], "enforce")
        self.assertTrue(context["events"][0]["body_truncated"])
        self.assertEqual(latest["record"]["shown"], "layered")

    def test_off_records_nothing(self):
        write_config(self.home, {"mode": "off"})
        context, latest = self.run_session("hello")
        self.assertIn("memories", context)
        self.assertIsNone(latest)


if __name__ == "__main__":
    unittest.main()
