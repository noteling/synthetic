"""#164 P3-fix: current inputs fit the events cap (Codex ruling event-2464578c, GO event-3f50e5fb).

Trigger it fixes: one enforce session whose 3 docs source_updates (17/17/31 KB) at fixed 8 KB heads put the events
layer at ~9000/6000 and the shown view over its total. Now one common head n in [1 KB, 8 KB] is chosen so the events
layer, as accounted, fits caps.events; at the floor it may still go over, and then the reason is named.
"""
import json
import unittest

from synthetics import contextbudget, doctor, lookout, sharedstatus
from synthetics.promptcontext import project_context

from tests.test_context_budget import Base, render, write_config


def doc_body(size, seed):
    """Markdown-like text with quotes, backslashes, tabs and newlines, so JSON escaping counts (P0 probe finding)."""
    line = ('| `%s` | "quoted" value\\path\twith tab | ok |\n' % seed)
    text = "source-root: /docs\nfile: %s.md\n\n---\n\n" % seed
    while len(text.encode("utf-8")) < size:
        text += line
    return text.encode("utf-8")[:size].decode("utf-8", "ignore")


SIZES = (17310, 17266, 30597)  # the run-99d7093e bodies (P3fix-P0 probe)


class Fit(Base):
    def enforce(self, bodies, **budget):
        write_config(self.home, dict({"mode": "enforce"}, **budget))
        run, ctx = self.session([("source-watcher", body) for body in bodies])
        shown, record = contextbudget.prepare(self.store, ctx, render)
        return run, ctx, shown, record

    def events_est(self, view):
        config = contextbudget.load(self.home)
        return contextbudget.account(view, config)["layers"]["events"]["est_tokens"]


class T1ThreeDocs(Fit):
    def test_fits_cap_every_cut_has_body_next_and_heads_identical(self):
        bodies = [doc_body(n, "doc%d" % i) for i, n in enumerate(SIZES)]
        run, ctx, shown, record = self.enforce(bodies)
        # A2: the estimate the store uses (after the dedupe), not raw bytes
        self.assertLessEqual(record["layered"]["layers"]["events"]["est_tokens"], 6000)
        self.assertLessEqual(self.events_est(shown), 6000)
        self.assertEqual(len(shown["events"]), 3)
        for event in shown["events"]:
            self.assertTrue(event["body_truncated"])
            self.assertEqual(event["body_next"], {"tool": "event_get", "id": event["id"],
                                                  "body_offset": len(event["body"])})
        self.assertEqual(shown["events"], shown["pending_events"])
        self.assertEqual(shown["events"], shown["run"]["events"])
        _view, refs = project_context(shown)
        self.assertEqual(refs.get("/pending_events"), "/events")
        self.assertEqual(refs.get("/run/events"), "/events")
        fit = record["events_fit"]
        self.assertEqual((fit["inputs"], fit["cut"], fit["at_floor"]), (3, 3, False))
        self.assertTrue(contextbudget.EVENT_HEAD_FLOOR_BYTES <= fit["head_bytes"] < contextbudget.EVENT_BODY_BYTES)
        self.assertNotIn("overflow_reason", record)
        cut_ids = {a["id"] for c in shown["context_budget"]["cuts"] if c["continue_with"] == "event_get"
                   for a in c["args"]}
        self.assertEqual(cut_ids, {e["id"] for e in shown["events"]})

    def test_largest_head_that_fits(self):
        bodies = [doc_body(n, "doc%d" % i) for i, n in enumerate(SIZES)]
        run, ctx, shown, record = self.enforce(bodies)
        n = record["events_fit"]["head_bytes"]
        room = contextbudget.load(self.home)["caps"]["events"] * 3.0 - 2  # the empty threads key
        self.assertLessEqual(contextbudget._events_layer_bytes(ctx, n), room)
        self.assertGreater(contextbudget._events_layer_bytes(ctx, n + 1), room)

    def test_A3_body_next_reads_the_full_original(self):
        bodies = [doc_body(n, "doc%d" % i) for i, n in enumerate(SIZES)]
        run, ctx, shown, record = self.enforce(bodies)
        big = next(e for e in shown["events"] if e["body_len"] == len(bodies[2]))
        text, offset = big["body"], big["body_next"]["body_offset"]
        while offset is not None:
            chunk = self.store.event_get(big["body_next"]["id"], body_offset=offset, body_chars=8000)
            text += chunk["body"]
            offset = chunk["body_next"]
        self.assertEqual(text, bodies[2])


