import json
import sqlite3
import unittest
from unittest.mock import patch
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

    def tick(self, seconds=0):
        gate.dispatch(self.root, self.pin, now=1000 + seconds)

    def states(self):
        with self.open(self.epoch) as (ledger, labels):
            return [[d["state"] for d in row["delivery"]]
                    for row in reversed(ledger.timeline(self.room))]

    def test_offline_independent_recovery(self):
        backup = self.path.rename(self.home / "backup")
        self.tick()
        self.tick(1)
        self.assertEqual(self.states(), [["unavailable", "delivered"]]*2)
        backup.rename(self.path)
        self.tick(2)
        self.assertEqual(self.states(), [["unavailable", "delivered"]]*2)
        self.tick(5)
        self.assertEqual(self.states(), [["delivered"]*2, ["queued", "delivered"]])
        self.tick(6)
        self.assertEqual(self.states(), [["delivered"]*2]*2)

    def test_wrong_ack(self):
        with patch.object(gate, "_accept", return_value=self.accept()):
            self.tick()
        self.assertEqual(self.states(), [["delivered", "failed"], ["queued", "failed"]])
        self.tick(300)
        self.tick(301)
        self.assertEqual(self.states(), [["delivered"]*2]*2)

    def test_crash_after_commit(self):
        original = gate._accept

        def crash(*args):
            original(*args)
            raise InterruptedError

        with patch.object(gate, "_accept", crash):
            self.tick()
        self.assertEqual(self.states(), [["unavailable"]*2]*2)
        self.tick(6)
        self.assertEqual(self.states(), [["delivered"]*2, ["queued"]*2])

    def test_dispatch_disabled(self):
        gate.disable(self.root)
        with patch.object(gate, "_accept") as accept:
            with self.assertRaises(Denied):
                self.tick()
            accept.assert_not_called()

    def test_export(self):
        from pathlib import Path
        from synthetics import satchel
        ack = self.accept()
        made = satchel.extract(self.home, self.root)
        self.assertTrue(satchel.verify(made["archive"])["ok"])
        for key in ("desk-groups/", "desk-groups.json"):
            self.assertIn(key, made["excluded"])
        data = Path(made["archive"]).read_bytes()
        for marker in (b"group-canary", self.epoch.encode(), b"config/desk-groups.json"):
            self.assertFalse(marker in data)
        self.assertEqual(self.accept(), ack)

    def test_restart_drains_without_http_requests(self):
        import threading
        import time
        from synthetics import answer_desk as desk
        ready = threading.Event()
        servers = []

        def started(server):
            servers.append(server)
            ready.set()

        worker = threading.Thread(target=desk.serve, args=(self.root, self.state / ("1"*32), 0, started),
                                  kwargs=dict(manifest=self.pin), daemon=True)
        worker.start()
        self.assertTrue(ready.wait(5))
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                with self.open(self.epoch) as (ledger, _):
                    count, = ledger.db.execute(
                        "SELECT count(*) FROM deliveries WHERE state='delivered'").fetchone()
                if count == 4:
                    break
                time.sleep(.1)
            self.assertEqual(count, 4)
        finally:
            servers[0].shutdown()
            worker.join(5)
        self.assertFalse(worker.is_alive())
