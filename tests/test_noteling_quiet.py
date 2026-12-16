"""Exercise real plist, argv, lock and JSON parsing without invoking open."""
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import click, deskhand, glance


class Launch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = Path(tmp.name)
        (self.app / "Contents").mkdir()
        self.launch = click.LaunchReader(app=str(self.app), processes=lambda: [],
                                         lock=str(self.app / "lock"))
        self.calls = []
        self.report = '{"exit":10,"reason":"user_active","pressed":false}'
        fake = patch.object(glance.subprocess, "run", self.open_app)
        fake.start()
        self.addCleanup(fake.stop)

    def open_app(self, cmd, **kwargs):
        self.calls.append(cmd[cmd.index("--args") + 1:])
        Path(cmd[cmd.index("-o") + 1]).write_text(self.report)

    def version(self, version):
        (self.app / "Contents/Info.plist").write_bytes(
            plistlib.dumps({"CFBundleShortVersionString": version}))

    def test_release_boundary_fire_only(self):
        for version, extra in [("0.10.37", []), ("0.10.38", ["--quiet-for", "0.125"]),
                               ("0.11.0", ["--quiet-for", "0.125"])]:
            with self.subTest(version=version), patch.object(deskhand, "MIN_IDLE", .125):
                self.version(version)
                prepare = ["--click", "Next", "--prepare", "--json"]
                fire = ["--click", "Next", "--fire", "--json"]
                self.launch(prepare)
                self.assertEqual(self.launch(fire), dict(exit=10, reason="user_active", pressed=False))
                self.assertEqual(self.calls[-2:], [prepare, fire + extra])
                self.assertNotIn("--quiet-for", fire)

    def test_invalid_threshold_never_launches(self):
        self.version("0.10.38")
        for bad in (-1, float("nan"), float("inf"), True, "1", None):
            with self.subTest(bad=bad), patch.object(deskhand, "MIN_IDLE", bad):
                with self.assertRaises(glance.GlanceError):
                    self.launch(["--fire"])
        self.assertEqual(self.calls, [])
