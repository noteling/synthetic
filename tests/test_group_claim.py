import unittest

from synthetics.store import Store
from tests.test_group_gate import GateFixture


class Claim(GateFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.s = Store(self.root / "1")
        self.addCleanup(self.s.close)

    def pointer(self):
        with self.s._tx():
            return self.s._event(dict(group_turn=True, kind="desk_turn", source="desk",
                                      sender="desk", body="", thread=None, auth=None))

    def dm(self):
        return self.s.feed("owner", "dm-canary", thread="private")

    def claim(self, explicit):
        ids = [e["id"] for e in self.s.event_pending()] if explicit else None
        return self.s.run_begin(event_ids=ids, require_wake=True)

    def partition(self, explicit):
        first = self.dm()
        a = self.pointer()
        second = self.dm()
        b = self.pointer()
        for expected in ([first, second], [a], [b]):
            r = self.claim(explicit)
            self.assertEqual(r["event_ids"], [e["id"] for e in expected])
            self.s.run_finish(r["id"], "")

    def test_default(self):
        self.partition(False)

    def test_explicit(self):
        self.partition(True)

    def test_group_first(self):
        a = self.pointer()
        self.dm()
        self.assertEqual(self.claim(False)["event_ids"], [a["id"]])

    def test_raw_snapshot(self):
        self.dm()
        r = self.claim(False)
        self.s.run_finish(r["id"], "dm-summary")
        self.pointer()
        r = self.claim(False)
        context = self.s.context(r["id"])
        self.assertNotIn("dm-", str(context["recent_runs"]))
        self.assertEqual(context["threads"], {})
        self.assertFalse(any("events" in run for run in context["recent_runs"]))

    def test_reverse(self):
        self.pointer()
        r = self.claim(False)
        self.s.run_finish(r["id"], "group-summary")
        self.dm()
        r = self.claim(False)
        self.assertNotIn("group-summary", str(self.s.context(r["id"])["recent_runs"]))

    def test_urgent_beyond_group_default_batch(self):
        pointers = [self.pointer() for _ in range(51)]
        urgent = self.s.feed("owner", "urgent", level="urgent")
        r = self.claim(False)
        self.assertEqual(r["event_ids"], [urgent["id"]])
        self.s.run_finish(r["id"], "")
        self.assertEqual(self.claim(False)["event_ids"], [pointers[0]["id"]])
