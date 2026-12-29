"""inbox_take: a session takes in colleague messages that arrived after it started (docs/inbox-take.md)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import costwhy, inboxtake
from synthetics.mcp import METHODS, MUTATIONS, Server
from synthetics.store import Store
from tests.humans_fixture import write_host_humans

KEY, HUMAN = b"f" * 64, b"t" * 64
WREN = "employee-" + "a" * 32


class InboxTakeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.s = Store(Path(self.tmp.name) / "home")
        self.addCleanup(self.s.close)
        self.s.initialize("Vesper", "maintainer")
        write_host_humans(self.s.home)
        self.s.channel_register("fieldpost", Store.credential_hash(KEY), ["fieldpost"], "test")
        self.s.channel_register("telegram", Store.credential_hash(HUMAN), ["telegram:"], "test")
        self.n = 0

    def feed(self, body="hello", sender=WREN, **kw):
        self.n += 1
        kw = dict(dict(source="fieldpost", credential=KEY, external_id="m%d" % self.n), **kw)
        return self.s.feed(sender, body, **kw)

    def start(self, **kw):
        first = self.feed("first")
        run = self.s.run_begin(**kw)
        bound = Store(self.s.home, run_id=run["id"])
        self.addCleanup(bound.close)
        self.assertEqual(run["event_ids"], [first["id"]])
        return run, bound

    def take(self, bound):
        return Server(bound, run_id=bound.run_id).call("inbox_take", {})

    def pending(self):
        return [e["id"] for e in self.s.event_pending()]

    def test_a_taken_message_is_processed_when_the_run_finishes(self):
        run, bound = self.start()
        late = self.feed("late")
        out = self.take(bound)
        self.assertEqual((out["taken"], out["left"]), ([late], 0))
        self.assertIn(late["id"], self.pending())  # not before the run ends
        saved = self.s.run_get(run["id"])
        self.assertEqual((saved["event_ids"][1:], [t["event"] for t in saved["taken"]]), ([late["id"]], [late["id"]]))
        self.assertEqual((saved["levels"]["normal"], saved["woke_by"]), (2, "normal"))
        self.s.run_finish(run["id"], "done")
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.s.event_waking(), [])

    def test_a_failed_run_leaves_it_pending(self):
        run, bound = self.start()
        late = self.feed("late")
        self.take(bound)
        self.s.run_fail(run["id"], "cut")
        self.assertIn(late["id"], self.pending())

    def test_a_message_not_taken_still_waits_for_the_next_session(self):
        run, bound = self.start()
        self.take(bound)
        late = self.feed("late")
        self.s.run_finish(run["id"], "done")
        self.assertEqual(self.pending(), [late["id"]])

    def test_twice_gives_each_message_once_and_names_the_earlier_ones(self):
        _, bound = self.start()
        one = self.feed("one")
        self.assertNotIn("taken_earlier", self.take(bound))
        two = self.feed("two")
        out = self.take(bound)
        self.assertEqual((out["taken"], out["taken_earlier"]), ([two], [one["id"]]))

    def test_urgent_first(self):
        _, bound = self.start()
        ids = {level: self.feed(level, level=level)["id"] for level in ("background", "normal", "urgent")}
        self.assertEqual([e["id"] for e in self.take(bound)["taken"]],
                         [ids["urgent"], ids["normal"], ids["background"]])

    def test_only_authenticated_colleagues(self):
        run, bound = self.start()
        left = [self.feed("from David", sender="david", source="telegram:1", credential=HUMAN),
                self.feed("David over fieldpost", sender="david"),
                self.feed("unsigned", credential=None, source="manual"),
                self.feed("an operator", sender="codex-desktop"),
                self.feed("some other system", sender="build-bot"),
                self.feed("not a message", kind="work_due")]
        self.assertEqual(self.take(bound), {"taken": [], "left": 0})
        self.assertNotIn("taken", self.s.run_get(run["id"]))
        self.s.run_finish(run["id"], "done")
        self.assertEqual(self.pending(), [e["id"] for e in left])

    def test_board_asks_group_turns_and_routine_messages_are_left(self):
        _, bound = self.start()
        routine = self.s.work_put(title="Routine")
        with self.s._tx():
            work = self.s._get("works", routine["id"])
            work["routine"] = {"kind": "dream"}
            self.s._save("works", work, "test")
        base = self.feed("plain")
        for extra in ({"source": "board:synthetics"}, {"group_turn": True}, {"team_ask": {"project": "p"}},
                      {"team_leg": {"project": "p", "ask": "a", "asker": WREN}}, {"source": "stand:meeting"},
                      {"desk_request": "r"}, {"work_ref": {"found": True, "valid": True, "id": routine["id"]}}):
            with self.subTest(extra), bound._tx():
                self.assertFalse(inboxtake.takeable(bound, dict(base, **extra), {
                    "secretary_prefixes": [], "operators": {}, "senders": []}))
        for cfg in ({"senders": [WREN]}, {"secretary_prefixes": ["fieldpost"]}):  # a person's or a relayed message
            with self.subTest(cfg), bound._tx():
                self.assertFalse(inboxtake.takeable(bound, base, dict(
                    {"secretary_prefixes": [], "operators": {}, "senders": []}, **cfg)))
        self.assertEqual(self.take(bound)["taken"], [base])

    def test_an_imported_meeting_from_a_colleague_is_left(self):
        _, bound = self.start()
        wrap = self.s.floor_import_wrap("mtg-1", WREN, "read it", {"channel": "floor-import", "actor": WREN})
        self.assertEqual(self.take(bound), {"taken": [], "left": 0})
        self.assertIn(wrap["id"], self.pending())

    def test_the_cost_stays_with_what_started_the_session(self):
        work = self.s.work_put(title="W", status="waiting", waiting_for="x", wake_at="2099-01-01T00:00:00Z")
        run, bound = self.start()
        self.feed("about W", sender="employee-" + "b" * 32, recipient_work_id=work["id"])
        self.take(bound)
        self.s.run_finish(run["id"], "done")
        saved = self.s.run_get(run["id"])
        cfg = {"secretary_prefixes": [], "operators": {}, "senders": []}
        self.assertEqual((costwhy.run_work(saved), costwhy._sender(saved)), (None, WREN))
        self.assertEqual(costwhy.run_waker(saved, cfg, {}), ("colleague", None))
        started = dict(saved, events=[dict(saved["events"][0], kind="job_exit"), saved["events"][1]])
        self.assertEqual((costwhy.run_waker(started, cfg, {}), costwhy._sender(started)), (("job", None), None))
        started = dict(saved, events=saved["events"][1:], woke_by="work")
        self.assertEqual(costwhy.run_waker(started, cfg, {}), ("work", None))
        self.assertIsNone(costwhy.run_work(dict(saved, attribution=None)))

    def test_an_answer_taken_lets_the_work_wait_again(self):
        work = self.s.work_put(title="W", status="waiting", waiting_for="Wren", wake_at="2099-01-01T00:00:00Z")
        _, bound = self.start()
        late = self.feed("about W", recipient_work_id=work["id"])
        with self.assertRaisesRegex(ValueError, "leave work ready"):
            bound.work_put(id=work["id"], status="waiting", waiting_for="x", wake_at="2099-01-01T00:00:00Z")
        self.assertEqual(self.take(bound)["taken"][0]["id"], late["id"])
        bound.work_put(id=work["id"], status="waiting", waiting_for="x", wake_at="2099-01-01T00:00:00Z")

    def test_bounds(self):
        _, bound = self.start()
        ids = [self.feed("m")["id"] for _ in range(inboxtake.RUN_LIMIT + 3)]
        out = self.take(bound)
        self.assertEqual(([e["id"] for e in out["taken"]], out["left"]), (ids[:inboxtake.RUN_LIMIT], 3))
        self.assertEqual((self.take(bound)["taken"], self.take(bound)["left"]), ([], 3))

    def test_size(self):
        _, bound = self.start()
        big = self.feed("x" * (inboxtake.MAX_BYTES + 1))
        two = [self.feed("y" * 20000)["id"] for _ in range(2)]
        out = self.take(bound)
        self.assertEqual(([e["id"] for e in out["taken"]], out["left"], out["too_long"]), (two[:1], 2, [big["id"]]))
        self.assertLessEqual(len(json.dumps(out["taken"]).encode()), inboxtake.MAX_BYTES + 10)
        self.assertEqual([e["id"] for e in self.take(bound)["taken"]], two[1:])

    def test_refused(self):
        first = self.feed("first")
        run = self.s.run_begin(event_ids=[first["id"]])
        late = self.feed("late")
        bound = Store(self.s.home, run_id=run["id"])
        self.addCleanup(bound.close)
        with self.assertRaisesRegex(ValueError, "selected messages"):
            self.take(bound)
        with self.assertRaisesRegex(ValueError, "only inside a session"):
            inboxtake.take(self.s)
        self.s.run_finish(run["id"], "done")
        with self.assertRaises(ValueError):
            self.take(bound)
        self.assertEqual(self.pending(), [late["id"]])

    def test_refused_when_a_meeting_wants_the_session_to_end_or_in_a_group_turn(self):
        run, bound = self.start()
        self.feed("late")
        with mock.patch.object(Store, "meeting_pending", return_value={"yield_run": run["id"]}):
            with self.assertRaisesRegex(ValueError, "meeting is starting"):
                self.take(bound)
        with self.s._tx():
            stored = self.s._get("runs", run["id"])
            stored["events"][0]["group_turn"] = True
            self.s._save("runs", stored, "test")
        with self.assertRaisesRegex(ValueError, "group turn"):
            self.take(bound)

    def test_an_unreadable_humans_file_takes_nothing(self):
        run, bound = self.start()
        self.feed("late")
        (self.s.home / "humans.json").write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.take(bound)
        self.assertEqual(len(self.s.run_get(run["id"])["event_ids"]), 1)

    def test_offered_as_a_change_and_named_in_the_prompt(self):
        self.assertIn("inbox_take", METHODS)
        self.assertIn("inbox_take", MUTATIONS)
        from synthetics.floortools import MEETING_TOOLS
        self.assertNotIn("inbox_take", MEETING_TOOLS)
        prompt = Path(inboxtake.__file__).with_name("prompts") / "employee.md"
        self.assertIn("Call inbox_take", prompt.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
