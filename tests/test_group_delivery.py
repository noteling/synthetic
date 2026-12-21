import json
import sqlite3
import unittest
from contextlib import closing
from uuid import uuid4

from synthetics import group_gate as gate
from synthetics.group_ledger import Denied
from tests.test_group_gate import GateFixture


class Delivery(GateFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.epoch = self.enable()
        self.home = self.root / "1"
        self.path = self.home / "desk-groups" / (self.epoch + ".sqlite3")
        self.employee = self.members[0]
        with self.open(self.epoch) as (ledger, labels):
            self.room = ledger.create(self.request)
            self.posts = [ledger.send(self.room, dict(text=text, mentions=[self.employee],
                                                       request_id=str(uuid4())))
                          for text in ("group-canary", "second")]

    def accept(self, index=0):
        with self.open(self.epoch) as (ledger, labels):
            return gate._accept(ledger, self.home, self.employee, self.posts[index])

    def test_retry_after_lost_ack(self):
        ack = self.accept()
        self.assertEqual(self.accept(), ack)
        self.assertEqual(json.loads(ack)["employee"], self.employee)
        self.assertIn("group-canary", ack)
        self.assertNotEqual(self.accept(1), ack)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM mirror").fetchone(), (2,))

    def test_gap(self):
        with self.assertRaises(Denied):
            self.accept(1)

    def test_misdirected(self):
        self.home = self.root / "2"
        with self.assertRaises(Denied):
            self.accept()

    def test_conflict(self):
        self.accept()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE mirror SET envelope='different'")
        with self.assertRaises(Denied):
            self.accept()

    def test_swapped_database(self):
        self.path.replace(self.home / "old")
        (self.root / "2" / "desk-groups" / self.path.name).replace(self.path)
        with self.assertRaises(Denied):
            self.accept()

    def test_missing_target(self):
        with self.open(self.epoch) as (ledger, labels):
            with ledger.db:
                ledger.db.execute("DELETE FROM deliveries WHERE employee=?", (self.members[1],))
            with self.assertRaises(Denied):
                gate._accept(ledger, self.home, self.employee, self.posts[0])

    def test_wrong_grant(self):
        with self.open(self.epoch) as (ledger, labels):
            path = self.home / "desk-groups.json"
            path.write_bytes((self.root / "2" / path.name).read_bytes())
            with self.assertRaises(Denied):
                gate._accept(ledger, self.home, self.employee, self.posts[0])
