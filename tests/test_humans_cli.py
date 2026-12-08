"""M25 test 8 (CLI part): every former literal-human default resolves from humans.json default_human."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synthetics import capture

ROOT = Path(__file__).resolve().parents[1]


class HumansCliTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = dict(os.environ, PYTHONPATH=str(ROOT))
        self.env.pop("SYNTHETICS_SESSION_RUN", None)

    def cli(self, home, *args):
        # umask 022 (a usual login shell): a file left to the umask shows up as 0644, not hidden by a tight one.
        out = subprocess.run([sys.executable, "-m", "synthetics", "--home", str(home)] + list(args),
                             capture_output=True, text=True, env=self.env, cwd=str(ROOT),
                             preexec_fn=lambda: os.umask(0o022))
        return out

    def test_init_human_writes_config_and_is_default_everywhere(self):
        home = self.root / "a"
        out = self.cli(home, "init", "--name", "A", "--role", "r", "--human", "ana",
                       "--human-channel", "chat:")
        self.assertEqual(out.returncode, 0, out.stderr)
        cfg = capture.humans(home)
        self.assertEqual((cfg["default_human"], cfg["senders"], cfg["channel_prefixes"]), ("ana", ["ana"], ["chat:"]))
        self.assertEqual(cfg["limit_bypass"]["senders"], [])  # bypass is an explicit operator decision
        self.assertEqual(oct((home / "humans.json").stat().st_mode & 0o777), "0o600")
        out = self.cli(home, "entities", "ana")
        self.assertIn('"ana"', out.stdout)
        target = self.root / "t"
        target.mkdir()
        out = self.cli(home, "access", "grant", str(target), "--mode", "read", "--purpose", "p")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["granted_by"], "ana")
        # A second --human never rewrites existing trust config.
        out = self.cli(home, "init", "--name", "A", "--role", "r", "--human", "bob")
        self.assertNotEqual(out.returncode, 0)
        self.assertEqual(capture.default_human(home), "ana")

    def test_no_file_and_no_flag_fails_clearly(self):
        home = self.root / "b"
        out = self.cli(home, "init", "--name", "B", "--role", "r")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("default_human", out.stderr + out.stdout)
        # init without --human leaves an empty v1 file (no humans; doctor warns) even when it fails on --by.
        self.assertEqual(capture.humans(home)["senders"], [])
        out = self.cli(home, "init", "--name", "B", "--role", "r", "--by", "carol")
        self.assertEqual(out.returncode, 0, out.stderr)
        target = self.root / "t2"
        target.mkdir()
        out = self.cli(home, "access", "grant", str(target), "--mode", "read", "--purpose", "p")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("default_human", out.stderr + out.stdout)
        out = self.cli(home, "access", "grant", str(target), "--mode", "read", "--purpose", "p", "--by", "carol")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_human_channel_needs_human(self):
        out = self.cli(self.root / "c", "init", "--name", "C", "--role", "r", "--human-channel", "x:")
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse((self.root / "c" / "humans.json").exists())



class HumansFileModeTest(unittest.TestCase):
    """humans.json is owner-only like the rest of the home (state.sqlite3 0600, Satchel restores it 0600)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.old = os.umask(0o022)
        self.addCleanup(os.umask, self.old)

    def mode(self, path):
        return oct(path.stat().st_mode & 0o777)

    def test_write_is_0600_under_open_umask(self):
        path = capture.write_humans(self.home, {"default_human": "ana", "senders": ["ana"]})
        self.assertEqual(self.mode(path), "0o600")
        self.assertEqual(capture.humans(self.home)["default_human"], "ana")

    def test_rewrite_of_a_0644_file_becomes_0600(self):
        path = capture.humans_path(self.home)
        path.write_text("{}\n", encoding="utf-8")
        path.chmod(0o644)
        capture.write_humans(self.home, {"default_human": "ana", "senders": ["ana"]})
        self.assertEqual(self.mode(path), "0o600")

    def test_stale_0644_tmp_is_not_passed_on(self):
        stale = capture.humans_path(self.home).with_name("humans.json.tmp")
        stale.write_text("x" * 5000, encoding="utf-8")  # longer than the document: O_TRUNC matters
        stale.chmod(0o644)
        path = capture.write_humans(self.home, {"default_human": "ana", "senders": ["ana"]})
        self.assertEqual(self.mode(path), "0o600")
        self.assertFalse(stale.exists())
        self.assertEqual(capture.humans(self.home)["senders"], ["ana"])

    def test_tmp_symlink_is_refused(self):
        outside = self.home / "outside.txt"
        outside.write_text("keep", encoding="utf-8")
        (self.home / "humans.json.tmp").symlink_to(outside)
        with self.assertRaises(OSError):
            capture.write_humans(self.home, {"default_human": "ana", "senders": ["ana"]})
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
