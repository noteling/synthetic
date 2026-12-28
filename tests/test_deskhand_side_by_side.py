"""The typing helper (helpers/deskhand) and Deskhand 4 (helpers/deskhand4) ship side by side.

Builds both real sources. Every probe is refused on its arguments, before any AX, event or app lookup."""

import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OLD, NEW = ROOT / "helpers/deskhand", ROOT / "helpers/deskhand4"
CALC, SAFARI = "com.apple.calculator", "com.apple.Safari"


class Identity(unittest.TestCase):
    def test_bundles_are_distinct(self):
        ids = [plistlib.loads((d / "Info.plist").read_bytes())["CFBundleIdentifier"] for d in (OLD, NEW)]
        self.assertEqual(ids, ["local.synthetics.deskhand", "local.synthetics.deskhand4"])
        for folder, own in ((OLD, "deskhand"), (NEW, "deskhand4")):
            script = (folder / "build.sh").read_text()
            self.assertIn(f"--identifier local.synthetics.{own} $app", script)


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "swiftc (macOS) required")
class Commands(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="deskhand-pair-")
        cls.addClassCleanup(tmp.cleanup)
        cls.binaries = {}
        for folder in (OLD, NEW):
            out = os.path.join(tmp.name, folder.name)
            done = subprocess.run(["swiftc", "-Onone", "-swift-version", "5", "-o", out,
                                   str(folder / "Deskhand.swift"), "-framework", "AppKit", "-framework",
                                   "ApplicationServices", "-framework", "CoreGraphics"],
                                  capture_output=True, text=True, timeout=600)
            if done.returncode:
                raise AssertionError(done.stderr[-2000:])
            cls.binaries[folder] = out

    def ask(self, folder, *args):
        done = subprocess.run([self.binaries[folder], *args], capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)
        report = json.loads(done.stdout.splitlines()[-1])
        return done.returncode, report.get("reason")

    def test_old_helper_still_accepts_typing_and_filling(self):
        # The refusals come from each command's own argument policy, so the command is still there.
        self.assertEqual(self.ask(OLD, "--type", CALC, "--text", "words"), (2, "text_not_allowed"))
        self.assertEqual(self.ask(OLD, "--fill", SAFARI), (2, "bad_fill"))

    def test_new_helper_refuses_typing_and_filling(self):
        self.assertEqual(self.ask(NEW, "--type", CALC, "--text", "words"), (5, "typing_disabled"))
        self.assertEqual(self.ask(NEW, "--fill", SAFARI), (5, "typing_disabled"))

    def test_both_selftests_pass(self):
        for folder in (OLD, NEW):
            with self.subTest(helper=folder.name):
                self.assertEqual(self.ask(folder, "--selftest")[0], 0)


if __name__ == "__main__":
    unittest.main()
