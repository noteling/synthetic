"""#132: the Floor side of stand#9. An ask may carry `purpose` (journaled); after this meeting's purpose-"sheet" ask was
answered, the employee may withdraw its own sheet once with floor_sheet_withdraw, and attach emits one
sheet_withdrawn line before that turn's answer (or within the watcher poll). An old Stand (no purpose) never sees the
line or an offer. Temp homes, fake sessions; no model."""

import io
import json
import os
import random
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synthetics import floor, floormeeting, floortools
from synthetics import floorjournal as fj
from synthetics.floormeeting import LineError, Meeting
from synthetics.floorsession import MEETING_BLOCK, SHEET_LINE, journal_tail, turn_text
from synthetics.store import SESSION_ENV, Store

KEY = b"s" * 32
OLD_TURN = "Meeting ask %s (rev %s). Answer it; use ask id %s with floor_commit if you promise anything.\n\n%s"
WIRE = {"meeting": "m1", "type": "sheet_withdrawn", "v": 1}


ANSWERS_WAIT = 5.0  # 09c: cap on waiting for the SLOW answers before `end` (seconds); a miss fails, never hangs


class Fake:
    def __init__(self):
        self.turns = []

    def submit(self, turn):
        self.turns.append(turn)

    def cancel(self, ask_id):
        pass


class MeetingLevelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.s = Fake()
        self.m = self.meeting("full")

    def meeting(self, mode, mid="m1"):
        m = Meeting(self.home, mid, self.s, text_mode=mode)
        m.begin(started_by="david")
        return m

    def ask(self, i, purpose=None, m=None, q="When did M2 ship?"):
        line = {"type": "ask", "id": "a%d" % i, "rev": i, "question": q}
        if purpose is not None:
            line["purpose"] = purpose
        (m or self.m).handle(line)
        return self.s.turns[-1]

    def sheet(self, m=None):
        m = m or self.m
        self.ask(0, "sheet", m=m, q="Write your sheet")
        return m.finish("a0", "M2 shipped Nov 26.")

    def lines(self, mid="m1"):
        return fj.lines(self.home, mid)

    def withdraw(self, reason="the room says M2 slipped", mid="m1", text_mode="full"):
        return floortools.call(self.home, mid, "floor_sheet_withdraw", {"reason": reason}, text_mode=text_mode)

    def test_01_purpose_journaled_only_when_sent_and_checked(self):
        self.ask(1, "sheet")
        self.ask(2)
        asks = [l for l in self.lines() if l["op"] == "ask"]
        self.assertEqual(asks[0]["purpose"], "sheet")
        self.assertNotIn("purpose", asks[1])
        for bad in (7, "", "   ", "x" * 33, None, ["sheet"]):
            with self.assertRaises(LineError) as cm:
                self.m.handle({"type": "ask", "id": "b%r" % (bad,), "rev": 1, "question": "q", "purpose": bad})
            self.assertEqual(cm.exception.code, "bad_line")
        self.m.handle({"type": "ask", "id": "c1", "rev": 1, "question": "q", "purpose": "x" * 32})
        self.assertEqual(self.lines()[-1]["purpose"], "x" * 32)

    def assertRefused(self, mid="m1"):
        before = len(self.lines(mid))
        with self.assertRaises(LineError) as cm:
            self.withdraw(mid=mid)
        self.assertEqual(cm.exception.code, "invalid_state")
        self.assertEqual(len(self.lines(mid)), before)
        self.assertEqual(self.m.pending_withdrawal() if mid == "m1" else [], [])

    def test_02_no_sheet_ask_refused(self):
        self.ask(1)
        self.m.finish("a1", "ok")
        self.assertRefused()

    def test_03_sheet_ask_still_open_refused(self):
        self.ask(0, "sheet")
        self.assertRefused()

    def test_04_stale_cancelled_failed_sheet_asks_refused(self):
        self.ask(0, "sheet")
        self.m.handle({"type": "note", "seq": 1, "text": "correction"})
        self.assertEqual(self.m.finish("a0", "sheet text")[0]["type"], "stale")
        self.assertRefused()
        m2 = self.meeting("full", "m2")
        self.ask(0, "sheet", m=m2)
        m2.handle({"type": "cancel", "id": "a0"})
        m2.finish("a0", "late text")
        self.assertRefused("m2")
        m3 = self.meeting("full", "m3")
        self.ask(0, "sheet", m=m3)
        m3.fail("a0", "provider error")
        self.assertRefused("m3")

    def test_05_other_purpose_answered_refused(self):
        self.ask(0, "agenda")
        self.m.finish("a0", "done")
        self.assertRefused()

    def test_06_answered_sheet_journals_one_floor_line(self):
        self.sheet()
        out = self.withdraw()
        self.assertEqual(out["meeting"], "m1")
        last = self.lines()[-1]
        self.assertEqual((last["op"], last["speaker"], last["reason"]),
                         ("sheet_withdrawn", "floor", "the room says M2 slipped"))
        self.assertEqual(out["line"], len(self.lines()))
        self.assertEqual(self.m.pending_withdrawal(), [{"type": "sheet_withdrawn", "meeting": "m1"}])
        self.assertEqual(self.m.pending_withdrawal(), [])

    def test_07_second_withdraw_refused(self):
        self.sheet()
        self.withdraw()
        self.assertEqual(len(self.m.pending_withdrawal()), 1)
        with self.assertRaises(LineError) as cm:
            self.withdraw()
        self.assertEqual(cm.exception.code, "invalid_state")
        self.assertEqual(sum(1 for l in self.lines() if l["op"] == "sheet_withdrawn"), 1)
        self.assertEqual(self.m.pending_withdrawal(), [])

    def test_08_concurrent_withdraws_one_line(self):
        self.sheet()
        results, gate = [], threading.Barrier(8)

        def go():
            gate.wait()
            try:
                self.withdraw()
                results.append("ok")
            except LineError:
                results.append("refused")
        threads = [threading.Thread(target=go) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ["ok"] + ["refused"] * 7)
        self.assertEqual(sum(1 for l in self.lines() if l["op"] == "sheet_withdrawn"), 1)

    def test_09a_withdrawal_comes_before_that_turns_answer(self):
        self.sheet()
        self.ask(1)
        self.withdraw()
        out = self.m.finish("a1", "Records say Nov 26; the room says it slipped.")
        self.assertEqual([o["type"] for o in out], ["sheet_withdrawn", "answer"])
        self.ask(2)
        self.m.fail("a2", "x")
        self.assertEqual(self.m.finish("a2", "x"), [])

    def test_09b_withdrawal_before_a_failed_turns_error(self):
        self.sheet()
        self.ask(1)
        self.withdraw()
        self.assertEqual([o["type"] for o in self.m.fail("a1", "provider")], ["sheet_withdrawn", "error"])

    def test_11_after_end_refused_and_not_emitted(self):
        self.sheet()
        self.m.end()
        self.m.close("end")
        self.assertRefused()
        m2 = self.meeting("full", "m2")
        self.sheet(m=m2)
        self.withdraw(mid="m2")
        m2.end()
        self.assertEqual(m2.pending_withdrawal(), [])

    def test_12_turn_text_offer_lines(self):
        t1 = self.ask(1)
        self.assertNotIn("sheet", t1)
        self.assertEqual(turn_text(t1), OLD_TURN % ("a1", 1, "a1", "When did M2 ship?"))
        self.m.finish("a1", "ok")
        self.sheet()
        t2 = self.ask(2)
        self.assertEqual(t2["sheet"], "open")
        self.assertTrue(turn_text(t2).startswith(SHEET_LINE["open"]))
        self.withdraw()
        t3 = self.ask(3)
        self.assertEqual(t3["sheet"], "withdrawn")
        self.assertTrue(turn_text(t3).startswith(SHEET_LINE["withdrawn"]))
        self.assertNotIn("floor_sheet_withdraw", SHEET_LINE["withdrawn"])

    def test_12b_sheet_ask_itself_has_no_offer(self):
        t0 = self.ask(0, "sheet")
        self.assertNotIn("sheet", t0)

    def test_c4_wording_never_invites_withdrawal_on_request(self):
        phrase = "only if the meeting shows something on your sheet is wrong or out of date"
        tool = [t for t in floortools.TOOLS if t["name"] == "floor_sheet_withdraw"][0]
        for text in (SHEET_LINE["open"], tool["description"], MEETING_BLOCK):
            self.assertIn(phrase, text.lower().replace("\n  ", " "))
        self.assertIn("never just because someone", tool["description"])
        self.assertIn("never just because someone", MEETING_BLOCK)

    def test_14_hash_mode_keeps_purpose_and_reason(self):
        m = self.meeting("hash", "h1")
        self.sheet(m=m)
        self.withdraw(mid="h1", text_mode="hash")   # the MCP server passes the meeting run's text_mode
        ask = [l for l in self.lines("h1") if l["op"] == "ask"][0]
        self.assertEqual(ask["purpose"], "sheet")
        self.assertNotIn("question", ask)
        self.assertEqual(self.lines("h1")[-1]["reason"], "the room says M2 slipped")

    def test_15_journal_tail_shows_withdrawal(self):
        self.sheet()
        self.withdraw()
        self.assertIn("sheet_withdrawn: you withdrew your sheet: the room says M2 slipped",
                      journal_tail(self.home, "m1"))

    def test_bad_reason_refused(self):
        self.sheet()
        for bad in ("", "x" * 1025):
            with self.assertRaises(LineError):
                self.withdraw(reason=bad)


