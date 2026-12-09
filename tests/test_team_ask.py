"""Team ask T1 ("@here"): ledger, member inputs, claim at session start, pass, answer, v1-v3 (Codex GO 12-09)."""
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import asks, projects
from synthetics.mcp import METHODS, MUTATIONS, Server
from synthetics.projects import ProjectError, ProjectStore
from synthetics.store import Store


class TeamAskBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.homes = {}
        for name in ("asker", "b", "c"):
            store = Store(self.root / name)
            store.initialize(name.capitalize(), "maintainer")
            self.homes[name] = store
        self.ids = {n: s.identity()["id"] for n, s in self.homes.items()}
        with self.ps() as ps:
            ps.grant(self.ids["asker"], "post", by="operator")
            ps.grant(self.ids["b"], "read", by="operator")
            ps.grant(self.ids["c"], "write", by="operator")

    def tearDown(self):
        for s in self.homes.values():
            s.close()
        self.tmp.cleanup()

    def ps(self):
        return ProjectStore(self.root / "projects" / "synthetics" / "memory.sqlite3", "synthetics")

    def call(self, home, name, args):
        store = self.homes[home]
        run = store.run_begin(event_ids=[])["id"]
        bound = Store(store.home, run_id=run)
        try:
            return Server(bound, run_id=run).call(name, args)
        finally:
            bound.close()
            store.run_finish(run, "t")

    def ask(self, body="Who knows where the Stand key lives?", **extra):
        work = self.homes["asker"].work_put(title="needs the key", status="ready")
        out = self.call("asker", "team_ask", dict({"project": "synthetics", "body": body, "key": "k-" + body[:8],
                                                   "work_id": work["id"]}, **extra))
        return out, work["id"]

    def member_inputs(self, home):
        return [e for e in self.homes[home].event_pending(limit=100) if asks.team_of(e)]

    def state(self, ask_id):
        with self.ps() as ps:
            return ps.state()["asks"][ask_id]


