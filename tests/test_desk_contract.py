"""Exercise the enrolled subprocess with disposable keys, including refusal before Store opens."""
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synthetics import answer_desk, capture
from synthetics.store import SESSION_ENV, Store


class EnrolledContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        with Store(self.home) as store:
            store.initialize("Fern", "maintainer")
            self.employee = store.identity()["id"]
        capture.write_humans(self.home, dict(default_human="human", senders=["human"]))
        state = answer_desk.state_dir(self.root)
        slot = "a"*32
        self.key = state / slot
        self.key.write_bytes(b"d"*64)
        self.key.chmod(0o600)
        digest = Store.credential_hash(self.key.read_bytes())
        member = dict(home="home", employee=self.employee, slot=slot, digest=digest)
        gen = "b"*32
        manifest = state / "enrollment.json"
        answer_desk._write_private(manifest, dict(v=1, generation=gen, human="human", homes=[member]))
        answer_desk._write_private(self.home / "desk-chat.json", dict(
            employee=self.employee, human="human", reader="desk-owner-v1", compose=True,
            connectors={"desk-owner-v1": "Desk"}, enrollment=dict(slot=slot, generation=gen, digest=digest)))
        self.args = dict(root=str(self.root), pin=hashlib.sha256(manifest.read_bytes()).hexdigest(),
                         human="human", employee=self.employee, action="history", request=None)

    def invoke(self, session=False, **changes):
        env = {"PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        if session:
            env[SESSION_ENV] = "test"
        out = subprocess.run([sys.executable, "-m", "synthetics.desk_contract"],
                             input=json.dumps(dict(self.args, **changes)), text=True, env=env,
                             capture_output=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stderr, "")
        return json.loads(out.stdout)

    def test_satchel_after_chat(self):
        from synthetics import satchel
        policy = self.home / "desk-chat.json"
        original = policy.read_bytes()
        request = dict(employee=self.employee, text="hello", thread=None,
                       request_id="de4728a9-7937-4518-8015-be2350338255")
        self.assertEqual(self.invoke(action="send", request=request)["receipt"], "accepted")
        signal = dict(employee=self.employee, typing=True)
        self.assertEqual(self.invoke(action="typing", request=signal)["receipt"], "accepted")
        made = satchel.extract(self.home, self.root)
        self.assertTrue(satchel.verify(made["archive"])["ok"])
        self.assertIn("desk-chat.json", made["excluded"])
        data = Path(made["archive"]).read_bytes()
        for marker in (b"config/desk-chat.json", b"desk_batches", self.key.read_bytes(),
                       Store.credential_hash(self.key.read_bytes()).encode()):
            self.assertNotIn(marker, data)
        self.assertEqual(policy.read_bytes(), original)
        with Store(self.home) as store:
            self.assertEqual(store.db.execute("SELECT human FROM desk_batches").fetchone()[0], "human")

    def test_roundtrip(self):
        self.assertTrue(self.invoke()["compose"])
        request = dict(employee=self.employee, text="hello", thread=None,
                       request_id="de4728a9-7937-4518-8015-be2350338255")
        self.assertEqual(self.invoke(action="send", request=request)["receipt"], "accepted")
        with Store(self.home) as store:
            root, = store.event_pending()
            store.message_send("human", "reply", key="reply", thread=root["thread"])
        ack = dict(employee=self.employee, id=self.invoke()["latest_reply_id"])
        self.assertEqual(self.invoke(action="display", request=ack)["receipt"], "delivered")

    def test_deny(self):
        for change in (dict(session=True), dict(pin=None), dict(pin="0"*64), dict(human="other"),
                       dict(employee="other"), dict(action="question"), dict(home="other")):
            with self.subTest(change=change):
                error = self.invoke(**change)["error"]
                self.assertEqual(error["code"], "in_session" if "session" in change else "not_routed")
        self.key.chmod(0o644)
        self.assertTrue(self.invoke()["error"])
        self.key.chmod(0o600)
        target = self.key.rename(self.root / "key")
        self.key.symlink_to(target)
        self.assertTrue(self.invoke()["error"])
        self.key.unlink()
        target.rename(self.key)
        (self.home / "state.sqlite3").unlink()
        self.assertTrue(self.invoke()["error"])
        self.assertFalse((self.home / "state.sqlite3").exists())

    def test_pre_open(self):
        from unittest.mock import patch
        from synthetics import desk_contract
        with patch.object(desk_contract, "Store", credential_hash=Store.credential_hash) as opened, \
                patch.dict(os.environ, {SESSION_ENV: ""}):
            def denied(**changes):
                with self.assertRaises((ValueError, KeyError, OSError)):
                    desk_contract.execute(dict(self.args, **changes))
                opened.assert_not_called()

            denied(human="other")
            denied(employee="other")
            denied(home="other")
            denied(request={})
            denied(action="question")
            denied(action="send", request=dict(employee="other"))
            from types import SimpleNamespace
            uid = os.getuid()
            for mode, owner, links in [(stat.S_IFIFO | 0o600, uid, 1), (stat.S_IFREG | 0o600, uid+1, 1),
                                       (stat.S_IFREG | 0o600, uid, 2), (stat.S_IFREG | 0o400, uid, 1)]:
                info = SimpleNamespace(st_mode=mode, st_uid=owner, st_nlink=links)
                real = Path.lstat
                with patch.object(Path, "lstat", lambda path: info if path == self.key else real(path)):
                    denied()
            self.key.chmod(0o644)
            denied()
            self.key.chmod(0o600)
            key = self.key.rename(self.root / "key")
            self.key.symlink_to(key)
            denied()
            self.key.unlink()
            key.rename(self.key)
            self.key.write_bytes(b"e"*64)
            denied()
            self.key.write_bytes(b"d"*64)
            db = self.home / "state.sqlite3"
            link = self.root / "hard"
            os.link(db, link)
            denied()
            link.unlink()
            target = db.rename(self.root / "db")
            db.symlink_to(target)
            denied()

    def test_typing(self):
        signal = dict(employee=self.employee, typing=True)
        self.assertEqual(self.invoke(action="typing", request=signal).get("receipt"), "accepted")
        self.assertTrue(self.invoke(action="typing", request=dict(signal, text="draft"))["error"])
