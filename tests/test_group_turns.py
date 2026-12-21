import sqlite3
import unittest
from uuid import uuid4

from synthetics.group_ledger import Ledger, Denied
from synthetics import group_turns as turns


class Turns(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.members = ["x", "y", "z"]
        self.allowed = True

        def check(members):
            if not self.allowed:
                raise Denied

        self.l = Ledger(self.db, "owner", "epoch", "pair", check)
        self.l.initialize()
        self.room = self.l.create(dict(name="room", members=self.members, request_id=str(uuid4())))
        self.post = self.send(["z"])

    def send(self, mentions):
        return self.l.send(self.room, dict(text="ask", mentions=mentions, request_id=str(uuid4())))

    def deliver(self, *members):
        with self.db:
            self.db.executemany("UPDATE deliveries SET state='delivered' WHERE employee=?",
                                [(m,) for m in members or self.members])

    def offer(self, now=1):
        return turns.offer(self.l, self.room, now)

    def test_serial_mention_pass_and_rotation(self):
        self.assertIsNone(self.offer())
        self.deliver()
        a = self.offer()
        self.assertEqual(a.employee, "z")
        self.assertIsNone(self.offer())
        turns.bind(self.l, a, "run", 2)
        turns.finish(self.l, a, "run", None, 3)
        self.assertEqual(self.l.timeline(self.room)[0]["delivery"][2]["turn"], "failed")
        for member in "xy":
            a = self.offer(4)
            self.assertEqual(a.employee, member)
            turns.bind(self.l, a, "run", 4)
            turns.finish(self.l, a, "run", None, 4)
        self.assertIsNone(self.offer(5))
        self.assertEqual(self.l.timeline(self.room)[0]["delivery"][0]["turn"], "passed")
        self.send([])
        self.deliver()
        self.assertEqual(self.offer(6).employee, "y")

    def test_skip_recover_fixed_parent_and_fanout(self):
        self.deliver("x")
        a = self.offer()
        self.assertEqual(a.employee, "x")
        turns.bind(self.l, a, "run", 1)
        self.send([])
        self.assertEqual(a.watermark, 1)
        turns.finish(self.l, a, "run", "@y answer", 2)
        with self.assertRaises(Denied):
            turns.finish(self.l, a, "run", "again", 3)
        row = self.l.timeline(self.room)[0]
        self.assertEqual((row["author"], row["parent"], row["mentions"]), ("x", self.post, []))
        self.assertEqual([d["turn"] for d in row["delivery"]], [None]*3)
        self.assertIsNone(self.offer(3))
        self.deliver()
        b = self.offer(4)
        self.assertEqual((b.employee, b.watermark, b.post), ("z", 3, self.post))

    def test_timeout_and_fences(self):
        self.deliver("z")
        a = self.offer()
        turns.bind(self.l, a, "run", 1)
        with self.assertRaises(Denied):
            turns.finish(self.l, a, "run", "late", a.deadline)
        b = self.offer(a.deadline)
        self.assertNotEqual(a.token, b.token)
        with self.assertRaises(Denied):
            turns.finish(self.l, a, "run", "late", 2)
        self.assertIsNone(self.offer(b.deadline))
        self.assertEqual(self.l.timeline(self.room)[0]["delivery"][2]["turn"], "failed")

    def test_run_scope_and_rollback(self):
        self.deliver()
        a = self.offer()
        turns.bind(self.l, a, "run", 1)
        with self.assertRaises(Denied):
            turns.bind(self.l, a, "another", 1)
        for forged in [a._replace(epoch="other"), a._replace(employee="y"),
                       a._replace(watermark=7), a._replace(room="other"), a._replace(token="bad")]:
            with self.assertRaises(Denied):
                turns.finish(self.l, forged, "run", "reply", 2)
        with self.assertRaises(Denied):
            turns.finish(self.l, a, "other", "reply", 2)
        self.allowed = False
        with self.assertRaises(Denied):
            turns.finish(self.l, a, "run", "reply", 2)
        self.allowed = True
        self.db.execute("""CREATE TRIGGER crash BEFORE INSERT ON deliveries
                         BEGIN SELECT RAISE(ABORT,'crash'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            turns.finish(self.l, a, "run", "reply", 2)
        self.assertEqual(len(self.l.timeline(self.room)), 1)
        self.db.execute("DROP TRIGGER crash")
        turns.finish(self.l, a, "run", "reply", 3)
        self.assertEqual(self.l.timeline(self.room)[1]["delivery"][2]["turn"], "answered")

    def test_unbound_and_invalid(self):
        self.deliver()
        a = self.offer()
        with self.assertRaises(Denied):
            turns.finish(self.l, a, None, "unclaimed", 1)
        with self.assertRaises(Denied):
            turns.bind(self.l, a, "", 1)
        turns.bind(self.l, a, "run", 1)
        with self.assertRaises(Denied):
            turns.finish(self.l, a, "run", " " , 2)
