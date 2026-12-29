import sqlite3
import time
import unittest
from contextlib import closing
from uuid import uuid4

from synthetics import group_gate as gate, group_turns as turns
from synthetics.group_ledger import Denied
from synthetics.store import Store
from tests.test_group_gate import GateFixture


class Window(GateFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.epoch = self.enable()
        self.home = self.root / "1"
        with self.open(self.epoch) as (ledger, _):
            self.room = ledger.create(self.request)
            self.post = ledger.send(self.room, dict(text="trigger", mentions=self.members[:1],
                                                   request_id=str(uuid4())))
            for i in range(12):
                ledger.send(self.room, dict(text=str(i), mentions=[], request_id=str(uuid4())))
        for _ in range(13):
            gate.dispatch(self.root, self.pin)
        turns.schedule(self.root, self.pin)
        self.s = Store(self.home)
        self.addCleanup(self.s.close)
        self.run = self.s.run_begin()["id"]
        self.a = turns.claim(self.s, self.run)

    def page(self, before=None):
        return turns.window(self.s, self.run, before)

    def test_pages(self):
        with self.open(self.epoch) as (ledger, _):
            ledger.send(self.room, dict(text="future", mentions=[], request_id=str(uuid4())))
            other = ledger.create(dict(self.request, request_id=str(uuid4())))
            ledger.send(other, dict(text="foreign", mentions=[], request_id=str(uuid4())))
        gate.dispatch(self.root, self.pin)
        page = self.page()
        self.assertTrue(page["required"])
        self.assertEqual(page["trigger"]["id"], self.post)
        self.assertEqual(page["owner"], "owner")
        self.assertEqual(page["older"], 6)
        self.assertNotIn("future", str(page))
        self.assertNotIn("foreign", str(page))
        self.assertNotIn(self.a.token, str(page))
        old = self.page(page["older"])
        self.assertIsNone(old["older"])
        self.assertEqual([p["seq"] for p in old["rows"] + page["rows"]], list(range(1, 14)))

    def test_bound(self):
        for value in (0, True, 15, 10**100, -1, "2", 2.0):
            with self.assertRaises(Denied):
                self.page(value)

    def test_mirror(self):
        with closing(sqlite3.connect(gate._mirror(self.home, self.epoch))) as db, db:
            db.execute("UPDATE mirror SET envelope=replace(envelope,'trigger','modified') WHERE seq=1")
        with self.assertRaises(Denied):
            self.page()

    def test_gap(self):
        with closing(sqlite3.connect(gate._mirror(self.home, self.epoch))) as db, db:
            db.execute("DELETE FROM mirror WHERE seq=3")
        with self.assertRaises(Denied):
            self.page()

    def test_finished(self):
        turns.complete(self.s, self.run, "answer")
        with self.assertRaises(Denied):
            self.page()
        with self.assertRaises(Denied):
            turns.complete(self.s, self.run, "again")
        with self.open(self.epoch) as (ledger, _):
            self.assertEqual(ledger.timeline(self.room)[0]["text"], "answer")

    def test_expired(self):
        with unittest.mock.patch.object(time, "time", return_value=self.a.deadline):
            with self.assertRaises(Denied):
                self.page()
            with self.assertRaises(Denied):
                turns.complete(self.s, self.run, None)

    def test_destination(self):
        with closing(sqlite3.connect(gate._mirror(self.home, self.epoch))) as db, db:
            db.execute("UPDATE destination SET employee='other'")
        with self.assertRaises(Denied):
            self.page()

    def test_trigger(self):
        with closing(sqlite3.connect(gate._mirror(self.home, self.epoch))) as db, db:
            db.execute("UPDATE mirror SET post='other' WHERE seq=1")
        with self.assertRaises(Denied):
            self.page()
