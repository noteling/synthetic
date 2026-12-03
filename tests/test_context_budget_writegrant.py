"""#164 follow-up (Codex GO event-62d9a09b, P0 r0 reviews/i164/digest-rest/P0.md): a home always gets the digest
of every project it holds an enforced, explicit write grant on (D1, Q2: max 3 by newest activity + one cuts entry);
routines_due is its own `routines` layer (cap 4000), rest 1500 -> 4000 (D2), total 24000 -> 28000 (Q1)."""
import json
import tempfile
import unittest
from pathlib import Path

from synthetics import contextbudget
from synthetics.projects import ProjectStore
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
        self.me = self.store.identity()["id"]

    def ps(self, name):
        return ProjectStore(self.home.parent / "projects" / name / "memory.sqlite3", name)

    def lesson(self, name, text, at=None):
        with self.ps(name) as ps:
            ps.append([{"kind": "lesson", "body": {"statement": text, "applies_when": "always",
                                                   "uncertainty": "low"}}], author="operator", operator=True)
            if at is not None:  # pin the project's newest activity for ordering tests
                ps.db.execute("UPDATE entries SET at=? WHERE seq=(SELECT MAX(seq) FROM entries)", (at,))
                ps.db.commit()

    def grant(self, name, mode, who=None):
        with self.ps(name) as ps:
            ps.grant(who or self.me, mode, by="operator")

    def clock_session(self):
        """A session with no input events, no published work and no bindings (a plain clock wake)."""
        run = self.store.run_begin()
        ctx = self.store.context(run_id=run["id"])
        ctx["events"] = ctx["pending_events"] = []
        ctx["run"] = run
        return ctx

    def tagged_session(self, projects):
        """One input per (project, created_at), each tagged with that project."""
        self.store.feed("codex-manager", "hello")
        run = self.store.run_begin()
        ctx = self.store.context(run_id=run["id"])
        base = run["events"][0]
        ctx["events"] = ctx["pending_events"] = [
            dict(base, id="event-%d" % i, created_at=at, project_ref={"id": name})
            for i, (name, at) in enumerate(projects)]
        ctx["run"] = run
        return ctx


class WriteGrantDigest(Base):
    def test_1_clock_session_gets_write_grant_project_digest(self):
        self.grant("synth", "write")
        self.lesson("synth", "SYNTH-MARKER lesson")
        write_config(self.home, {"mode": "enforce"})
        shown, _ = contextbudget.prepare(self.store, self.clock_session(), render)
        self.assertEqual([p["project"] for p in shown["project_knowledge"]], ["synth"])
        self.assertIn("SYNTH-MARKER", json.dumps(shown["project_knowledge"]))

    def test_2_read_and_post_grants_do_not_count(self):
        self.grant("reader", "read")
        self.grant("poster", "post")
        self.lesson("reader", "READ-MARKER")
        self.lesson("poster", "POST-MARKER")
        ctx = self.clock_session()
        self.assertEqual(contextbudget.relevant_projects(self.store, ctx, self.me), [])
        write_config(self.home, {"mode": "enforce"})
        shown, _ = contextbudget.prepare(self.store, ctx, render)
        self.assertEqual(shown["project_knowledge"], [])

    def test_3_unenforced_project_only_when_tagged(self):
        self.lesson("open", "OPEN-MARKER")  # no grants: not enforced, everyone may read
        with self.ps("open") as ps:
            self.assertFalse(ps.grants_enforced())
            ps.db.execute("INSERT INTO grants(employee,mode,granted_by,at) VALUES (?,?,?,?)",
                          (self.me, "write", "operator", "2026-12-03T00:00:00Z"))
            ps.db.commit()
            self.assertFalse(ps.grants_enforced())
        ctx = self.clock_session()
        self.assertEqual(contextbudget.relevant_projects(self.store, ctx, self.me), [])
        ctx["events"] = [{"id": "event-t", "created_at": "2026-12-03T01:00:00Z", "project_ref": {"id": "open"}}]
        self.assertEqual(contextbudget.relevant_projects(self.store, ctx, self.me), ["open"])

    def test_4_write_projects_first_then_newest_tagged(self):
        self.grant("w", "write")
        self.lesson("w", "W", at="2026-11-01T00:00:00Z")  # older than every tagged event
        for name in ("t1", "t2", "t3"):
            self.grant(name, "read")
            self.lesson(name, name)
        ctx = self.tagged_session([("t1", "2026-12-01T00:00:00Z"), ("t2", "2026-12-02T00:00:00Z"),
                                   ("t3", "2026-12-03T00:00:00Z")])
        self.assertEqual(contextbudget.relevant_projects(self.store, ctx, self.me), ["w", "t3", "t2"])

    def test_5_more_than_three_write_grants_newest_three_and_a_cut(self):
        for i, name in enumerate(("wa", "wb", "wc", "wd")):
            self.grant(name, "write")
            self.lesson(name, name.upper() + "-MARKER", at="2026-12-0%dT00:00:00Z" % (i + 1))
        ctx = self.clock_session()
        self.assertEqual(contextbudget.relevant_projects(self.store, ctx, self.me), ["wd", "wc", "wb"])
        write_config(self.home, {"mode": "enforce"})
        shown, _ = contextbudget.prepare(self.store, ctx, render)
        self.assertEqual([p["project"] for p in shown["project_knowledge"]], ["wd", "wc", "wb"])
        cuts = [c for c in shown["context_budget"]["cuts"] if c["field"] == "project_knowledge"]
        self.assertEqual(len(cuts), 1, cuts)
        self.assertIn("wa", cuts[0]["what"])
        self.assertEqual(cuts[0]["continue_with"], "project_memory_search")
        self.assertIn({"project": "wa", "query": ""}, cuts[0]["args"])

    def test_5b_a_tagged_write_project_counts_its_tag_activity(self):
        for i, name in enumerate(("wa", "wb", "wc", "wd")):
            self.grant(name, "write")
            self.lesson(name, name, at="2026-12-0%dT00:00:00Z" % (i + 1))
        ctx = self.tagged_session([("wa", "2026-12-09T00:00:00Z")])
        self.assertEqual(contextbudget.relevant_projects(self.store, ctx, self.me), ["wa", "wd", "wc"])

    def test_6_three_projects_stay_within_the_project_cap(self):
        for name in ("pa", "pb", "pc"):
            self.grant(name, "write")
            for i in range(80):
                self.lesson(name, "%s lesson %03d " % (name, i) + "words " * 30)
        write_config(self.home, {"mode": "enforce"})
        shown, record = contextbudget.prepare(self.store, self.clock_session(), render)
        self.assertEqual(len(shown["project_knowledge"]), 3)
        self.assertTrue(all(p["lines"] and p["more"] for p in shown["project_knowledge"]))
        layer = record["layered"]["layers"]["project"]
        self.assertLessEqual(layer["est_tokens"], layer["cap"])
        self.assertFalse(layer["over"])