class LedgerTest(TeamAskBase):
    def test_tools_registered(self):
        for name in ("team_ask", "team_answer", "team_pass", "team_close", "team_asks"):
            self.assertIn(name, METHODS)
        for name in ("team_ask", "team_answer", "team_pass", "team_close"):
            self.assertIn(name, MUTATIONS)
        self.assertNotIn("team_asks", MUTATIONS)

    def test_members_are_every_grant_minus_asker(self):
        out, _ = self.ask()
        self.assertEqual(sorted(out["members"]), sorted([self.ids["b"], self.ids["c"]]))  # u3: read grant counts

    def test_urgent_refused(self):
        with self.assertRaises(Exception) as cm:
            self.ask(level="urgent")
        self.assertIn("urgent_needs_a_person", str(cm.exception))

    def test_ask_needs_post_grant(self):
        with self.ps() as ps:
            with self.assertRaises(ProjectError) as cm:
                ps.append([{"kind": "ask", "body": {"body": "x"}}], author=self.ids["b"])  # read grant only
        self.assertEqual(cm.exception.code, "no_grant")

    def test_non_member_refused(self):
        out, _ = self.ask()
        with self.ps() as ps:
            with self.assertRaises(ProjectError) as cm:
                ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"]}}], author="employee-stranger")
        self.assertEqual(cm.exception.code, "no_grant")
        with self.ps() as ps:
            ps.grant("employee-late", "read", by="operator")  # granted after the ask: not a member of it
            with self.assertRaises(ProjectError) as cm:
                ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"]}}], author="employee-late")
        self.assertEqual(cm.exception.code, "not_member")

    def test_answer_after_answered_refused(self):
        out, _ = self.ask()
        with self.ps() as ps:
            ps.append([{"kind": "ask_answer", "body": {"ask": out["ask"], "body": "in the vault"}}], author=self.ids["b"])
            with self.assertRaises(ProjectError) as cm:
                ps.append([{"kind": "ask_answer", "body": {"ask": out["ask"], "body": "x"}}], author=self.ids["c"])
        self.assertEqual(cm.exception.code, "already_answered")
        self.assertEqual(cm.exception.detail["by"], self.ids["b"])

    def test_v1_passed_home_cannot_claim_again(self):
        out, _ = self.ask()
        with self.ps() as ps:
            ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"]}}], author=self.ids["b"])
            ps.append([{"kind": "ask_pass", "body": {"ask": out["ask"], "reason": "no idea"}}], author=self.ids["b"])
            with self.assertRaises(ProjectError) as cm:
                ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"]}}], author=self.ids["b"])
        self.assertEqual(cm.exception.code, "already_passed")
        self.assertEqual(self.state(out["ask"])["state"], "open")  # c hasn't passed: still open for c

    def test_ledger_entries_not_retractable(self):
        out, _ = self.ask()
        with self.ps() as ps:
            with self.assertRaises(ProjectError) as cm:
                ps.append([{"kind": "retract", "body": {"target": out["ask"], "reason": "x"}}],
                          author=self.ids["c"])  # c holds write: only the ledger rule refuses
        self.assertEqual(cm.exception.code, "ledger_only")

    def test_ask_kinds_not_in_project_memory_append(self):
        out, _ = self.ask()
        with self.assertRaises(Exception):
            self.call("b", "project_memory_append", {"project": "synthetics", "key": "x", "entries": [
                {"kind": "ask_answer", "body": {"ask": out["ask"], "body": "sneak"}}]})
        self.assertEqual(self.state(out["ask"])["state"], "open")

    def test_two_home_race_one_winner(self):
        out, _ = self.ask()
        barrier = threading.Barrier(2)
        results = {}

        def claim(who):
            with self.ps() as ps:
                def guard(db):
                    try:
                        barrier.wait(timeout=0.5)
                    except threading.BrokenBarrierError:
                        pass
                try:
                    ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"]}}], author=self.ids[who], guard=guard)
                    results[who] = "won"
                except ProjectError as exc:
                    results[who] = exc.code
        threads = [threading.Thread(target=claim, args=(w,)) for w in ("b", "c")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results.values()), ["held", "won"])
        winner = next(w for w, r in results.items() if r == "won")
        self.assertEqual(self.state(out["ask"])["holder"], self.ids[winner])

    def test_lease_backstop_with_fake_clock(self):
        out, _ = self.ask()
        with self.ps() as ps:
            ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"]}}], author=self.ids["b"])
            with self.assertRaises(ProjectError):
                ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"]}}], author=self.ids["c"])
            later = (datetime.now(timezone.utc) + timedelta(seconds=projects.ASK_LEASE_SECONDS + 5))
            with mock.patch.object(projects, "_now", return_value=later.strftime("%Y-%m-%dT%H:%M:%S.%fZ")):
                ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"]}}], author=self.ids["c"])
        self.assertEqual(self.state(out["ask"])["holder"], self.ids["c"])

    def test_redaction_hides_ask_from_team_asks(self):
        out, _ = self.ask(body="secret path is /x/y")
        with self.ps() as ps:
            ps.append([{"kind": "redact", "body": {"target": out["ask"]}}], author="operator", operator=True)
            raw = ps.db.execute("SELECT body FROM entries WHERE id=?", (out["ask"],)).fetchone()[0]
        self.assertNotIn("secret", raw)
        listed = self.call("asker", "team_asks", {"project": "synthetics"})
        self.assertEqual(listed["asks"], [])
        asks.scan(self.homes["b"])
        self.assertEqual(self.member_inputs("b"), [])


