"""Only synthetic evidence; real local supervisor processes."""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from synthetics import _hosted_worker as worker
from synthetics.zoom_hosted import Pin, journal

BASE = (True, 42, {7})
ROOM = 'fixture-A'


def script():
    names = 'start observe invite presence audio_joined mute consent unmute leave'
    return [(name, dict(room=ROOM, action=name, verified=True))
            for name in names.split()]


class Worker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'run'
        self.steps = script()
        self.adapter = Mock()
        self.adapter.recover.return_value = self.adapter.clear.return_value = True
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)

    def launch(self, **kw):
        return worker.attempt(self.root, ROOM, BASE, self.steps, self.adapter, **kw)

    def state(self, phase, count):
        with journal(self.root) as run:
            self.assertEqual(run._read()[0], phase)
            self.assertEqual([r[0] for r in run.db.execute('SELECT name FROM trace ORDER BY rowid')],
                             [s[0] for s in self.steps[:count]])

    def test_complete_and_duplicate(self):
        self.assertEqual(self.launch(), 0)
        self.adapter.recover.assert_not_called()
        self.adapter.clear.assert_called_once_with(Pin(self.root), ROOM, BASE)
        self.assertEqual(self.launch(), 3)
        self.state('closed', 9)

    def test_injected(self):
        self.steps = self.steps[:1] + self.steps[-1:]
        self.assertEqual(self.launch(), 0)
        self.state('closed', 2)

    def test_wrong_room(self):
        self.steps[1][1]['room'] = 'other'
        self.assertEqual(self.launch(), 3)
        self.state('spent', 2)
        self.assertFalse(self.adapter.mock_calls)

    def test_wrong_action(self):
        self.steps[6][1]['action'] = 'presence'
        self.assertEqual(self.launch(), 3)
        self.state('spent', 7)

    def test_unverified(self):
        self.steps[-1][1]['verified'] = 1
        self.assertEqual(self.launch(), 3)
        self.state('spent', 9)
        self.assertFalse(self.adapter.mock_calls)

    def test_plan(self):
        for bad in (self.steps[1:], self.steps[:-1], self.steps * 2,
                    self.steps[:6] + self.steps[7:], [self.steps[0], ('bad', {}), self.steps[-1]]):
            self.assertEqual(worker.attempt(self.root, ROOM, BASE, bad, self.adapter), 3)
            self.assertFalse(self.root.exists())
        for room in (' ', None):
            self.assertEqual(worker.attempt(self.root, room, BASE, self.steps, self.adapter), 3)
            self.assertFalse(self.root.exists())

    def test_armed_crash(self):
        self.assertEqual(self.launch(fault='armed'), 1)
        self.adapter.recover.assert_called_once_with(Pin(self.root), ROOM, BASE)
        self.adapter.clear.assert_called_once_with(Pin(self.root), ROOM, BASE)
        self.state('closed', 0)

    def test_unknown_recovery(self):
        self.adapter.recover.return_value = 1
        self.assertEqual(self.launch(fault='armed'), 3)
        self.state('spent', 0)
        self.adapter.clear.assert_not_called()

    def test_spent_crash(self):
        self.assertEqual(self.launch(fault='during:start'), 3)
        self.state('spent', 1)
        self.assertFalse(self.adapter.mock_calls)

    def test_checking_crash(self):
        self.assertEqual(self.launch(fault='checking'), 1)
        self.state('closed', 9)
        self.adapter.recover.assert_not_called()

    def test_unclear(self):
        self.adapter.clear.return_value = False
        self.assertEqual(self.launch(), 3)
        self.state('checking', 9)
        self.adapter.recover.assert_not_called()

    def test_replaced_before_child(self):
        spawn = subprocess.Popen

        def replace(*args, **kwargs):
            path = self.root / 'fixture.sqlite'
            path.rename(self.root / 'old')
            path.write_bytes((self.root / 'old').read_bytes())
            return spawn(*args, **kwargs)

        with patch.object(worker, 'Popen', replace):
            self.assertEqual(self.launch(), 3)
        self.state('fresh', 0)

    def test_hard_link_before_child(self):
        spawn = subprocess.Popen

        def link(*args, **kwargs):
            os.link(self.root / 'fixture.sqlite', self.root / 'other')
            return spawn(*args, **kwargs)

        with patch.object(worker, 'Popen', link):
            self.assertEqual(self.launch(), 3)
        (self.root / 'other').unlink()
        self.state('fresh', 0)

    def test_hang(self):
        spawn = subprocess.Popen
        children = []

        def record(*args, **kwargs):
            child = spawn(*args, **kwargs)
            children.append(child)
            return child

        def recovered(*args):
            self.assertIsNotNone(children[0].returncode)
            return True

        self.adapter.recover.side_effect = recovered
        start = time.monotonic()
        with patch.object(worker, 'Popen', record):
            self.assertEqual(self.launch(fault='hang', timeout=3), 1)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual(len(children), 1)
        self.assertLess(children[0].returncode, 0)
        self.state('closed', 0)

    def test_reap_failure(self):
        with patch.object(worker, 'Popen') as spawn:
            spawn.return_value.wait.side_effect = subprocess.TimeoutExpired('child', 1)
            self.assertEqual(self.launch(), 3)
            spawn.return_value.kill.assert_called_once()
        self.assertFalse(self.adapter.mock_calls)

    def test_parent_lost(self):
        with patch.object(worker.os, 'getpid', return_value=-1):
            self.assertEqual(self.launch(), 3)
        self.state('fresh', 0)
        self.assertFalse(self.adapter.mock_calls)

    def test_child_deadline(self):
        with patch.object(worker.time, 'clock_gettime', return_value=0):
            self.assertEqual(self.launch(), 3)
        self.state('fresh', 0)

    def test_bad_baseline(self):
        for base in ((1, 42, set()), (True, 42, [])):
            self.assertEqual(worker.attempt(self.root, ROOM, base, self.steps, self.adapter), 3)
            self.assertFalse(self.root.exists())

    def test_expected_on_first_open(self):
        pin = worker._create(self.root)
        import json
        payload = json.dumps([str(self.root), pin.directory, pin.database,
                              ROOM, [42, [7]], self.steps, time.clock_gettime(time.CLOCK_MONOTONIC) + 10,
                              None, os.getpid()])
        with patch.object(worker, 'journal', side_effect=ValueError) as opened:
            with self.assertRaises(ValueError):
                worker._supervise(payload)
            opened.assert_called_once_with(self.root, expected=pin)