class ToolOfferTest(unittest.TestCase):
    def test_13_meeting_runs_list_it_ordinary_runs_cannot_call_it(self):
        self.assertIn("floor_sheet_withdraw", floortools.MEETING_TOOLS)
        names = [t["name"] for t in floortools.filter_tools(floortools.TOOLS)]
        self.assertIn("floor_sheet_withdraw", names)
        from synthetics import mcp
        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp) / "home") as store:
                store.initialize("Vesper", "maintainer")
                server = mcp.Server(store)
                self.assertNotIn("floor_sheet_withdraw", [t["name"] for t in server.tools()])
                with self.assertRaisesRegex(ValueError, "Unknown tool: floor_sheet_withdraw"):
                    server.call("floor_sheet_withdraw", {"reason": "x"})


class WithdrawSession:
    """Answers each ask at once. A question containing WITHDRAW first calls floor_sheet_withdraw through the MCP
    path (floortools.call); HOLD: never answered; SLOW: answered from a thread after a short random delay."""

    def __init__(self, home, run_id, meeting, brief, on_answer, on_error):
        self.home, self.meeting, self.on_answer = home, meeting, on_answer
        self.threads = []

    def start(self):
        pass

    def submit(self, ask):
        q = ask["question"]
        if "WITHDRAW" in q:
            floortools.call(self.home, self.meeting, "floor_sheet_withdraw", {"reason": "room says M2 slipped"})
        if "HOLD" in q:
            return
        if "SLOW" in q:
            def later():
                time.sleep(random.uniform(0, 0.02))
                self.on_answer(ask["id"], "answer: " + q)
            t = threading.Thread(target=later)
            self.threads.append(t)
            t.start()
            return
        self.on_answer(ask["id"], "answer: " + q)

    def cancel(self, ask_id):
        pass

    def stop(self):
        for t in self.threads:
            t.join()
        return 0.0


class AttachTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "home"
        with Store(self.home) as store:
            store.initialize("Vesper", "maintainer")
            store.channel_register("stand", Store.credential_hash(KEY), ["stand:"], "test")
        (self.home / "floor.json").write_text('{"enabled": true}')
        self.key_file = str(Path(self.temp.name) / "stand.key")
        Path(self.key_file).write_bytes(KEY)
        os.chmod(self.key_file, 0o600)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(SESSION_ENV, None)

    def attach(self, lines, meeting="m1", stdin=None, stdout=None, **kw):
        begin = dict(type="begin", meeting=meeting, goal="status", started_by="david")
        stdin = stdin or io.StringIO("".join(json.dumps(dict(v=1, **l)) + "\n" for l in [begin] + lines))
        stdout = stdout or io.StringIO()
        kw.setdefault("session_factory", WithdrawSession)
        rc = floor.attach(self.home, self.key_file, stdin=stdin, stdout=stdout, **kw)
        if isinstance(stdout, _Lines):
            return rc, list(stdout.objs)
        return rc, [json.loads(l) for l in stdout.getvalue().splitlines()]

    def race_diag(self, meeting, types, waited):
        """What a 09c miss needs to name its cause: the out lines, whether both SLOW answers came out before `end`
        was sent, and the journal ops for a1 and a2 (a `late` line with reason `ended` = answered after the end)."""
        ops = [(l.get("op"), l.get("id"), l.get("reason")) for l in fj.lines(self.home, meeting)
               if l.get("id") in ("a1", "a2") or l.get("op") == "sheet_withdrawn"]
        return "out=%r answers_before_end=%r journal=%r" % (types, waited, ops)

    SHEET = dict(type="ask", id="s", rev=0, question="Write your sheet", purpose="sheet")

    def test_06b_attach_emits_exactly_one_wire_line(self):
        rc, out = self.attach([self.SHEET, dict(type="ask", id="a1", rev=1, question="WITHDRAW when did M2 ship?"),
                               dict(type="ask", id="a2", rev=2, question="WITHDRAW again?"), dict(type="end")])
        self.assertEqual(rc, 0)
        self.assertEqual([o for o in out if o["type"] == "sheet_withdrawn"], [WIRE])
        types = [(o["type"], o.get("id")) for o in out]
        self.assertLess(types.index(("sheet_withdrawn", None)), types.index(("answer", "a1")))

    def test_09c_race_watcher_vs_finish_keeps_withdrawal_first(self):
        with mock.patch.object(floor, "WITHDRAW_POLL", 0.001):
            for i in range(12):
                mid = "r%d" % i
                stdout = _Lines()
                waited = []
                # `end` goes only after both SLOW answers are out (capped): a fixed delay let a1's threaded answer
                # land after Meeting.end, where it is journaled late and never emitted (flake seen 12-01, PR #154).
                feed = _Feed(dict(v=1, type="begin", meeting=mid, goal="status", started_by="david"),
                             [self.SHEET, dict(type="ask", id="a1", rev=1, question="WITHDRAW SLOW q"),
                              dict(type="ask", id="a2", rev=2, question="SLOW next")], 0.1,
                             before_end=lambda: waited.append(stdout.wait_for_ids(("a1", "a2"), ANSWERS_WAIT)))
                rc, out = self.attach([], meeting=mid, stdin=feed, stdout=stdout)
                types = [(o["type"], o.get("id")) for o in out]
                diag = self.race_diag(mid, types, waited)
                self.assertEqual(waited, [True], diag)
                self.assertEqual(sum(1 for t in types if t[0] == "sheet_withdrawn"), 1, diag)
                self.assertIn(("answer", "a1"), types, diag)
                self.assertLess(types.index(("sheet_withdrawn", None)), types.index(("answer", "a1")), diag)

    def test_09d_c1_watcher_holds_the_emit_lock_across_compute_and_write(self):
        """A withdrawal the watcher has taken from the Meeting can't be overtaken by the turn's answer: the answer
        waits for the watcher's write (deterministic: the watcher pauses after taking the line)."""
        orig = floormeeting.Meeting.pending_withdrawal

        def slow(meeting):
            out = orig(meeting)
            if out:
                time.sleep(0.08)
            return out
        with mock.patch.object(floor, "WITHDRAW_POLL", 0.001), \
                mock.patch.object(floormeeting.Meeting, "pending_withdrawal", slow):
            for i in range(3):
                mid = "d%d" % i
                feed = _Feed(dict(v=1, type="begin", meeting=mid, goal="status", started_by="david"),
                             [self.SHEET, dict(type="ask", id="a1", rev=1, question="WITHDRAW SLOW q")], 0.3)
                rc, out = self.attach([], meeting=mid, stdin=feed)
                types = [(o["type"], o.get("id")) for o in out]
                self.assertLess(types.index(("sheet_withdrawn", None)), types.index(("answer", "a1")), types)

    def test_10_watcher_emits_when_no_answer_comes(self):
        read_end, write_end = os.pipe()
        lines = [dict(type="begin", meeting="m1", goal="status", started_by="david"), self.SHEET,
                 dict(type="ask", id="a1", rev=1, question="WITHDRAW HOLD")]
        os.write(write_end, "".join(json.dumps(dict(v=1, **l)) + "\n" for l in lines).encode())
        stdin = os.fdopen(read_end, "r")
        stdout = _Lines()
        result = {}

        def run():
            with mock.patch.object(floor, "WITHDRAW_POLL", 0.05):
                result["rc"] = floor.attach(self.home, self.key_file, stdin=stdin, stdout=stdout,
                                            session_factory=WithdrawSession)
        t = threading.Thread(target=run)
        t.start()
        try:
            self.assertTrue(stdout.wait_for(lambda o: o.get("type") == "sheet_withdrawn", 2.0), stdout.objs)
            self.assertFalse(any(o.get("id") == "a1" for o in stdout.objs))
        finally:
            os.write(write_end, (json.dumps(dict(v=1, type="end")) + "\n").encode())
            t.join(10)
            os.close(write_end)
            threading.Event().wait(0.1)
            stdin.close()
        self.assertFalse(t.is_alive())
        self.assertEqual([o for o in stdout.objs if o.get("type") == "sheet_withdrawn"], [WIRE])
        # C3: the watcher stops with the meeting and doesn't keep attach alive.
        self.assertFalse([th for th in threading.enumerate() if th.name == "floor-sheet-watch"])

    def test_16_old_stand_script_unchanged(self):
        """No purpose anywhere (an old Stand, or PR #10 with the setting off): no sheet_withdrawn out line, no offer
        in any turn, ask lines without a purpose key, and the out lines are exactly what cb11705 printed."""
        seen = []

        class Recording(WithdrawSession):
            def submit(self, ask):
                seen.append(dict(ask))
                super().submit(ask)
        rc, out = self.attach([dict(type="heard", seq=1, text="hello"),
                               dict(type="ask", id="a0", rev=1, question="Write your sheet"),
                               dict(type="note", seq=2, text="panel"),
                               dict(type="ask", id="a1", rev=2, question="status?"),
                               dict(type="spoken", seq=3, text="status is fine", played=True),
                               dict(type="confirm", cid="cid-x", yes=True),
                               dict(type="cancel", id="nope"),
                               dict(type="end")], session_factory=Recording)
        self.assertEqual(rc, 0)
        shape = [(o["type"], sorted(o)) for o in out]
        self.assertEqual(shape, [
            ("ready", sorted(out[0])),
            ("answer", ["commitments", "id", "rev", "text", "type", "v"]),
            ("answer", ["commitments", "id", "rev", "text", "type", "v"]),
            ("ended", ["head", "meeting", "reason", "type", "v", "wrap_event"])])
        self.assertEqual([o["text"] for o in out if o["type"] == "answer"],
                         ["answer: Write your sheet", "answer: status?"])
        for ask in seen:
            self.assertNotIn("sheet", ask)
            self.assertNotIn("floor_sheet", turn_text(ask))
        for line in fj.lines(self.home, "m1"):
            self.assertNotIn("purpose", line)
            self.assertNotEqual(line["op"], "sheet_withdrawn")
        with self.assertRaises(LineError):
            floortools.call(self.home, "m1", "floor_sheet_withdraw", {"reason": "x"})