class T2AlreadyFits(Fit):
    def test_inputs_that_fit_at_8k_are_unchanged(self):
        bodies = [doc_body(9000, "one"), "short message"]
        run, ctx, shown, record = self.enforce(bodies)
        expected = [contextbudget._event_head(e, []) for e in ctx["events"]]
        self.assertEqual(shown["events"], expected)
        self.assertEqual(len(shown["events"][0]["body"].encode("utf-8")), contextbudget.EVENT_BODY_BYTES)
        self.assertEqual(record["events_fit"], {"inputs": 2, "cut": 1, "head_bytes": 8192, "at_floor": False})
        self.assertNotIn("overflow_reason", record)


class T3Floor(Fit):
    def test_twelve_large_inputs_at_floor_reason_everywhere(self):
        bodies = [doc_body(SIZES[i % 3], "doc%d" % i) for i in range(12)]
        run, ctx, shown, record = self.enforce(bodies, total=8000)
        self.assertEqual(record["events_fit"], {"inputs": 12, "cut": 12, "head_bytes": 1024, "at_floor": True})
        for event in shown["events"]:
            self.assertLessEqual(len(event["body"].encode("utf-8")), 1024)
            self.assertIn("body_next", event)
        self.assertTrue(record["layered"]["total"]["over"])
        self.assertTrue(record["overflow_reason"].startswith("12 large inputs; heads at floor"))
        self.store.run_context_budget(run["id"], record)
        self.store.run_finish(run["id"], "done")
        status = sharedstatus.build(self.store)["context_budget"]
        self.assertEqual(status["overflow_reason"], record["overflow_reason"])
        self.assertTrue(status["events_fit"]["at_floor"])
        member = {"name": "Vesper", "slug": "vesper",
                  "live": {"service": {"loaded": True, "worker_alive": True, "mismatch": None},
                           "session": {"state": "idle"}},
                  "status": {"context_budget": status}}
        hits = [line for line in lookout.problems([member], []) if line[1].endswith("#context-budget")]
        self.assertEqual(hits, [("Vesper's last session context was over its budget: %s." % record["overflow_reason"],
                                 "/e/vesper#context-budget")])
        report = doctor.diagnose(self.home, launchd=lambda label: (False, None))
        over = [f["detail"] for f in report["findings"] if f["code"] == "context_budget_over"]
        self.assertEqual(len(over), 1)
        self.assertIn("12 large inputs; heads at floor", over[0])
        self.assertNotIn("event-", record["overflow_reason"])  # plain words, no IDs


class T4Multibyte(Fit):
    def test_cut_inside_a_character_stays_valid_utf8(self):
        bodies = ["é" * 9000 + "ä" * 9001, "€" * 7000, "x" + "é" * 12000]
        run, ctx, shown, record = self.enforce(bodies)
        self.assertLess(record["events_fit"]["head_bytes"], 8192)
        for event, body in zip(shown["events"], bodies):
            self.assertTrue(event["body_truncated"])
            event["body"].encode("utf-8")
            self.assertEqual(event["body_next"]["body_offset"], len(event["body"]))
            self.assertTrue(body.startswith(event["body"]))
            rest = self.store.event_get(event["id"], body_offset=event["body_next"]["body_offset"])
            self.assertEqual(event["body"] + rest["body"], body)