class RoutinesLayer(Base):
    def snapshot(self, routines_tokens, static_tokens):
        ctx = self.clock_session()
        r = 3.0
        ctx["routines_due"] = [{"kind": "dream", "guidance": "g" * int(routines_tokens * r - 200)}]
        ctx["entities"] = [{"id": "x", "description": "e" * int(static_tokens * r - 200)}]
        return ctx

    def test_7_routines_due_is_its_own_layer_and_defaults(self):
        config = contextbudget.parse(None)
        self.assertEqual(config["caps"]["routines"], 4000)
        self.assertEqual(config["caps"]["rest"], 4000)
        ctx = self.snapshot(3767, 3500)
        acc = contextbudget.account(ctx, config)
        layers = acc["layers"]
        self.assertIn("routines", layers)
        self.assertGreater(layers["routines"]["est_tokens"], 3600)
        self.assertLess(layers["rest"]["est_tokens"], 3900)
        self.assertFalse(layers["routines"]["over"])
        self.assertFalse(layers["rest"]["over"])

    def test_8_routines_cap_bounds_like_other_keys(self):
        c = contextbudget.parse({"caps": {"routines": 5}})
        self.assertEqual(c["caps"]["routines"], 4000)
        self.assertEqual(len(c["problems"]), 1)
        self.assertIn("context_budget.caps.routines", c["problems"][0])
        self.assertEqual(contextbudget.parse({"caps": {"routines": 6000}})["caps"]["routines"], 6000)

    def test_9_overflow_reason_names_routines(self):
        acc = {"total": {"over": True}, "layers": {"routines": {"over": True}, "rest": {"over": False}}}
        self.assertEqual(contextbudget.overflow_reason(acc, None), "routines over its share")

    def test_10_default_total_28000(self):
        config = contextbudget.parse(None)
        self.assertEqual(config["total"], 28000)
        acc = contextbudget.account({"x": 1}, config, rendered_bytes=27100 * 3)
        self.assertFalse(acc["total"]["over"])
        acc = contextbudget.account({"x": 1}, config, rendered_bytes=28001 * 3)
        self.assertTrue(acc["total"]["over"])


if __name__ == "__main__":
    unittest.main()