class _Lines(io.StringIO):
    """stdout that records parsed lines and lets a test wait for one."""

    def __init__(self):
        super().__init__()
        self.objs, self.cond = [], threading.Condition()

    def write(self, s):
        with self.cond:
            for raw in s.splitlines():
                if raw.strip():
                    self.objs.append(json.loads(raw))
            self.cond.notify_all()
        return len(s)

    def wait_for(self, pred, seconds):
        end = time.monotonic() + seconds
        with self.cond:
            while not any(pred(o) for o in self.objs):
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self.cond.wait(left)
            return True

    def wait_for_ids(self, ids, seconds):
        """True once an out line carrying each of ids (answer, stale or failed) has been written; False at the cap."""
        return self.wait_for(lambda o: set(ids) <= {x.get("id") for x in self.objs}, seconds)


class _Feed:
    """A readline() source: begin and the lines at once, then `end` after a delay (the meeting stays open), and after
    before_end() returns when given (a capped wait for out lines)."""

    def __init__(self, begin, lines, delay, before_end=None):
        self.queue = [begin] + [dict(v=1, **l) for l in lines]
        self.delay = delay
        self.before_end = before_end

    def readline(self):
        if self.queue:
            return json.dumps(self.queue.pop(0)) + "\n"
        if self.delay is not None:
            time.sleep(self.delay)
            self.delay = None
            if self.before_end is not None:
                self.before_end()
            return json.dumps(dict(v=1, type="end")) + "\n"
        return ""


if __name__ == "__main__":
    unittest.main()
