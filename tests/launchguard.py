"""Suite-level guard: the test suite must never leave real launchd jobs behind.

Tests that install workers or adapters write to a temporary LaunchAgents directory and never call a
live launchctl. If one ever reaches the real ones (on 12-07 a mutant run made a refusal test install
and start four postern adapters that stayed loaded for days), this guard fails the run.

tests/__init__.py takes a snapshot when discovery loads the package and appends GuardTest as the last
test of the run. It compares com.synthetics.* plists in ~/Library/LaunchAgents and com.synthetics.*
labels in `launchctl list` with the snapshot and fails if any were gained. Removals are not failures.
test_service_recovery.py loads real com.synthetics.test.<kind>.p<pid>.<hex> labels and boots them out; a
label whose pid is another process belongs to a concurrent suite and is not counted here.
A real install by someone else during the run would also show up here; the failure message says so.
"""
import os
import subprocess
import unittest
from pathlib import Path

PREFIX = "com.synthetics."
AGENTS_DIR = Path(os.path.expanduser("~")) / "Library" / "LaunchAgents"
LAUNCHCTL = "launchctl"


def agent_plists(agents_dir):
    """Names of com.synthetics.* plists in agents_dir (empty if it does not exist)."""
    try:
        names = os.listdir(agents_dir)
    except FileNotFoundError:
        return frozenset()
    return frozenset(n for n in names if n.startswith(PREFIX) and n.endswith(".plist"))


def loaded_labels(launchctl):
    """com.synthetics.* labels in `launchctl list`, or None where launchctl is unavailable."""
    try:
        out = subprocess.run([launchctl, "list"], capture_output=True, text=True, timeout=30,
                             stdin=subprocess.DEVNULL)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    labels = set()
    for line in out.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and parts[-1].startswith(PREFIX):
            labels.add(parts[-1])
    return frozenset(labels)


def foreign_test_label(label, pid=None):
    """True for a com.synthetics.test.<kind>.p<pid>.<hex> label owned by another process (a concurrent suite)."""
    if not label.startswith(PREFIX + "test."):
        return False
    part = label.split(".")[-2] if label.count(".") >= 4 else ""
    if not (part.startswith("p") and part[1:].isdigit()):
        return False
    return int(part[1:]) != (os.getpid() if pid is None else pid)


def snapshot(agents_dir=None, launchctl=None):
    agents_dir = AGENTS_DIR if agents_dir is None else agents_dir
    launchctl = LAUNCHCTL if launchctl is None else launchctl
    return {"agents_dir": agents_dir, "launchctl": launchctl,
            "plists": agent_plists(agents_dir), "labels": loaded_labels(launchctl)}


def gained(before):
    """What the run added since `before`: (new plists, new loaded labels)."""
    plists = agent_plists(before["agents_dir"]) - before["plists"]
    now = loaded_labels(before["launchctl"])
    labels = frozenset() if now is None or before["labels"] is None else now - before["labels"]
    labels = frozenset(l for l in labels if not foreign_test_label(l))
    return sorted(plists), sorted(labels)


BEFORE = None


class GuardTest(unittest.TestCase):
    """Runs last (tests/__init__.py load_tests)."""

    def test_suite_left_no_new_launchd_jobs(self):
        if BEFORE is None:
            self.skipTest("no snapshot: run through `python3 -m unittest discover`")
        plists, labels = gained(BEFORE)
        self.assertEqual((plists, labels), ([], []),
                         "the test run added real launchd jobs: plists %s in %s, loaded labels %s. "
                         "A test reached the real LaunchAgents or launchctl; remove them with the owner "
                         "(or, if someone installed them during the run, rerun)."
                         % (plists, BEFORE["agents_dir"], labels))
