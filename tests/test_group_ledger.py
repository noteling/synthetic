import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from synthetics.group_ledger import Ledger, Conflict, Denied


class LedgerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "ledger"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.ledger = Ledger(self.db, "owner", "epoch", "pair", self.check)
        self.ledger.initialize()
        self.allowed = {"x", "y", "z"}
        self.create = dict(name="Group", members=["x", "y"], request_id=str(uuid4()))
        self.group = self.ledger.create(self.create)
        self.post = dict(text="body", mentions=["y"], request_id=str(uuid4()))

    def check(self, members):
        if not set(members) <= self.allowed:
            raise Denied

    def test_replay_and_target(self):
        self.assertEqual(self.ledger.create(self.create), self.group)
        with self.assertRaises(Conflict):
            self.ledger.create(dict(self.create, name="changed"))
        one = self.ledger.send(self.group, self.post)
        self.assertEqual(self.ledger.send(self.group, self.post), one)
        for change in [dict(text="different"), dict(mentions=[])]:
            with self.assertRaises(Conflict):
                self.ledger.send(self.group, dict(self.post, **change))
        other = self.ledger.create(dict(self.create, request_id=str(uuid4())))
        self.assertNotEqual(self.ledger.send(other, self.post), one)

    def test_pair_rotation_does_not_replay(self):
        one = self.ledger.send(self.group, self.post)
        new = Ledger(self.db, "owner", "epoch", "pair2", self.check)
        self.assertNotEqual(new.send(self.group, self.post), one)

    def test_scope(self):
        for owner, epoch in [("other", "epoch"), ("owner", "next")]:
            with self.assertRaises(Denied):
                Ledger(self.db, owner, epoch, "pair", self.check).send(self.group, self.post)

    def test_revoke_before_replay(self):
        self.ledger.send(self.group, self.post)
        self.allowed.remove("x")
        with self.assertRaises(Denied):
            self.ledger.create(self.create)
        with self.assertRaises(Denied):
            self.ledger.send(self.group, self.post)

    def test_invalid(self):
        for change in [dict(name=" "), dict(name="é"*41), dict(members=["x"]),
                       dict(members=["x","x"]), dict(members=["x", "w"]), dict(extra=True)]:
            with self.subTest(change=change), self.assertRaises(Denied):
                self.ledger.create(dict(self.create, request_id=str(uuid4()), **change))
        for change in [dict(mentions=["z"]), dict(mentions=["x","x"]), dict(author="z"),
                       dict(text=""), dict(text="a"*8193), dict(request_id="bad")]:
            with self.subTest(fields=list(change)), self.assertRaises(Denied):
                self.ledger.send(self.group, dict(self.post, **change))

    def test_atomic_failure(self):
        self.db.execute("""CREATE TRIGGER crash BEFORE INSERT ON deliveries
                        WHEN NEW.employee='y' BEGIN SELECT RAISE(ABORT,'stop'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.send(self.group, self.post)
        for table in ("posts", "deliveries", "slots"):
            self.assertEqual(self.db.execute("SELECT count(*) FROM "+table).fetchone(), (0,))
        self.db.execute("DROP TRIGGER crash")
        self.ledger.send(self.group, self.post)
        self.assertEqual(self.db.execute("SELECT seq FROM posts").fetchall(), [(1,)])

    def test_concurrent(self):
        def retry(_):
            db = sqlite3.connect(self.path)
            try:
                return Ledger(db, "owner", "epoch", "pair", self.check).send(self.group, self.post)
            finally:
                db.close()
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(len(set(pool.map(retry, range(8)))), 1)
        for table in ("deliveries", "slots"):
            self.assertEqual(self.db.execute("SELECT employee FROM "+table+" ORDER BY employee").fetchall(),
                             [("x",), ("y",)])

    def test_index_and_history(self):
        other = self.ledger.create(dict(self.create, members=["x", "z"], request_id=str(uuid4())))
        self.ledger.send(other, dict(self.post, text="foreign", mentions=[]))
        post = self.ledger.send(self.group, self.post)
        labels = {"x": "X", "z": "Z"}
        first, second = self.ledger.rooms(labels)
        self.assertEqual(first, dict(id=self.group, name="Group", members=["x", "y"],
                                     names={"x": "X", "y": "Member"}, latest_id=post,
                                     request_id=self.create["request_id"]))
        self.assertEqual(second["id"], other)
        row, = self.ledger.timeline(self.group)
        self.assertEqual(row, dict(id=post, seq=1, time=row["time"], author="human",
                                   parent=None, **self.post, delivery=[
                                       dict(employee=m, state="queued", turn="waiting")
                                       for m in ("x", "y")]))

    def test_read_scope(self):
        self.ledger.send(self.group, self.post)
        changed = Ledger(self.db, "owner", "epoch", "new", self.check)
        self.assertIsNone(changed.rooms({})[0]["request_id"])
        self.assertIsNone(changed.timeline(self.group)[0]["request_id"])
        for owner, epoch in [("other", "epoch"), ("owner", "next")]:
            foreign = Ledger(self.db, owner, epoch, "pair", self.check)
            self.assertEqual(foreign.rooms({}), [])
            with self.assertRaises(Denied):
                foreign.timeline(self.group)
        self.allowed.remove("y")
        with self.assertRaises(Denied):
            self.ledger.rooms({})
        with self.assertRaises(Denied):
            self.ledger.timeline(self.group)

    def test_wrong_delivery_audience(self):
        self.ledger.send(self.group, self.post)
        with self.db:
            self.db.execute("UPDATE deliveries SET employee='z' WHERE employee='y'")
        with self.assertRaises(Denied):
            self.ledger.timeline(self.group)

    def test_slow_restart(self):
        from synthetics.chat_pages import Pages, Restart
        for i in range(101):
            self.ledger.send(self.group, dict(self.post, request_id=str(uuid4())))
        pages = Pages()
        rows = self.ledger.timeline(self.group)
        self.assertEqual([r["seq"] for r in rows], list(range(101, 0, -1)))
        token = pages.page("scope", "timeline", rows)["older"]
        slow = self.ledger.timeline(self.group, now="2100-01-01T00:00:00Z")
        self.assertEqual(slow[-1]["delivery"][0]["state"], "slow")
        with self.assertRaises(Restart):
            pages.page("scope", "timeline", slow, token)

    def test_foreign_author(self):
        self.ledger.send(self.group, self.post)
        with self.db:
            self.db.execute("UPDATE posts SET author='z'")
        with self.assertRaises(Denied):
            self.ledger.timeline(self.group)
