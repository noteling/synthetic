"""Self file: newest self notes stay visible when the 4 KB self file overflows (found in real use, 11-22)."""
import re
import tempfile
import unittest
from pathlib import Path

from synthetics import roster
from synthetics.store import Store


class SelfFileOverflow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "vesper")
        self.me = self.store.initialize("Vesper", "maintainer")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def note(self, section, n):
        self.store.self_note(section, "Working note %d " % n + "x" * 80, source="run-%d" % n)

    def text(self):
        return self.store.roster_rendered()["self"]

    def shown(self, text):
        return [int(n) for n in re.findall(r"Working note (\d+) ", text)]

    def test_newest_notes_survive_overflow(self):
        for n in range(40):
            self.note("how-i-work", n)
        text = self.text()
        self.assertLessEqual(len(text.encode("utf-8")), roster.SELF_BUDGET)
        shown = self.shown(text)
        self.assertIn(39, shown)
        self.assertNotIn(0, shown)
        self.assertEqual(shown, list(range(39, 39 - len(shown), -1)))  # newest first, contiguous

    def test_count_line_says_how_many_are_shown(self):
        for n in range(40):
            self.note("how-i-work", n)
        text = self.text()
        k = len(self.shown(text))
        self.assertIn("_(truncated: %d of 40 notes shown, newest first; the %d oldest are left out of this file)_"
                      % (k, 40 - k), text)
        self.assertNotIn("- how-i-work: ro-", text)  # no dead-end ID list

    def test_short_section_not_crowded_out(self):
        self.note("commitments", 1000)  # oldest of all
        for n in range(40):
            self.note("how-i-work", n)
        text = self.text()
        self.assertIn("Working note 1000 ", text)
        self.assertIn(39, self.shown(text))

    def test_memory_index_lines_cut_before_notes(self):
        for n in range(8):
            self.note("how-i-work", n)
        for n in range(30):
            self.store.memory_put(self.me["id"], "lesson %d" % n, "y" * 200, source="event-1")
        text = self.text()
        self.assertLessEqual(len(text.encode("utf-8")), roster.SELF_BUDGET)
        self.assertEqual(self.shown(text), list(range(7, -1, -1)))  # every note kept
        self.assertIn("## memory index", text)
        self.assertRegex(text, r"_\(truncated: \d+ of 30 listed; the rest are in memory_index\)_")

    def test_full_notes_leave_no_index_but_say_so(self):
        for n in range(40):
            self.note("how-i-work", n)
        for n in range(5):
            self.store.memory_put(self.me["id"], "fact %d" % n, "Self fact %d" % n, source="s")
        text = self.text()
        self.assertNotIn("## memory index", text)
        self.assertIn("_(truncated: none of 5 self memories listed here; all are in memory_index)_", text)

    def test_no_overflow_lists_everything_newest_first(self):
        for n in range(3):
            self.note("how-i-work", n)
        text = self.text()
        self.assertEqual(self.shown(text), [2, 1, 0])
        self.assertNotIn("truncated", text)

    def test_hidden_self_memories_stay_in_memory_index(self):
        for n in range(40):
            self.note("how-i-work", n)
        ids = [self.store.memory_put(self.me["id"], "fact %d" % n, "Self fact %d" % n, source="s")["id"]
               for n in range(5)]
        ctx = self.store.context()
        index_ids = {e["id"] for e in ctx["memory_index"]}
        shown = {m["id"] for m in ctx["memories"]}
        for mid in ids:
            self.assertTrue(mid in ctx["self"] or mid in index_ids or mid in shown, mid)


if __name__ == "__main__":
    unittest.main()
