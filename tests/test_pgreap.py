"""Test Postgres clusters: the owner file, the name prefix and the reaper (tests/pgreap.py; P5c plan r0, Codex GO
event-d98fdec4 conditions 1-4 and P5c condition 2).

No real Postgres: a stub pg_ctl / initdb in a temporary bin directory records what it was asked to do.
"""

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import pgreap

OLD_START = "Mon Jan  1 00:00:00 2001"


def dead_pid():
    p = subprocess.Popen(["/usr/bin/true"], stdin=subprocess.DEVNULL)
    p.wait()
    return p.pid


class Prefix(unittest.TestCase):
    def test_default_and_env(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(pgreap.PREFIX_ENV, None)
            self.assertEqual(pgreap.prefix(), "spg")  # Codex's merge checks keep their /tmp/spg* clusters
        with mock.patch.dict(os.environ, {pgreap.PREFIX_ENV: "spgv"}):
            self.assertEqual(pgreap.prefix(), "spgv")

    def test_bad_prefix_refused(self):
        for bad in ("", "Spg", "spg1", "abcdefg", "../x", "s/p", "spg*"):
            with self.assertRaises(RuntimeError) as cm:
                pgreap.prefix(bad)
            self.assertIn(pgreap.PREFIX_ENV, str(cm.exception))
            with mock.patch.dict(os.environ, {pgreap.PREFIX_ENV: bad}), self.assertRaises(RuntimeError):
                pgreap.prefix()


class Reaper(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.calls = self.tmp / "calls.txt"
        stub = self.bin / "pg_ctl"
        stub.write_text('#!/bin/sh\necho "$@" >> %s\n' % self.calls)
        stub.chmod(0o700)
        self.area = self.tmp / "area"  # stands for /tmp
        self.area.mkdir()

    def make(self, name, *, owner="self", data=True, running=True, age_hours=0.0):
        root = self.area / name
        root.mkdir()
        if data:
            (root / "data").mkdir()
            if running:
                (root / "data" / "postmaster.pid").write_text("1\n")
        if owner == "self":
            pgreap.write_owner(str(root))
        elif owner is not None:
            (root / "owner.json").write_text(json.dumps(owner))
        when = time.time() - age_hours * 3600
        os.utime(root, (when, when))
        return root

    def run_main(self, *args, uid=None):
        out = []
        with mock.patch("builtins.print", lambda *a, **k: out.append(" ".join(str(x) for x in a))):
            rc = pgreap.main(["--tmp", str(self.area), "--bindir", str(self.bin), "--prefix", "spgt"] + list(args),
                             uid=uid)
        return rc, "\n".join(out)

    def pg_ctl_calls(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def verdicts(self, **kw):
        return {Path(p).name: (action, reason) for p, action, reason in
                pgreap.scan(str(self.area), "spgt", **kw)}

    def test_owner_file_names_this_process(self):
        root = self.make("spgtown")
        rec = json.loads((root / "owner.json").read_text())
        self.assertEqual(rec["pid"], os.getpid())
        self.assertEqual(rec["started"], pgreap.process_start(os.getpid()))
        self.assertTrue(rec["started"])
        self.assertIn("created", rec)

    def test_live_owner_kept(self):
        root = self.make("spgtlive", age_hours=48)  # old, but its owner is alive with the same start time
        self.assertEqual(self.verdicts()["spgtlive"][0], "keep")
        rc, out = self.run_main("--apply")
        self.assertEqual(rc, 0)
        self.assertTrue(root.exists())
        self.assertEqual(self.pg_ctl_calls(), [])
        self.assertIn("keep", out)

    def test_dead_owner_reaped(self):
        root = self.make("spgtdead", owner={"pid": dead_pid(), "started": OLD_START, "created": "x"})
        action, reason = self.verdicts()["spgtdead"]
        self.assertEqual(action, "reap")
        self.assertIn("gone", reason)
        rc, out = self.run_main("--apply")
        self.assertEqual(rc, 0)
        self.assertFalse(root.exists())
        calls = self.pg_ctl_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn("-D %s stop" % (root / "data"), calls[0].replace("-m immediate -w ", ""))

    def test_stopped_cluster_reaped_without_pg_ctl(self):
        root = self.make("spgtstop", owner={"pid": dead_pid(), "started": OLD_START}, running=False)
        self.run_main("--apply")
        self.assertFalse(root.exists())
        self.assertEqual(self.pg_ctl_calls(), [])

    def test_reused_pid_reaped(self):
        # The recorded pid is alive (this process) but started at another time: a reused pid, not the owner.
        root = self.make("spgtreuse", owner={"pid": os.getpid(), "started": OLD_START})
        action, reason = self.verdicts()["spgtreuse"]
        self.assertEqual(action, "reap")
        self.assertIn("start time", reason)
        self.run_main("--apply")
        self.assertFalse(root.exists())

    def test_no_owner_file_young_kept_old_reaped(self):
        young = self.make("spgtyoung", owner=None, age_hours=1)
        old = self.make("spgtold", owner=None, age_hours=7)
        v = self.verdicts()
        self.assertEqual(v["spgtyoung"][0], "keep")
        self.assertEqual(v["spgtold"][0], "reap")
        self.assertEqual(self.verdicts(older_hours=8)["spgtold"][0], "keep")
        self.run_main("--apply")
        self.assertTrue(young.exists())
        self.assertFalse(old.exists())

    def test_unreadable_owner_file_counts_as_missing(self):
        young = self.make("spgtbad", owner=None, age_hours=1)
        (young / "owner.json").write_text("{not json")
        os.utime(young, (time.time() - 3600,) * 2)
        self.assertEqual(self.verdicts()["spgtbad"][0], "keep")  # never reaped by its name alone

    def test_other_prefix_and_non_clusters_left_alone(self):
        other = self.make("xspgt", owner={"pid": dead_pid(), "started": OLD_START})
        plain = self.area / "spgtplain"
        plain.mkdir()
        (plain / "notes.txt").write_text("not a cluster")
        os.utime(plain, (0, 0))
        afile = self.area / "spgtfile"
        afile.write_text("x")
        v = self.verdicts()
        self.assertNotIn("xspgt", v)
        self.assertEqual(v["spgtplain"][0], "skip")
        self.assertEqual(v["spgtfile"][0], "skip")
        self.run_main("--apply")
        self.assertTrue(other.exists() and plain.exists() and afile.exists())

    def test_symlink_skipped_and_said_why(self):
        target = self.tmp / "elsewhere"
        target.mkdir()
        (target / "data").mkdir()
        (target / "owner.json").write_text(json.dumps({"pid": dead_pid(), "started": OLD_START}))
        link = self.area / "spgtlink"
        link.symlink_to(target)
        action, reason = self.verdicts()["spgtlink"]
        self.assertEqual(action, "skip")
        self.assertIn("symlink", reason)
        rc, out = self.run_main("--apply")
        self.assertIn("symlink", out)
        self.assertTrue(link.is_symlink())
        self.assertTrue((target / "data").exists())
        self.assertEqual(self.pg_ctl_calls(), [])

    def test_another_users_dir_skipped(self):
        root = self.make("spgtother", owner={"pid": dead_pid(), "started": OLD_START})
        action, reason = self.verdicts(uid=os.getuid() + 1)["spgtother"]
        self.assertEqual(action, "skip")
        self.assertIn("uid", reason)
        rc, out = self.run_main("--apply", uid=os.getuid() + 1)
        self.assertTrue(root.exists())
        self.assertEqual(self.pg_ctl_calls(), [])

    def test_dry_run_changes_nothing(self):
        root = self.make("spgtdry", owner={"pid": dead_pid(), "started": OLD_START})
        rc, out = self.run_main()
        self.assertEqual(rc, 0)
        self.assertTrue(root.exists())
        self.assertEqual(self.pg_ctl_calls(), [])
        self.assertIn("would reap", out)

    def test_bad_prefix_argument_refused(self):
        rc = pgreap.main(["--tmp", str(self.area), "--prefix", "../x", "--apply"])
        self.assertEqual(rc, 2)


class ClusterOwnerFile(unittest.TestCase):
    """tests/pgcluster.py writes owner.json before initdb, in a directory named by the prefix."""

    def test_owner_file_before_initdb_and_prefix_used(self):
        from tests import pgcluster
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        area, bindir = Path(temp.name) / "area", Path(temp.name) / "bin"
        area.mkdir()
        bindir.mkdir()
        initdb = bindir / "initdb"
        # initdb -D <root>/data ...: note whether owner.json already exists, then fail (no real Postgres here)
        initdb.write_text('#!/bin/sh\nR=$(dirname "$2")\n[ -f "$R/owner.json" ] && cp "$R/owner.json" "$R/seen"\n'
                          'exit 1\n')
        initdb.chmod(0o700)
        with mock.patch.object(pgcluster, "TMP", str(area)), mock.patch.object(pgcluster.atexit, "register"), \
                mock.patch.dict(os.environ, {pgreap.PREFIX_ENV: "spgq"}):
            with self.assertRaises(RuntimeError):
                pgcluster.Cluster(str(bindir))
        roots = list(area.iterdir())
        self.assertEqual([r.name[:4] for r in roots], ["spgq"])
        seen = json.loads((roots[0] / "seen").read_text())
        self.assertEqual(seen["pid"], os.getpid())
        self.assertEqual(seen["started"], pgreap.process_start(os.getpid()))
        self.assertEqual(oct(roots[0].stat().st_mode & 0o777), oct(0o700))

    def test_bad_prefix_refused_before_any_directory(self):
        from tests import pgcluster
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with mock.patch.object(pgcluster, "TMP", temp.name), mock.patch.object(pgcluster.atexit, "register"), \
                mock.patch.dict(os.environ, {pgreap.PREFIX_ENV: "Bad-1"}):
            with self.assertRaises(RuntimeError) as cm:
                pgcluster.Cluster("/nonexistent")
        self.assertIn(pgreap.PREFIX_ENV, str(cm.exception))
        self.assertEqual(list(Path(temp.name).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