class EngineFlowTest(TeamAskBase):
    def test_answered_consumes_other_inputs_without_a_run(self):
        out, work_id = self.ask()
        for h in ("b", "c"):
            asks.scan(self.homes[h])
            self.assertEqual(len(self.member_inputs(h)), 1)
            self.assertEqual(self.homes[h].event_waking(limit=5), [])  # held until claimed
        self.assertEqual(asks.claim(self.homes["b"]), [("synthetics", out["ask"])])
        self.assertEqual(asks.claim(self.homes["c"]), [])  # b holds a live claim: c stays held, no session
        self.assertEqual(len(self.homes["b"].event_waking(limit=5)), 1)
        self.assertEqual(self.homes["c"].event_waking(limit=5), [])
        pending = self.member_inputs("b")[0]["id"]
        run = self.homes["b"].run_begin()
        self.assertIn(pending, run["event_ids"])
        bound = Store(self.homes["b"].home, run_id=run["id"])
        Server(bound, run_id=run["id"]).call("team_answer", {"project": "synthetics", "ask": out["ask"],
                                                             "body": "In the vault.", "key": "a1"})
        bound.close()
        self.homes["b"].run_finish(run["id"], "answered")
        self.assertEqual(self.state(out["ask"])["state"], "answered")
        runs_before = len(self.homes["c"]._all("runs"))
        asks.settle(self.homes["c"])
        self.assertEqual(self.member_inputs("c"), [])
        self.assertEqual(len(self.homes["c"]._all("runs")), runs_before)
        asks.scan(self.homes["asker"])
        work = self.homes["asker"]._get("works", work_id)
        self.assertEqual(work["status"], "ready")
        q = self.homes["asker"]._get("questions", out["question_id"])
        self.assertEqual(q["status"], "answered")
        answer = self.homes["asker"]._get("events", q["answer_event_id"])
        self.assertIn("In the vault.", answer["body"])
        self.assertEqual(answer["level"], "urgent")

    def test_session_end_without_answer_passes(self):
        out, _ = self.ask()
        asks.scan(self.homes["b"])
        asks.claim(self.homes["b"])
        run = self.homes["b"].run_begin()
        self.homes["b"].run_finish(run["id"], "no answer")
        ask = self.state(out["ask"])
        self.assertEqual(ask["state"], "open")
        self.assertEqual([(p["by"], p["reason"]) for p in ask["passes"]], [(self.ids["b"], asks.SESSION_ENDED)])

    def test_failed_session_passes_but_yielded_releases(self):
        out, _ = self.ask()
        asks.scan(self.homes["b"])
        asks.claim(self.homes["b"])
        run = self.homes["b"].run_begin()
        self.homes["b"].run_fail(run["id"], "boom", yielded="meeting-1")
        ask = self.state(out["ask"])
        self.assertEqual((ask["state"], ask["passes"]), ("open", []))  # model never ran: not a pass
        asks.claim(self.homes["b"])
        run = self.homes["b"].run_begin()
        self.homes["b"].run_fail(run["id"], "crash")
        self.assertEqual([p["by"] for p in self.state(out["ask"])["passes"]], [self.ids["b"]])

    def test_held_input_admitted_after_pass_v2_reasons(self):
        out, _ = self.ask()
        for h in ("b", "c"):
            asks.scan(self.homes[h])
        asks.claim(self.homes["b"])
        self.call_pass("b", out["ask"], "I only know Noteling keys")
        self.assertEqual(self.member_inputs("b"), [])  # passed: settled, never asked again (v1)
        self.assertEqual(asks.claim(self.homes["c"]), [("synthetics", out["ask"])])
        lines = asks.snapshot_lines(self.homes["c"])
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["passed"], ["%s: I only know Noteling keys" % self.ids["b"]])
        ctx = self.homes["c"].context()
        self.assertEqual(ctx["team_asks_held"][0]["ask"], out["ask"])

    def call_pass(self, home, ask_id, reason):
        store = self.homes[home]
        run = store.run_begin()
        bound = Store(store.home, run_id=run["id"])
        Server(bound, run_id=run["id"]).call("team_pass", {"project": "synthetics", "ask": ask_id, "reason": reason,
                                                           "key": "p-" + home})
        bound.close()
        store.run_finish(run["id"], "passed")
        asks.settle(store)

    def test_v1_all_passed_closes_and_asker_gets_nobody(self):
        out, work_id = self.ask()
        for h in ("b", "c"):
            asks.scan(self.homes[h])
            asks.claim(self.homes[h])
            self.call_pass(h, out["ask"], "no idea (%s)" % h)
        with self.ps() as ps:
            with self.assertRaises(ProjectError) as cm:
                ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"]}}], author=self.ids["b"])
        self.assertEqual(cm.exception.code, "ask_final")
        ask = self.state(out["ask"])
        self.assertEqual((ask["state"], ask["closed"]["reason"]), ("closed", "nobody_could_answer"))
        asks.scan(self.homes["asker"])
        self.assertEqual(self.homes["asker"]._get("works", work_id)["status"], "ready")
        q = self.homes["asker"]._get("questions", out["question_id"])
        self.assertEqual((q["status"], q["team_outcome"]), ("answered", "nobody"))
        self.assertIn("Nobody could answer", self.homes["asker"]._get("events", q["answer_event_id"])["body"])

    def test_v3_holder_and_passes_on_question_without_wake(self):
        out, work_id = self.ask()
        asks.scan(self.homes["b"])
        asks.claim(self.homes["b"])
        before = len(self.homes["asker"].event_pending(limit=100))
        asks.scan(self.homes["asker"])
        q = self.homes["asker"]._get("questions", out["question_id"])
        self.assertEqual(q["hop_person"], "%s (0 passed)" % self.ids["b"])
        self.assertEqual(self.homes["asker"].hop_label(q), "with-%s (0 passed)" % self.ids["b"])
        from synthetics import sharedstatus
        shown = [q for q in sharedstatus.build(self.homes["asker"])["questions_open"] if q["id"] == out["question_id"]]
        self.assertEqual(shown[0]["hop"], "with-%s (0 passed)" % self.ids["b"])  # Lookout's open-questions list
        self.assertEqual(len(self.homes["asker"].event_pending(limit=100)), before)  # status only: no input
        self.assertEqual(self.homes["asker"]._get("works", work_id)["status"], "waiting")

    def test_background_ask_never_claims_before_4h(self):
        out, _ = self.ask(level="background")
        asks.scan(self.homes["b"])
        self.assertEqual(self.member_inputs("b")[0]["level"], "background")
        self.assertEqual(asks.claim(self.homes["b"]), [])
        self.assertEqual(self.state(out["ask"])["state"], "open")

    def test_team_close_withdraws(self):
        out, work_id = self.ask()
        self.call("asker", "team_close", {"project": "synthetics", "ask": out["ask"], "reason": "found it",
                                          "key": "c1"})
        q = self.homes["asker"]._get("questions", out["question_id"])
        self.assertEqual(q["status"], "withdrawn")
        asks.scan(self.homes["b"])
        self.assertEqual(self.member_inputs("b"), [])

    def test_team_asks_search(self):
        out, _ = self.ask(body="Where is the relay token file?")
        with self.ps() as ps:
            ps.append([{"kind": "ask_answer", "body": {"ask": out["ask"], "body": "reviews/relay-corp/probe"}}],
                      author=self.ids["c"])
        hit = self.call("b", "team_asks", {"project": "synthetics", "query": "relay-corp token"})
        self.assertEqual([a["id"] for a in hit["asks"]], [out["ask"]])
        self.assertEqual(hit["asks"][0]["answer"]["by"], self.ids["c"])
        miss = self.call("b", "team_asks", {"project": "synthetics", "state": "open"})
        self.assertEqual(miss["asks"], [])


