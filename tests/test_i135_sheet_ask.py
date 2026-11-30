"""#135: the Floor side of stand#15. A purpose-"sheet" ask's turn carries one fixed instruction (SHEET_ASK) before the
question: positive facts only, no absence lines, NONE if nothing is left. Every other ask's turn is byte-identical to
aad7de0's. Prompt only: Floor never edits the employee's sheet. Temp homes, fake sessions; no model."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import floorsession
from synthetics.floormeeting import Meeting
from synthetics.floorsession import SHEET_LINE, MeetingSession, turn_text

OLD_TURN = "Meeting ask %s (rev %s). Answer it; use ask id %s with floor_commit if you promise anything.\n\n%s"
SHEET_Q = "Before the meeting starts, write a short sheet: what you are working on."


def sheet_ask():
    return getattr(floorsession, "SHEET_ASK", None)   # absent at aad7de0: the tests fail, not error on import


class Fake:
    def __init__(self):
        self.turns = []

    def submit(self, turn):
        self.turns.append(dict(turn))

    def cancel(self, ask_id):
        pass


class SheetAskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.s = Fake()

    def meeting(self, mode="full", mid="m1"):
        m = Meeting(self.home, mid, self.s, text_mode=mode)
        m.begin(started_by="david")
        return m

    def ask(self, m, i, purpose=None, q="When did M2 ship?"):
        line = {"type": "ask", "id": "a%d" % i, "rev": i, "question": q}
        if purpose is not None:
            line["purpose"] = purpose
        m.handle(line)
        return self.s.turns[-1]

    def test_s1_sheet_ask_turn_carries_purpose_and_line_before_question(self):
        m = self.meeting()
        turn = self.ask(m, 0, "sheet", q=SHEET_Q)
        self.assertEqual(turn.get("purpose"), "sheet")
        self.assertTrue(sheet_ask())
        text = turn_text(turn)
        self.assertIn(sheet_ask(), text)
        self.assertLess(text.index(sheet_ask()), text.index("Meeting ask a0"))
        self.assertTrue(text.endswith(SHEET_Q))
        self.assertEqual(text.count(sheet_ask()), 1)

    def test_s2_other_asks_byte_identical(self):
        m = self.meeting()
        plain = self.ask(m, 1)                      # old Stand: no purpose
        other = self.ask(m, 2, "follow-up", q="Who owns Larch?")
        self.assertEqual(turn_text(plain), OLD_TURN % ("a1", 1, "a1", "When did M2 ship?"))
        self.assertEqual(turn_text(other), OLD_TURN % ("a2", 2, "a2", "Who owns Larch?"))
        self.assertNotIn("purpose", plain)

    def test_s3_queued_sheet_ask_keeps_line_across_restart(self):
        session = MeetingSession(self.home, "run-x", "m1", "", on_answer=lambda *a: None)
        written = []
        session.process = object()
        session._write = written.append
        session._end_process = lambda: None

        def restart(preamble=None):
            session.inflight = None
            session._next()
        session.start = restart
        m = Meeting(self.home, "m1", session, text_mode="full")
        m.begin(started_by="david")
        m.handle({"type": "ask", "id": "a1", "rev": 1, "question": "When did M2 ship?"})
        m.handle({"type": "ask", "id": "a0", "rev": 2, "question": SHEET_Q, "purpose": "sheet"})
        self.assertEqual(len(written), 1)               # the sheet ask is queued behind a1
        self.assertEqual(session.cancel("a1"), "restarted")
        self.assertEqual(len(written), 2)
        self.assertTrue(sheet_ask())
        self.assertIn(sheet_ask(), written[1])
        self.assertTrue(written[1].endswith(SHEET_Q))
        self.assertNotIn(sheet_ask(), written[0])

    def test_s4_hash_mode_keeps_purpose_and_line_adds_no_room_text(self):
        m = self.meeting("hash")
        turn = self.ask(m, 0, "sheet", q=SHEET_Q)
        self.assertEqual(turn.get("purpose"), "sheet")
        self.assertNotIn("room", turn)
        self.assertTrue(sheet_ask())
        text = turn_text(turn)
        self.assertTrue(text.startswith(sheet_ask()))

    def test_s5_wording_pinned(self):
        line = sheet_ask()
        self.assertTrue(line)
        for words in ("positive facts", "absent", "'no open work items'", "nothing about work", "answer only NONE",
                      "read its lines out as answers to other questions"):
            self.assertIn(words, line)
        self.assertNotIn(line.strip(), floorsession.MEETING_BLOCK)

    def test_s6_after_sheet_answered_next_ask_gets_open_line_only(self):
        m = self.meeting()
        self.ask(m, 0, "sheet", q=SHEET_Q)
        m.finish("a0", "I'm Aster. I work on Larch.")
        text = turn_text(self.ask(m, 1))
        self.assertTrue(text.startswith(SHEET_LINE["open"]))
        if sheet_ask():
            self.assertNotIn(sheet_ask(), text)
        self.assertEqual(text, SHEET_LINE["open"] + OLD_TURN % ("a1", 1, "a1", "When did M2 ship?"))


if __name__ == "__main__":
    unittest.main()
