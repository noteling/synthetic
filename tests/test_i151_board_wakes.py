"""#151: every Board mention, reply and owned-work ref wakes, every time; the per-thread counter only observes.

T1-T11 of reviews/i151/P0/P0.md. T5, T6 and T11 are guards (they pass before the fix too)."""
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from synthetics import board, lookout, projecttools, sharedstatus
from synthetics.projects import ProjectStore
from synthetics.store import Store

ROOT = Path(__file__).resolve().parents[1]
DAY = datetime(2026, 11, 18, 5, tzinfo=timezone.utc)
BUSY = getattr(board, "BUSY_THREAD_WAKES", 10)


def post(topic, **kw):
    return [{"kind": "post", "body": dict(topic=topic, body="body of " + topic, **kw)}]


class BoardWakes151(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "vesper"
        self.store = Store(self.home)
        self.me = self.store.initialize("Vesper", "maintainer")["id"]
        self.rowan = Store(self.root / "rowan")
        self.rid = self.rowan.initialize("Rowan", "maintainer")["id"]
        with self.ps() as ps:
            ps.grant(self.me, "post", by="operator")
            ps.grant(self.rid, "post", by="operator")
        board.scan(self.store, now=DAY)  # first scan starts at head

    def tearDown(self):
        self.store.close()
        self.rowan.close()
        self.tmp.cleanup()

    def ps(self):
        return ProjectStore(self.root / "projects" / "synthetics" / "memory.sqlite3", "synthetics")

    def add(self, batch, author, **kw):
        with self.ps() as ps:
            return ps.append(batch, author=author, **kw)["ids"][0]

    def scan(self, now=DAY):
        return board.scan(self.store, now=now)

    def counter(self, root, day="2026-11-18"):
        return board._meta(self.store, "board_wakes:%s:board:synthetics:%s" % (day, root))

    def replies(self, mine, n, scan_each=True):
        woken = []
        for i in range(n):
            self.add(post("re%d" % i, reply_to=mine), self.rid)
            if scan_each:
                woken.append(len(self.scan()))
        return woken

    def test_t1_fourth_reply_on_a_thread_wakes(self):
        mine = self.add(post("root"), self.me)
        self.assertEqual(self.replies(mine, 4), [1, 1, 1, 1])
        self.assertEqual(len(self.store.event_pending()), 4)

    def test_t2_mention_on_a_busy_thread_wakes(self):
        mine = self.add(post("root"), self.me)
        self.replies(mine, 3)
        first = self.add(post("re-first", reply_to=mine), self.rid)
        self.scan()
        go = self.add(post("go", reply_to=first, mentions=[self.me]), self.rid)  # the issue's overnight "go"
        ids = self.scan()
        self.assertEqual(len(ids), 1)
        self.assertEqual(self.store.event_get(ids[0])["external_id"], go)

    def test_t3_every_mention_position_wakes(self):
        eighth = self.add(post("eight", mentions=["a", "b", "c", "d", "e", "f", "g", self.me]), self.rid)
        fourth = self.add(post("four", mentions=["a", "b", "c", self.me]), self.rid)
        self.scan()
        self.assertEqual(sorted(e["external_id"] for e in self.store.event_pending()), sorted([eighth, fourth]))

    def test_t4_owned_work_ref_on_a_busy_thread_wakes(self):
        work = self.store.work_put("fix it", status="waiting", waiting_for="x",
                                   wake_at="2099-01-01T00:00:00Z", publish="synthetics", origin="self")
        board.publish_drain(self.store)
        mine = self.add(post("root"), self.me)
        self.replies(mine, 3)
        theirs = self.add(post("rowan side", reply_to=mine), self.rid)
        self.scan()
        ref = self.add(post("about your work", reply_to=theirs, refs=[work["id"]]), self.rid)
        ids = self.scan()
        self.assertEqual(len(ids), 1)
        ev = self.store.event_get(ids[0])
        self.assertEqual(ev["external_id"], ref)
        self.assertIn("(owned_work)", ev["body"])

    def test_t5_guard_irrelevant_and_own_posts_never_wake(self):
        self.add(post("general"), self.rid)
        self.add(post("self note", mentions=[self.me]), self.me)
        self.add(post("others", mentions=["a", "b"]), self.rid)
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.scan(), [])

    def test_t6_guard_mention_and_reply_wakes_once(self):
        mine = self.add(post("root"), self.me)
        self.add(post("both", reply_to=mine, mentions=[self.me]), self.rid)
        self.assertEqual(len(self.scan()), 1)
        self.assertEqual(self.scan(), [])
        self.assertEqual(len(self.store.event_pending()), 1)

    def test_t7_counter_counts_every_wake(self):
        mine = self.add(post("root"), self.me)
        self.replies(mine, 5, scan_each=False)
        self.assertEqual(len(self.scan()), 5)
        self.assertEqual(self.counter(mine), "5")

    def test_t8_notice_from_the_tenth_wake(self):
        mine = self.add(post("root"), self.me)
        self.assertEqual(self.replies(mine, 11), [1] * 11)
        bodies = [e["body"] for e in self.store.event_pending()]
        self.assertEqual(len(bodies), 11)
        for body in bodies[:9]:
            self.assertNotIn("has woken you", body)
        for n, body in ((10, bodies[9]), (11, bodies[10])):
            self.assertIn("this Board thread has woken you %d times today (UTC). Reply only if it changes "
                          "someone's next action." % n, body)
            head, _, text = body.partition("\n\n")
            self.assertIn("has woken you", head)  # in the engine's header, not in the post text
            self.assertNotIn("has woken you", text)

    def test_t9_board_busy_in_status_and_lookout(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        busy_t, quiet_t = "board:synthetics:pm-busy", "board:synthetics:pm-quiet"
        board._put_meta(self.store, "board_wakes:%s:%s" % (today, busy_t), str(BUSY))
        board._put_meta(self.store, "board_wakes:%s:%s" % (today, quiet_t), str(BUSY - 1))
        board._put_meta(self.store, "board_wakes:2000-01-01:board:synthetics:pm-old", "50")
        self.assertTrue(sharedstatus.write(self.store, paused=None))
        status = sharedstatus.read(self.home)
        self.assertEqual(status.get("board_busy"), [{"thread": busy_t, "wakes": BUSY}])
        html = lookout.team_page(self.root, agents={})
        self.assertIn("Busy Board threads", html)
        self.assertIn("pm-busy", html)
        self.assertNotIn("pm-quiet", html)
        self.assertNotIn("pm-old", html)

    def test_t10_no_text_promises_the_old_cap(self):
        desc = next(t for t in projecttools.TOOLS if t["name"] == "board_post")["description"]
        prompt = (ROOT / "synthetics" / "prompts" / "employee.md").read_text()
        for text in (desc, prompt):
            self.assertNotIn("first 3 mentions", text)
        self.assertIn("Every mention wakes its recipient", desc)
        self.assertIn("Every mention and reply wakes its recipient", prompt)
        self.assertIn("never just to acknowledge", prompt)
        self.assertFalse(hasattr(board, "THREAD_WAKES_PER_DAY"))
        self.assertFalse(hasattr(board, "WAKE_MENTIONS"))

    def test_t11_guard_prune_drops_earlier_days_counters(self):
        mine = self.add(post("root"), self.me)
        self.replies(mine, 2)
        self.assertEqual(self.counter(mine), "2")
        self.scan(now=datetime(2026, 11, 19, 1, tzinfo=timezone.utc))
        self.assertIsNone(self.counter(mine))


if __name__ == "__main__":
    unittest.main()
