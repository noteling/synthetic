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


class Bootstrap(unittest.TestCase):
    def setUp(self):
        import hashlib
        from synthetics import steward_boot as boot

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.directory = root / ".synthetics-steward"
        self.directory.mkdir(mode=0o700)
        self.archive = self.directory / "release.zip"
        self.config = self.directory / "config.json"
        with zipfile.ZipFile(self.archive, "w") as z:
            z.writestr("synthetics/__init__.py", "print('imported')")
            z.writestr("synthetics/steward_install.py", """
import os, sys
def entry(mode, pins, data):
    print(mode, data.decode(), sys.argv[1:], sorted(os.environ.items()), os.getcwd())
""")
        self.config.write_bytes(b"policy")
        self.config.chmod(0o600)
        self.archive.chmod(0o400)
        self.boot = boot
        exe = Path(sys.executable).resolve()
        sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
        self.pins = dict(executable=str(exe), runtime=sha(exe), archive=str(self.archive),
                         release=sha(self.archive), config=sha(self.config))

    def invoke(self, mode="command", args=(), markers=None, refused=True):
        result = subprocess.run(self.boot.argv(mode, self.pins) + list(args),
                                env={"OTHER": "untrusted", **(markers or {})},
                                cwd=self.directory, timeout=10, capture_output=True, text=True)
        if refused:
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("imported", result.stdout)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_environment(self):
        markers = {"SYNTHETICS_SESSION_RUN": "run-test", "SYNTHETICS_HOME": "/home"}
        self.assertEqual(self.invoke(args=["show"], markers=markers, refused=False),
                         "imported\ncommand policy ['show'] " + repr(sorted(markers.items())) + " /\n")
        self.assertEqual(self.invoke("service", refused=False), "imported\nservice policy [] [] /\n")
        for mode in ("service", "install"):
            for run in ("", "run-test"):
                self.invoke(mode, markers={"SYNTHETICS_SESSION_RUN": run})
            self.invoke(mode, args=["--home", "/test"])
        self.invoke(markers={"SYNTHETICS_SESSION_RUN": ""})
        self.invoke(markers={"SYNTHETICS_SESSION_RUN": "run-test"})

    def test_drift_before_import(self):
        for key in ("runtime", "config", "release"):
            saved = self.pins[key]
            self.pins[key] = "0" * 64
            self.invoke()
            self.pins[key] = saved
        self.directory.chmod(0o755)
        self.invoke()
        self.directory.chmod(0o700)
        for path, mode in ((self.archive, 0o400), (self.config, 0o600)):
            path.chmod(0o644)
            self.invoke()
            path.chmod(mode)
            alias = path.with_suffix(".alias")
            import os
            os.link(path, alias)
            self.invoke()
            path.unlink()
            path.symlink_to(alias)
            self.invoke()
            path.unlink()
            alias.rename(path)
            path.rename(alias)
            os.mkfifo(path, mode)
            self.invoke()
            path.unlink()
            alias.rename(path)

    def test_install_stages_verified_copy_and_cleans_up(self):
        self.config.unlink()
        self.pins["policy"] = "policy"
        self.assertEqual(self.invoke("install", refused=False), "imported\ninstall policy [] [] /\n")
        self.assertEqual(list(self.directory.iterdir()), [self.archive])
        self.pins["policy"] = "changed"
        self.invoke("install")
        self.pins["policy"] = "policy"
        self.archive.chmod(0o600)
        self.archive.write_bytes(self.archive.read_bytes() + b"drift")
        self.archive.chmod(0o400)
        self.invoke("install")
