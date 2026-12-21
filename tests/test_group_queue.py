import unittest
from uuid import uuid4

from synthetics import group_gate as gate, group_turns as turns
from synthetics.group_ledger import Denied
from synthetics.store import Store
from tests.test_group_gate import GateFixture


class Queue(GateFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.epoch = self.enable()
        self.home = self.root / "1"
        with self.open(self.epoch) as (ledger, _):
            self.room = ledger.create(self.request)
            self.post = ledger.send(self.room, dict(text="secret-canary", mentions=self.members[:1],
                                                   request_id=str(uuid4())))
        gate.dispatch(self.root, self.pin)
        self.s = Store(self.home)
        self.addCleanup(self.s.close)

    def queue(self, now=1):
        turns.schedule(self.root, self.pin, now=now)

    def test_pointer(self):
        self.queue()
        self.queue()
        events = self.s.event_pending()
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["group_turn"])
        self.assertIsNone(events[0]["thread"])
        self.assertNotIn("secret-canary", str(self.s.context()))
        with Store(self.root / "2") as other:
            self.assertEqual(other.event_pending(), [])
        run = self.s.run_begin()
        a = turns.claim(self.s, run["id"], now=2)
        self.assertEqual((a.post, a.employee), (self.post, self.members[0]))
        with self.assertRaises(Denied):
            turns.claim(self.s, run["id"], now=3)

    def test_stale(self):
        self.queue()
        self.queue(1802)
        run = self.s.run_begin()
        with self.assertRaises(Denied):
            turns.claim(self.s, run["id"], now=1803)
        self.s.run_finish(run["id"], "")
        self.assertEqual(turns.claim(self.s, self.s.run_begin()["id"], now=1804).post, self.post)

    def test_disable(self):
        self.queue()
        run = self.s.run_begin()
        gate.disable(self.root)
        self.enable()
        with self.assertRaises(Denied):
            turns.claim(self.s, run["id"], now=2)

    def test_wrong_event(self):
        with self.s._tx():
            self.s._event(dict(group_turn=True, kind="desk_turn", source="desk",
                               sender="desk", body="", thread=None, auth=None))
        self.queue()
        with self.assertRaises(Denied):
            turns.claim(self.s, self.s.run_begin()["id"], now=2)

    def test_ended(self):
        self.queue()
        run = self.s.run_begin()
        self.s.run_finish(run["id"], "")
        with self.assertRaises(Denied):
            turns.claim(self.s, run["id"], now=2)
