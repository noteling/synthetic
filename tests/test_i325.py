"""Timeout with recorded tool use: real temp-home transitions, no real brain."""
import unittest
from unittest.mock import patch

from synthetics import ledgerline
from synthetics.brain import BrainError
from synthetics.engine import Engine, failure_streak
from synthetics.lantern import failure_class
from synthetics.store import Store
from tests.test_rtn_p1r1 import Base


class CutTests(Base):
    def record(self, rid, kind="tool_use"):
        path = self.home / "runs" / (rid + ".stream.jsonl")
        path.parent.mkdir(exist_ok=True)
        writer = ledgerline.StreamReducer(path)
        try:
            writer.write(dict(kind=kind, tool_use_id="t"))
            self.assertEqual(writer.seq, 1)
        finally:
            writer.close()
        return path

    def test_cut_is_neutral(self):
        bad = [dict(id=str(i), status="failed", failure_kind="timeout") for i in range(3)]
        cut = dict(id="cut", status="failed", failure_kind="cut")
        self.assertIsNone(failure_streak([cut] * 3))
        self.assertIsNone(failure_streak(bad[:2] + [cut]))
        self.assertEqual(failure_streak([cut, bad[0], cut] + bad[1:]), "0")

    def test_only_valid_tool_chain_on_timeout(self):
        with Store(self.home) as s:
            for mode in ["absent", "displayed", "broken", "error", "timeout", "slept"]:
                rid = s.run_begin()["id"]
                if mode != "absent":
                    path = self.record(rid, "displayed" if mode == "displayed" else "tool_use")
                    if mode == "broken":
                        with path.open("ab") as f:
                            f.write(b'{}\n')
                kind = None if mode == "error" else "slept" if mode == "slept" else "timeout"
                row = s.run_fail(rid, "timeout", failure_kind=kind)
                self.assertEqual(row["status"], "failed")
                self.assertEqual(row.get("failure_kind"), "cut" if mode == "timeout" else kind)
                if mode == "slept":
                    self.assertEqual(failure_class(row["status"], None, row["failure_kind"]), "host_slept")

    def test_routine_retry_and_notice_once(self):
        wid = self.seed(wake_in=-1)
        class Busy:
            def run(_, context):
                self.record(context["run"]["id"])
                raise BrainError("deadline", failure_kind="timeout")
        with patch.object(Store, "routine_route", return_value=dict(resolved=True, report_to="manager")):
            for i in range(7):
                with self.assertRaises(BrainError):
                    Engine(self.home, Busy()).run()
                with Store(self.home) as s:
                    self.assertFalse(s.work_get(wid)["routine"]["quarantine"])
                    self.assertEqual(s.run_list(1)[0]["failure_kind"], "cut")
                    notices = [m for m in s.outbox_list() if m.get("work_id") == wid]
                    self.assertEqual(len(notices), int(i >= 5))
                    if notices:
                        self.assertEqual(notices[0]["to"], "manager")

    def test_codex_real_tool_not_todo(self):
        import json
        from synthetics.codexevents import CodexReducer
        with Store(self.home) as s:
            for item, expected in [("todo_list", "timeout"), ("command_execution", "cut"), ("mcp_tool_call", "cut")]:
                rid = s.run_begin(executor="codex")["id"]
                path = self.home / "runs" / (rid + ".stream.jsonl")
                path.parent.mkdir(exist_ok=True)
                writer = CodexReducer(path)
                writer.feed(json.dumps(dict(type="item.started", item=dict(type=item))))
                writer.finish()
                self.assertEqual(s.run_fail(rid, "deadline", failure_kind="timeout")["failure_kind"], expected)

    def test_serve_counts_real_failures_across_cuts(self):
        from synthetics.engine import WorkerStopped
        from unittest.mock import Mock
        with Store(self.home) as s:
            s.feed("david", "test")
        calls = []
        class Mixed:
            def run(_, context):
                calls.append(context["run"]["id"])
                if len(calls) in (2, 3, 4):
                    self.record(calls[-1])
                raise BrainError("deadline", failure_kind="timeout")
        stop = Mock()
        stop.is_set.side_effect = lambda: len(calls) >= 7
        with self.assertRaises(WorkerStopped):
            Engine(self.home, Mixed()).serve(stop=stop)
        self.assertEqual(len(calls), 6)
        self.assertEqual(stop.wait.call_count, 5)

    def test_no_tool_timeout_quarantines(self):
        wid = self.seed(wake_in=-1)
        class Silent:
            def run(_, context):
                raise BrainError("deadline", failure_kind="timeout")
        with self.assertRaises(BrainError):
            Engine(self.home, Silent()).run()
        self.assertTrue(self.work(wid)["routine"]["quarantine"])

    def test_local_window_log_and_lantern(self):
        import json
        from synthetics import lantern
        events = []
        with Store(self.home) as s:
            s.feed("david", "test")
            for i in range(20):
                rid = s.run_begin()["id"]
                if i in (0, 1):
                    self.record(rid)
                s.run_fail(rid, "deadline", failure_kind="timeout")
        class Busy:
            def run(_, context):
                self.record(context["run"]["id"])
                raise BrainError("deadline", failure_kind="timeout")
        with self.assertRaises(BrainError):
            Engine(self.home, Busy(), on_update=events.append).run()
        self.assertEqual(events[-1]["cut_while_working"], 2)
        status = json.loads((self.home / "shared" / "status.json").read_text())
        self.assertEqual(status["session"]["cut_while_working"], 2)
        self.assertEqual(len(status["runs"]), 10)
        cfg = {"homes": {"emp": {"home": str(self.home)}}}
        with patch.object(lantern, "load_config", return_value=cfg), patch.object(lantern, "is_temp_path", return_value=True):
            self.assertEqual(lantern.status(self.home)["homes"]["emp"]["cut_while_working"], 2)

    def test_wire_unchanged(self):
        from synthetics import lantern
        self.assertEqual(lantern.failure_class("failed", None, "cut"), "timeout")

    def test_notice_resets_after_intervening_run(self):
        wid = self.seed(wake_in=-1)
        class Busy:
            def run(_, context):
                self.record(context["run"]["id"])
                raise BrainError("deadline", failure_kind="timeout")
        with patch.object(Store, "routine_route", return_value=dict(resolved=False, reason="no manager")):
            for i in range(11):
                if i == 5:
                    with Store(self.home) as s:
                        s.run_fail(s.run_begin()["id"], "other", yielded="meeting")
                with self.assertRaises(BrainError):
                    Engine(self.home, Busy()).run()
                with Store(self.home) as s:
                    notice = s.run_list(1)[0].get("cut_notice")
                    self.assertEqual(bool(notice), i == 10)
                    if notice:
                        self.assertFalse(notice["sent"])
                        self.assertEqual(notice["reason"], "no manager")
