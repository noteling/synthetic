import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import desk_stage as stage
from synthetics.store import Store


class Staging(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o022))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Store(Path(tmp.name) / 'home')
        self.addCleanup(self.s.close)
        self.folder = self.s.home / "desk-media"
        self.clock = patch.object(stage, "_now", return_value=1).start()
        self.addCleanup(patch.stopall)
        self.authorized = True

    def check(self):
        if not self.authorized:
            raise PermissionError

    def save(self, data=b"abc", name="x", mime="text/plain", uid="id"):
        return stage.stage(self.s, self.check, "scope", uid, name, mime, data)["handle"]

    def bind(self, handle, scope="scope"):
        with self.s._tx():
            stage.bind(self.s, scope, handle, "event")

    def test_retry(self):
        handle = self.save()
        self.assertEqual(self.save(), handle)
        self.assertNotEqual(next(self.folder.iterdir()).name, handle)
        self.assertEqual(stage.used(self.s), 3)
        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

    def test_conflict(self):
        self.save()
        for delta in [dict(data=b"def"), dict(name="y"), dict(mime="text/csv")]:
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                self.save(**delta)

    def test_bound(self):
        handle = self.save()
        self.bind(handle)
        with self.assertRaises(ValueError):
            self.bind(handle)
        self.clock.return_value = 3601
        stage.collect(self.s)
        self.assertEqual(stage.used(self.s), 3)
        self.assertEqual(next(self.folder.iterdir()).read_bytes(), b"abc")

    def test_wrong_scope(self):
        with self.assertRaises(ValueError):
            self.bind(self.save(), "other")

    def test_quota(self):
        with patch.object(stage, "QUOTA", 3):
            self.save()
            with self.assertRaises(ValueError):
                self.save(uid="new")

    def test_tamper(self):
        handle = self.save()
        next(self.folder.iterdir()).write_bytes(b"def")
        with self.assertRaises(ValueError):
            self.bind(handle)

    def test_expiry_during_read(self):
        handle = self.save()

        def delay(*args):
            self.clock.return_value = 3601
        with patch.object(stage.desk_blob, "read", side_effect=delay), self.assertRaises(ValueError):
            self.bind(handle)

    def test_gc_retry(self):
        handle = self.save()
        stage.collect(self.s)
        self.assertEqual(stage.used(self.s), 3)
        self.clock.return_value = 3601
        with patch.object(os, "unlink", side_effect=PermissionError), self.assertRaises(PermissionError):
            stage.collect(self.s)
        self.clock.return_value = 2
        with self.assertRaises(ValueError):
            self.bind(handle)
        stage.collect(self.s)
        self.assertFalse(list(self.folder.iterdir()))
        self.assertEqual(stage.used(self.s), 0)

    def test_lost_commit(self):
        def revoke(*args):
            self.authorized = False
        with patch.object(stage.desk_blob, "write", side_effect=revoke), self.assertRaises(PermissionError):
            self.save()
        self.assertEqual(stage.used(self.s), 3)
        self.authorized = True
        self.clock.return_value = 3601
        stage.collect(self.s)
        self.assertEqual(stage.used(self.s), 0)

    def test_retry_revoked(self):
        self.save()
        self.authorized = False
        with self.assertRaises(PermissionError):
            self.save()

    def test_rollback(self):
        handle = self.save()
        with self.assertRaises(RuntimeError), self.s._tx():
            stage.bind(self.s, "scope", handle, "event")
            raise RuntimeError
        self.bind(handle)

    def test_no_transaction(self):
        with self.assertRaises(RuntimeError):
            stage.bind(self.s, "scope", self.save(), "event")

    def test_empty(self):
        with self.assertRaises(ValueError):
            self.save(data=b"")
        self.assertEqual(self.s.db.execute("SELECT count(*) FROM desk_upload").fetchone()[0], 0)

    def test_expiry_during_write(self):
        def delay(*args):
            self.clock.return_value = 3601
        with patch.object(stage.desk_blob, "write", side_effect=delay), self.assertRaises(ValueError):
            self.save()

    def test_preempted(self):
        real = self.s._tx
        calls = []

        def transaction():
            calls.append(True)
            if len(calls) == 3:
                self.clock.return_value = 3601
                stage.collect(self.s)
            return real()
        with patch.object(self.s, "_tx", side_effect=transaction), self.assertRaises(ValueError):
            self.save()
        self.assertFalse(self.folder.exists())

    def test_recheck_reservation(self):
        with patch.object(stage, "collect", side_effect=lambda s: setattr(self, "authorized", False)):
            with self.assertRaises(PermissionError):
                self.save()
        self.assertEqual(stage.used(self.s), 0)

    def test_no_gc_revoked(self):
        self.save()
        self.clock.return_value = 3601
        self.authorized = False
        with self.assertRaises(PermissionError):
            self.save()
        self.assertEqual(stage.used(self.s), 3)

    def test_incomplete_retry(self):
        with patch.object(stage.desk_blob, "write", side_effect=OSError), self.assertRaises(OSError):
            self.save()
        with self.assertRaises(ValueError):
            self.save()

    def test_satchel_leaves_private_uploads_local(self):
        from synthetics import satchel
        self.s.initialize("Agent", "tester")
        handle = self.save(data=b"private-desk-bytes", name="private-upload-name")
        self.bind(handle)
        archive = Path(satchel.extract(self.s.home, self.s.home.parent)["archive"]).read_bytes()
        for marker in (b"private-desk-bytes", b"private-upload-name", handle.encode(), b"desk_upload"):
            self.assertNotIn(marker, archive)
        self.assertEqual(stage.used(self.s), len(b"private-desk-bytes"))
        self.assertEqual(next(self.folder.iterdir()).read_bytes(), b"private-desk-bytes")
