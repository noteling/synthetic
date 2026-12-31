"""A Desk group turn doesn't get the text of requests the employee opened elsewhere. Every other session does."""
import json
import sqlite3
import unittest
from uuid import uuid4

from synthetics import (contextbudget, countersign, engine, group_gate as gate, group_turns as turns, groupview, mcp,
                        needs)
from synthetics.brain import BrainResult
from synthetics.promptcontext import render_context
from synthetics.store import Store
from tests.test_group_gate import GateFixture
from unittest.mock import patch

FULL = dict(kind="decide", title="private-title", recommendation="private-recommendation",
            impact="private-impact", done_when="private-done", detail="private-detail")
OWN = dict(kind="decide", title="own-title", recommendation="own-recommendation", impact="own-impact",
           done_when="own-done")


class Requests(GateFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.home = self.root / "1"
        with Store(self.home) as store:
            self.work = store.work_put("Plan", status="waiting", waiting_for="private-wait",
                                       wake_at="2099-01-01T00:00:00Z")["id"]
            with store._tx():
                work = store._get("works", self.work)
                work.update(woken_by_answer=dict(prior_waiting_for="private-prior-answer"),
                            woken_by_ref=dict(prior_waiting_for="private-prior-ref"))
                store._save("works", work, "work.put")
            self.question = store.question_ask("colleague", "private-question", key="q1")["id"]
            self.need = needs.open_need(store, key="n1", **FULL)
            checked = needs.open_need(store, key="n2", **dict(FULL, title="private-checked"))
            store.feed("owner", "ok", reply_to=checked["question_id"], external_id="a1")
            self.checked = checked["id"]
            approval, _ = countersign.ask(store, "click", "click-1", "private-action", {}, "private-approval", "a1")
            with store._tx():
                countersign.save(store, approval, "approval.asked")
            store.run_finish(store.run_begin()["id"], "done")
        self.seen = []

    def session(self, act, answer="ok"):
        """Run one session; act(context, server) is what the employee does in it."""
        test, failed = self, []

        class Brain:
            def run(self, context):
                test.seen.append(context)
                with Store(test.home, run_id=context["run"]["id"]) as store:
                    try:
                        act(context, mcp.Server(store, context["run"]["id"]))
                    except BaseException as exc:  # the engine hides what a group session raised
                        failed.append(exc)
                return BrainResult(answer)
        engine.Engine(self.home, Brain()).run(max_turns=1)
        if failed:
            raise failed[0]
        return self.seen[-1]

    def group(self, act):
        epoch = self.enable()
        with self.open(epoch) as (ledger, _):
            room = ledger.create(self.request)
            ledger.send(room, dict(text="hello", mentions=self.members[:1], request_id=str(uuid4())))
        gate.dispatch(self.root, self.pin)
        turns.schedule(self.root, self.pin)
        self.assertIn("desk_group", self.session(act, '{"reply":"hi"}'))

    def ordinary(self, act):
        with Store(self.home) as store:
            store.feed("owner", "hello", source="desk")
        self.assertNotIn("desk_group", self.session(act))

    def leaks(self, text):
        return sorted({w for w in ("title", "recommendation", "impact", "done", "detail", "checked", "wait",
                                   "prior-answer", "prior-ref", "question", "action", "approval")
                       if "private-" + w in text})

    def prompt(self, run, mode):
        got = []
        with patch.object(contextbudget, "load", return_value=contextbudget.parse(dict(mode=mode))):
            run(lambda context, server: got.append(render_context(context, "")))
        return got[0]

    def test_group_snapshot(self):
        text = self.prompt(self.group, "off")
        self.assertEqual(self.leaks(text), [])
        self.assertIn("left out of a group turn", text)  # so an empty list isn't read as "nothing is open"
        self.assertIn(self.work, text)

    def test_group_snapshot_with_a_budget(self):
        self.assertEqual(self.leaks(self.prompt(self.group, "enforce")), [])

    def test_ordinary_snapshot_is_unchanged(self):
        text = self.prompt(self.ordinary, "off")
        self.assertEqual(self.leaks(text), ["action", "approval", "checked", "detail", "done", "impact",
                                            "prior-answer", "prior-ref", "question", "recommendation", "title", "wait"])
        self.assertNotIn("group turn", text)

    CALLS = {"employee_context": ("employee_context", {}), "need_list": ("need_list", {"status": "all"}),
             "docket": ("docket", {}), "work_list": ("work_list", {}), "outbox_list": ("outbox_list", {})}

    def leaking(self, server):
        calls = dict(self.CALLS, work_get=("work_get", {"id": self.work}),
                     work_put=("work_put", {"id": self.work, "note": "seen"}),
                     question_close=("question_close", {"question_id": self.question, "reason": "obsolete"}),
                     need_close=("need_close", {"need_id": self.checked, "outcome": "withdrawn", "reason": "x"}))
        out = {}
        for name, (tool, args) in calls.items():
            if self.leaks(json.dumps(server.call(tool, args))):
                out[name] = True
        try:  # a refusal quotes the need too
            server.call("need_close", {"need_id": self.need["id"], "outcome": "met", "reason": "x"})
        except ValueError as exc:
            if self.leaks(str(exc)):
                out["need_close refusal"] = True
        return sorted(out)

    def test_group_tools(self):
        found = []
        self.group(lambda context, server: found.append(self.leaking(server)))
        self.assertEqual(found, [[]])

    def test_ordinary_tools_are_unchanged(self):
        found = []
        self.ordinary(lambda context, server: found.append(self.leaking(server)))
        self.assertEqual(found, [sorted(list(self.CALLS) + ["work_get", "work_put", "question_close", "need_close",
                                                            "need_close refusal"])])

    def test_group_turn_still_reads_what_it_asked_itself(self):
        def act(context, server):
            need = server.call("need_open", dict(OWN, key="own-n"))
            self.assertEqual(need["title"], "own-title")
            server.call("question_ask", dict(to="colleague", body="own-question", key="own-q"))
            for name, args in (("need_list", {}), ("docket", {}), ("outbox_list", {})):
                self.assertIn("own-title", json.dumps(server.call(name, args)), name)
            self.assertIn("own-question", json.dumps(server.call("outbox_list", {})))
            work = server.call("work_put", {"title": "New", "status": "waiting", "waiting_for": "own-wait",
                                            "wake_at": "2099-01-01T00:00:00Z"})
            self.assertEqual(work["waiting_for"], "own-wait")
            listed = {n["id"]: n for n in server.call("need_list", {})["needs"]}
            self.assertEqual(listed[self.need["id"]]["state"], "with_human")  # it still sees that one is open
        self.group(act)

    def test_an_old_need_asked_again_in_the_group_stays_private(self):
        def act(context, server):
            result = server.call("need_ask_again", {"need_id": self.checked, "note": "still open", "key": "again"})
            for value in (result, server.call("need_list", {}), server.call("docket", {}),
                          server.call("outbox_list", {})):
                self.assertEqual(self.leaks(json.dumps(value)), [])
        self.group(act)

    def broken(self, *args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    def test_no_session_reads_its_run_again_after_a_tool_worked(self):
        def act(context, server):
            # The receipt has its own, older read of the run; this is about the group check.
            with patch.object(server.store, "run_get", self.broken), patch.object(server, "receipt"):
                for name, args in (("need_list", {}), ("docket", {}), ("work_list", {}), ("outbox_list", {}),
                                   ("work_get", {"id": self.work}), ("work_put", {"id": self.work, "note": "seen"}),
                                   ("question_ask", dict(to="colleague", body="own-question", key="own-q"))):
                    try:
                        server.call(name, args)
                    except sqlite3.OperationalError:
                        failed.append(name)
        for session in (self.ordinary, self.group):
            with self.subTest(session.__name__):
                failed = []
                session(act)
                self.assertEqual(failed, [])

    def test_a_failed_check_in_a_group_hides_the_text_and_keeps_the_result(self):
        def act(context, server):
            store, real = server.store, {}

            def then_broken(name):
                def method(*args, **kwargs):
                    value = real[name](*args, **kwargs)
                    store._find = self.broken  # from here on only the group check reads
                    return value
                return method
            for name, tool in (("docket", "docket"), ("outbox_list", "outbox_list")):
                real[name] = getattr(store, name)
                with patch.object(store, name, then_broken(name)):
                    try:
                        value = server.call(tool, {})
                    finally:
                        store.__dict__.pop("_find", None)
                self.assertEqual(self.leaks(json.dumps(value)), [], name)
                self.assertIn(groupview.TEXT, json.dumps(value), name)  # still listed, only without its text
            with patch.object(needs, "get", self.broken):
                with self.assertRaises(ValueError) as refused:
                    server.call("need_close", {"need_id": self.need["id"], "outcome": "met", "reason": "x"})
            self.assertEqual(self.leaks(str(refused.exception)), [])
        self.group(act)

    def test_a_group_session_whose_first_read_failed_is_still_a_group_session(self):
        def act(context, server):
            store = server.store
            with patch.object(store, "run_get", self.broken):
                late = mcp.Server(store, context["run"]["id"])
                with self.assertRaises(sqlite3.OperationalError):  # before the tool did anything
                    late.call("question_ask", dict(to="colleague", body="own-question", key="own-q"))
            self.assertEqual([q for q in store.question_list("open") if q["body"] == "own-question"], [])
            self.assertEqual(self.leaking(late), [])
        self.group(act)

    def test_the_stand_in_never_replaces_what_a_work_waits_for(self):
        def act(context, server):
            shown = server.call("work_get", {"id": self.work})["waiting_for"]
            for text in (shown, "still: %s, and more" % shown):
                with self.assertRaisesRegex(ValueError, "Leave waiting_for out"):
                    server.call("work_put", {"id": self.work, "note": "lost", "waiting_for": text})
            server.call("work_put", {"id": self.work, "note": "kept"})
        self.group(act)
        with Store(self.home) as store:
            work = store.work_get(self.work)
            self.assertEqual((work["waiting_for"], work["note"]), ("private-wait", "kept"))
            self.assertEqual(store.work_put(id=self.work, waiting_for="new-wait")["waiting_for"], "new-wait")

    def test_the_stored_records_and_the_next_session_keep_everything(self):
        self.group(lambda context, server: self.leaking(server))
        with Store(self.home) as store:
            self.assertEqual(needs.get(store, self.need["id"])["title"], "private-title")
            self.assertEqual(store.work_get(self.work)["waiting_for"], "private-wait")
        self.assertIn("title", self.leaks(self.prompt(self.ordinary, "off")))


if __name__ == "__main__":
    unittest.main()
