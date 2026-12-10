"""The suite-level launchd guard (tests/launchguard.py) on a temporary dir and a fake launchctl."""
import os
import stat
import tempfile
import unittest
from pathlib import Path

from tests import launchguard


class LaunchGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.agents = self.root / "LaunchAgents"
        self.agents.mkdir()
        self.listing = self.root / "listing.txt"
        self.listing.write_text("PID\tStatus\tLabel\n12\t0\tcom.apple.x\n-\t0\tcom.synthetics.worker.aaaa\n")
        self.launchctl = self.root / "launchctl"
        self.launchctl.write_text("#!/bin/sh\n[ \"$1\" = list ] || exit 64\ncat '%s'\n" % self.listing)
        self.launchctl.chmod(stat.S_IRWXU)
        (self.agents / "com.synthetics.worker.aaaa.plist").write_text("x")
        (self.agents / "com.apple.other.plist").write_text("x")

    def snap(self):
        return launchguard.snapshot(self.agents, str(self.launchctl))

    def test_snapshot_keeps_only_synthetics_entries(self):
        snap = self.snap()
        self.assertEqual(snap["plists"], {"com.synthetics.worker.aaaa.plist"})
        self.assertEqual(snap["labels"], {"com.synthetics.worker.aaaa"})

    def test_nothing_gained_when_nothing_changes(self):
        self.assertEqual(launchguard.gained(self.snap()), ([], []))

    def test_a_new_plist_is_gained(self):
        before = self.snap()
        (self.agents / "com.synthetics.adapter.postern-1.plist").write_text("x")
        (self.agents / "com.apple.new.plist").write_text("x")
        self.assertEqual(launchguard.gained(before), (["com.synthetics.adapter.postern-1.plist"], []))

    def test_a_new_loaded_label_is_gained(self):
        before = self.snap()
        with self.listing.open("a") as f:
            f.write("85828\t0\tcom.synthetics.adapter.postern-1\n77\t0\tcom.apple.y\n")
        self.assertEqual(launchguard.gained(before), ([], ["com.synthetics.adapter.postern-1"]))

    def test_a_concurrent_suites_test_label_is_not_gained_but_our_own_is(self):
        before = self.snap()
        other = "com.synthetics.test.recovery.p%d.%s" % (os.getpid() + 1, "a" * 32)
        own = "com.synthetics.test.recovery.p%d.%s" % (os.getpid(), "b" * 32)
        legacy = "com.synthetics.test.recovery.%s" % ("c" * 32)
        with self.listing.open("a") as f:
            f.write("-\t0\t%s\n-\t0\t%s\n-\t0\t%s\n" % (other, own, legacy))
        self.assertEqual(launchguard.gained(before), ([], sorted([own, legacy])))

    def test_removals_are_not_gains(self):
        before = self.snap()
        (self.agents / "com.synthetics.worker.aaaa.plist").unlink()
        self.listing.write_text("PID\tStatus\tLabel\n")
        self.assertEqual(launchguard.gained(before), ([], []))

    def test_missing_launchctl_or_dir_is_not_a_gain(self):
        before = launchguard.snapshot(self.root / "absent", str(self.root / "no-launchctl"))
        self.assertEqual(before["plists"], frozenset())
        self.assertIsNone(before["labels"])
        self.assertEqual(launchguard.gained(before), ([], []))

    def test_guard_test_fails_on_a_gain(self):
        saved = launchguard.BEFORE
        self.addCleanup(setattr, launchguard, "BEFORE", saved)
        launchguard.BEFORE = self.snap()
        (self.agents / "com.synthetics.adapter.postern-1.plist").write_text("x")
        result = unittest.TestResult()
        launchguard.GuardTest("test_suite_left_no_new_launchd_jobs").run(result)
        self.assertEqual(len(result.failures), 1)
        self.assertIn("com.synthetics.adapter.postern-1.plist", result.failures[0][1])

    def test_discover_runs_the_guard_last(self):
        loader = unittest.TestLoader()
        top = os.path.dirname(os.path.dirname(os.path.abspath(launchguard.__file__)))
        suite = loader.discover(start_dir=os.path.join(top, "tests"), pattern="test_launchguard.py",
                                top_level_dir=top)
        flat = []

        def walk(s):
            for t in s:
                walk(t) if isinstance(t, unittest.TestSuite) else flat.append(t)
        walk(suite)
        self.assertIsInstance(flat[-1], launchguard.GuardTest)
        self.assertEqual(sum(isinstance(t, launchguard.GuardTest) for t in flat), 1)
        self.assertTrue(any(isinstance(t, LaunchGuardTests) for t in flat))


if __name__ == "__main__":
    unittest.main()