class T5Measure(Fit):
    def test_measure_snapshot_unchanged_record_has_fit(self):
        write_config(self.home, {"mode": "measure"})
        bodies = [doc_body(n, "doc%d" % i) for i, n in enumerate(SIZES)]
        run, ctx = self.session([("source-watcher", b) for b in bodies])
        before = json.dumps(ctx, sort_keys=True)
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.assertIs(shown, ctx)
        self.assertEqual(json.dumps(shown, sort_keys=True), before)
        self.assertEqual(record["events_fit"]["cut"], 3)
        self.assertFalse(record["events_fit"]["at_floor"])


class T6ShortBody(Fit):
    def test_5k_body_cut_only_when_needed(self):
        run, ctx, shown, record = self.enforce([doc_body(5000, "alone")])
        self.assertFalse(shown["events"][0].get("body_truncated"))
        self.assertEqual(record["events_fit"]["cut"], 0)
        self.store.run_finish(run["id"], "done")
        bodies = [doc_body(5000, "small")] + [doc_body(SIZES[i % 3], "doc%d" % i) for i in range(4)]
        run, ctx, shown, record = self.enforce(bodies)
        small = next(e for e in shown["events"] if e["body"].startswith("source-root: /docs\nfile: small"))
        self.assertTrue(small.get("body_truncated"))
        self.assertLess(record["events_fit"]["head_bytes"], 5000)


class T7Threads(Fit):
    def test_threads_get_the_leftover(self):
        write_config(self.home, {"mode": "enforce"})
        for i in range(10):
            self.store.feed("codex-manager", "t%02d " % i + "x" * 1500, thread="thread-main")
        drained = self.store.run_begin()
        self.store.run_finish(drained["id"], "drained")
        for i, n in enumerate(SIZES):
            self.store.feed("source-watcher", doc_body(n, "doc%d" % i), thread="thread-main" if i == 0 else None)
        run = self.store.run_begin()
        ctx = self.store.context(run_id=run["id"])
        ctx["events"] = ctx["pending_events"] = run["events"]
        ctx["run"] = run
        self.assertTrue(ctx.get("threads"))
        shown, record = contextbudget.prepare(self.store, ctx, render)
        self.assertEqual(len(shown["events"]), 3)
        self.assertTrue(any(c["continue_with"] == "thread_history" for c in shown["context_budget"]["cuts"]))


class A1Reason(Fit):
    def test_over_total_not_at_floor_names_layers(self):
        self.store.work_put("Big", description="d" * 3000, note="n" * 3000, status="ready")
        for i in range(30):
            self.store.work_put("Work %02d " % i + "t" * 200, description="d" * 500, note="n" * 1000, status="ready")
        run, ctx, shown, record = self.enforce(["short"], total=3000)
        self.assertTrue(record["layered"]["total"]["over"])
        self.assertFalse(record["events_fit"]["at_floor"])
        reason = record["overflow_reason"]
        self.assertNotIn("heads at floor", reason)
        self.assertIn("work", reason)
        self.assertTrue(reason.endswith("over their share") or reason.endswith("over its share"))

    def test_wording(self):
        acc = {"total": {"over": True}, "layers": {"events": {"over": True}, "work": {"over": True},
                                                   "rest": {"over": True}, "memory": {"over": True}}}
        self.assertEqual(contextbudget.overflow_reason(acc, {"at_floor": True, "cut": 12}),
                         "12 large inputs; heads at floor; work, rest over their share")
        self.assertEqual(contextbudget.overflow_reason(acc, {"at_floor": False, "cut": 3}),
                         "work, events, rest over their share")
        one = {"total": {"over": True}, "layers": {"work": {"over": True}}}
        self.assertEqual(contextbudget.overflow_reason(one, {}), "work over its share")
        self.assertEqual(contextbudget.overflow_reason({"total": {"over": True}, "layers": {}}, {}),
                         "no single layer over its share")
        self.assertIsNone(contextbudget.overflow_reason({"total": {"over": False}, "layers": {}}, {}))


if __name__ == "__main__":
    unittest.main()