if __name__ == "__main__":
    unittest.main()


class EngineStepTest(TeamAskBase):
    """The real idle step: claim before the start gate, one session for the holder, none for the other member."""

    def brain(self, action):
        from types import SimpleNamespace

        class Brain:
            def __init__(self):
                self.contexts = []

            def run(self, context):
                self.contexts.append(context)
                action(context)
                return SimpleNamespace(summary="ok", cost=None)
        return Brain()

    def test_only_holder_runs_and_answer_wakes_asker(self):
        from synthetics.engine import Engine
        out, work_id = self.ask()

        def answer(context):
            bound = Store(self.homes["b"].home, run_id=context["run"]["id"])
            Server(bound, run_id=context["run"]["id"]).call(
                "team_answer", {"project": "synthetics", "ask": out["ask"], "body": "In the vault.", "key": "e1"})
            bound.close()
        b = self.brain(answer)
        self.assertEqual(len(Engine(self.homes["b"].home, b).run()), 1)
        ctx = b.contexts[0]
        self.assertTrue(any(asks.team_of(e) for e in ctx["events"]))
        self.assertEqual(ctx["team_asks_held"][0]["ask"], out["ask"])
        c = self.brain(lambda context: self.fail("c must not run"))
        self.assertEqual(Engine(self.homes["c"].home, c).run(), [])
        self.assertEqual(self.member_inputs("c"), [])
        seen = []
        a = self.brain(lambda context: seen.append(context))
        self.assertEqual(len(Engine(self.homes["asker"].home, a).run()), 1)
        self.assertTrue(any("In the vault." in e["body"] for e in seen[0]["events"]))
        self.assertEqual(self.homes["asker"]._get("works", work_id)["status"], "ready")

    def test_holder_session_without_answer_hands_over(self):
        from synthetics.engine import Engine
        out, _ = self.ask()
        self.assertEqual(len(Engine(self.homes["b"].home, self.brain(lambda c: None)).run()), 1)
        self.assertEqual(self.state(out["ask"])["passes"][0]["reason"], asks.SESSION_ENDED)
        c = self.brain(lambda context: None)
        self.assertEqual(len(Engine(self.homes["c"].home, c).run()), 1)
        self.assertEqual(c.contexts[0]["team_asks_held"][0]["passed"], ["%s: %s" % (self.ids["b"], asks.SESSION_ENDED)])
        self.assertEqual(self.state(out["ask"])["state"], "closed")  # v1: both passed
        b2 = self.brain(lambda context: self.fail("b passed: never asked again"))
        self.assertEqual(Engine(self.homes["b"].home, b2).run(), [])
