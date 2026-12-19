import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import desk_blob as blob


class BlobTests(unittest.TestCase):
    data = b"example"
    sha = hashlib.sha256(data).hexdigest()

    def setUp(self):
        mask = os.umask(0)
        self.addCleanup(os.umask, mask)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.key = "a" * 64
        self.folder = self.home / "desk-media"
        self.path = self.folder / self.key

    def save(self):
        blob.write(self.home, self.key, self.data)

    def read(self):
        return blob.read(self.home, self.key, len(self.data), self.sha)

    def test_private(self):
        self.save()
        self.assertEqual(self.read(), self.data)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_exclusive(self):
        self.save()
        with self.assertRaises(FileExistsError):
            self.save()
        self.assertEqual(self.read(), self.data)

    def test_directory_link(self):
        other = self.home / "other"
        other.mkdir(0o700)
        self.folder.symlink_to(other)
        with self.assertRaises(OSError):
            self.save()
        self.assertEqual(list(other.iterdir()), [])

    def test_not_private(self):
        self.folder.mkdir(0o755)
        with self.assertRaises(OSError):
            self.save()

    def test_leaf_link(self):
        self.save()
        other = self.path.rename(self.home / "elsewhere")
        self.path.symlink_to(other)
        with self.assertRaises(OSError):
            self.read()

    def test_hardlink(self):
        self.save()
        os.link(self.path, self.home / "alias")
        with self.assertRaises(OSError):
            self.read()

    def test_fifo(self):
        self.folder.mkdir(0o700)
        os.mkfifo(self.path, 0o600)
        with self.assertRaises(PermissionError):
            self.read()

    def test_no_external_name(self):
        for name in ("../other", "a" * 63, "A" * 64, "a" * 64 + "\n"):
            self.key = name
            with self.assertRaises(ValueError):
                self.save()

    def test_short_write(self):
        write = os.write
        with patch.object(os, "write", side_effect=lambda fd, b: write(fd, b[:2])):
            self.save()
        self.assertEqual(self.read(), self.data)

    def test_failed_sync(self):
        with patch.object(os, "fsync", side_effect=[None, OSError]):
            with self.assertRaises(OSError):
                self.save()
        self.assertFalse(self.path.exists())

    def test_size(self):
        self.save()
        with self.assertRaises(ValueError):
            blob.read(self.home, self.key, 8, self.sha)

    def test_appended(self):
        self.save()
        self.path.write_bytes(self.data + b"!")
        with self.assertRaises(ValueError):
            self.read()

    def test_digest(self):
        self.save()
        self.path.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.read()

    def test_limit(self):
        for data in (b"", bytes(10485761)):
            with self.assertRaises(ValueError):
                blob.write(self.home, self.key, data)
            with self.assertRaises(ValueError):
                blob.read(self.home, self.key, len(data), self.sha)

    def test_wrong_owner(self):
        with patch.object(os, "geteuid", return_value=-1):
            with self.assertRaises(PermissionError):
                self.save()

    def test_leaf_permissions(self):
        self.save()
        self.path.chmod(0o640)
        with self.assertRaises(PermissionError):
            self.read()

    def test_zero_write(self):
        with patch.object(os, "write", side_effect=[0, len(self.data)]):
            with self.assertRaises(OSError):
                self.save()

    def test_sync_order(self):
        calls = []
        with patch.object(os, "fsync", side_effect=lambda fd: calls.append(os.fstat(fd).st_ino)):
            self.save()
        self.assertEqual(calls, [p.stat().st_ino for p in (self.home, self.path, self.folder)])
