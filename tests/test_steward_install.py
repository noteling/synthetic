"""Offline release and installer. Never use the host's service manager."""
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless((ROOT / "scripts").is_dir(), "receiver fixture excludes build scripts")
class Distribution(unittest.TestCase):
    def setUp(self):
        from scripts import steward_release
        self.release = steward_release
        self.sources = {}
        for name in self.release.INVENTORY:
            path = ROOT / name
            self.assertFalse(path.is_symlink())
            self.sources[name] = path.read_bytes()

    def test_reproducible_and_isolated(self):
        data = self.release.pack(self.sources)
        self.assertEqual(data, self.release.pack(dict(reversed(list(self.sources.items())))))
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(archive.namelist(), sorted(self.sources))
            for item in archive.infolist():
                self.assertEqual(item.external_attr >> 16, 0o100400)
                self.assertEqual(item.compress_type, zipfile.ZIP_STORED)
                self.assertEqual(item.date_time, (1980, 1, 1, 0, 0, 0))
                self.assertEqual(archive.read(item), self.sources[item.filename])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "release.zip"
            path.write_bytes(data)
            code = ("import sys; sys.path.insert(0, sys.argv[1]); "
                    "from synthetics import steward_service as svc; "
                    "print(svc.__file__)")
            result = subprocess.run([sys.executable, "-ISB", "-c", code, str(path)],
                                    cwd=tmp, capture_output=True, timeout=20, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(path) + "/synthetics/steward_service.py")

    def test_inventory_closed(self):
        for extra in ("synthetics/plugin.py", "../file", "synthetics/data.json"):
            with self.assertRaises(ValueError):
                self.release.pack({**self.sources, extra: b""})
        del self.sources["synthetics/__init__.py"]
        with self.assertRaises(ValueError):
            self.release.pack(self.sources)
