import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from synthetics import capture, answer_desk as desk, group_gate as gate
from synthetics.group_ledger import Denied
from synthetics.store import Store, SESSION_ENV


class GateFixture:
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(SESSION_ENV, None)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        state = self.state = desk.state_dir(self.root)
        homes = []
        generation = "a"*32
        for i in ("1", "2"):
            home = self.root / i
            with Store(home) as store:
                store.initialize("Employee" + i, "developer")
                employee = store.identity()["id"]
            capture.write_humans(home, dict(default_human="owner", senders=["owner"]))
            slot = i*32
            key = state / slot
            key.write_bytes(i.encode()*64)
            key.chmod(0o600)
            digest = Store.credential_hash(key.read_bytes())
            homes.append(dict(home=i, employee=employee, slot=slot, digest=digest))
            desk._write_private(home / "desk-chat.json", dict(
                employee=employee, human="owner", reader="desk-owner-v1", compose=True,
                connectors={"desk-owner-v1": "Desk"},
                enrollment=dict(slot=slot, generation=generation, digest=digest)))
        manifest = state / "enrollment.json"
        desk._write_private(manifest, dict(v=1, generation=generation, human="owner", homes=homes))
        self.pin = hashlib.sha256(manifest.read_bytes()).hexdigest()
        self.members = [m["employee"] for m in homes]
        self.request = dict(name="A", members=self.members, request_id=str(uuid4()))

    def open(self, epoch, human="owner", pin=None):
        return gate.active(self.root, pin or self.pin, human, epoch, "f"*64)

    def enable(self):
        return gate.enable(self.root, self.pin, owner="owner", employees=self.members)


class GateTest(GateFixture, unittest.TestCase):
    def test_off(self):
        with self.assertRaises(Denied), self.open("0"*32):
            pass
        self.assertEqual(len(list(self.state.iterdir())), 3)
        with self.assertRaises(Denied):
            gate.enable(self.root, self.pin, owner="visitor", employees=self.members)
        with self.assertRaises(Denied):
            gate.enable(self.root, self.pin, owner="owner", employees=self.members[:1])

    def test_revoke(self):
        epoch = self.enable()
        with self.open(epoch) as (ledger, labels):
            self.assertEqual(labels[self.members[1]], "Employee2")
            ledger.create(self.request)
        with self.assertRaises(Denied):
            self.enable()
        gate.disable(self.root)
        with self.assertRaises(Denied), self.open(epoch):
            pass
        fresh = self.enable()
        self.assertNotEqual(epoch, fresh)
        with self.assertRaises(Denied), self.open(epoch):
            pass
        with self.open(fresh) as (ledger, labels):
            self.assertEqual(ledger.rooms(labels), [])

    def test_principal(self):
        epoch = self.enable()
        with self.assertRaises(Denied), self.open(epoch, "visitor"):
            pass
        with self.assertRaises(Denied), self.open(epoch, pin="0"*64):
            pass
        os.environ[SESSION_ENV] = "run"
        with self.assertRaises(Denied), self.open(epoch):
            pass
        with self.assertRaises(Denied):
            gate.disable(self.root)

    def test_home(self):
        epoch = self.enable()
        home = self.root / "2"
        grant = home / "desk-groups.json"
        saved = grant.read_bytes()
        grant.chmod(0o644)
        with self.assertRaises(Denied), self.open(epoch):
            pass
        grant.chmod(0o600)
        grant.write_bytes((self.root / "1" / grant.name).read_bytes())
        with self.assertRaises(Denied), self.open(epoch):
            pass
        grant.write_bytes(saved)
        key = self.state / ("2"*32)
        key.write_bytes(b"3"*64)
        with self.assertRaises(Denied), self.open(epoch):
            pass
        key.write_bytes(b"2"*64)
        capture.write_humans(home, dict(default_human="visitor", senders=["visitor"]))
        with self.assertRaises(Denied), self.open(epoch):
            pass

    def test_identity(self):
        epoch = self.enable()
        path = self.root / "1" / "state.sqlite3"
        path.rename(path.with_suffix(".old"))
        with Store(path.parent) as store:
            store.initialize("Employee1", "developer")
        with self.assertRaises(Denied), self.open(epoch):
            pass

    def test_gate_held_through_commit(self):
        import fcntl
        epoch = self.enable()
        with self.open(epoch) as (ledger, _):
            with (self.state / ".groups-lock").open("r+b") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(Denied):
                ledger.create(dict(self.request, members=self.members + ["foreign"]))
        policy = self.root / "1" / "desk-chat.json"
        desk._write_private(policy, dict(json.loads(policy.read_text()), compose=False))
        with self.assertRaises(Denied), self.open(epoch):
            pass

    def test_invalid_epoch(self):
        epoch = self.enable()
        marker = self.state / "groups.json"
        bad = "X"*32
        desk._write_private(marker, dict(json.loads(marker.read_text()), epoch=bad))
        for home in ["1", "2"]:
            grant = self.root / home / "desk-groups.json"
            desk._write_private(grant, dict(json.loads(grant.read_text()), epoch=bad))
        (self.state / ("groups-" + epoch + ".sqlite3")).rename(
            self.state / ("groups-" + bad + ".sqlite3"))
        with self.assertRaises(Denied), self.open(bad):
            pass
