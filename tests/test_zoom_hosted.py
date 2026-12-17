"""Offline process deaths; the adapter never touches a real meeting."""
import multiprocessing
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, call

from synthetics import zoom_hosted as hosted

BASE = (True, 42, {7})
CHILD = """
import os, signal, sys
from pathlib import Path
from synthetics import zoom_hosted as hosted

root, stop = Path(sys.argv[1]), sys.argv[2]
def checkpoint(name):
    if name == stop:
        os.kill(os.getpid(), signal.SIGKILL)

class Adapter:
    def recover(self, before):
        checkpoint('spent')
        (root / 'effect').touch()
        checkpoint('effect')
        return True

    def clear(self, before):
        checkpoint('checking')
        return True

with hosted.journal(root) as j:
    checkpoint('fresh')
    j.arm((True, 42, {7}))
    checkpoint('armed')
    if stop == 'alive':
        print('ready', flush=True)
        os.close(1)
        import select
        select.select([sys.stdin], [], [], 10)
    j.resume(Adapter())
    checkpoint('closed')
"""


def compete(ticket, entered, release, stage):
    adapter = Mock()
    adapter.recover.return_value = adapter.clear.return_value = True

    def pause(before):
        entered.set()
        return release.wait(15)

    getattr(adapter, stage).side_effect = pause
    raise SystemExit(ticket.resume(adapter))


class Hosted(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / 'run'
        self.root.mkdir()
        self.root.chmod(0o700)
        self.path = self.root / 'fixture.sqlite'
        with closing(sqlite3.connect(str(self.path))) as db:
            db.execute('CREATE TABLE run(id INTEGER PRIMARY KEY, phase, baseline)')
            db.execute("INSERT INTO run VALUES(1,'fresh',NULL)")
            db.commit()
        self.path.chmod(0o600)
        self.port = Mock()
        self.port.recover.return_value = self.port.clear.return_value = True

    def crash(self, stop):
        pin = hosted.Pin(self.root)
        with subprocess.Popen([sys.executable, '-c', CHILD, str(self.root), stop]) as child:
            ticket = pin.reap(child, timeout=10)
            self.assertEqual(child.returncode, -signal.SIGKILL)
        return ticket

    def phase(self):
        with closing(sqlite3.connect(str(self.path))) as db:
            return db.execute('SELECT phase FROM run').fetchone()[0]

    def test_no_dispatch_from_fresh(self):
        self.assertEqual(self.crash('fresh').resume(self.port), 3)
        self.assertEqual(self.phase(), 'fresh')
        self.assertFalse(self.port.mock_calls)

    def test_recovery_once(self):
        ticket = self.crash('armed')

        def recover(before):
            self.observed = self.phase()
            return True

        self.port.recover.side_effect = recover
        self.assertEqual(ticket.resume(self.port), 1)
        self.assertEqual(self.observed, 'spent')
        self.assertEqual(self.phase(), 'closed')
        self.assertEqual(ticket.resume(self.port), 2)
        self.assertEqual(self.port.mock_calls, [call.recover(BASE), call.clear(BASE)])

    def manual(self, stop):
        ticket = self.crash(stop)
        self.assertEqual((self.root / 'effect').exists(), stop == 'effect')
        self.assertEqual(ticket.resume(self.port), 3)
        self.assertEqual(self.phase(), 'spent')
        self.assertFalse(self.port.mock_calls)

    def test_claim_before_call(self):
        self.manual('spent')

    def test_effect_before_evidence(self):
        self.manual('effect')

    def test_checking_observe_only(self):
        ticket = self.crash('checking')
        self.port.clear.side_effect = [1, RuntimeError(), True]
        for _ in range(2):
            self.assertEqual(ticket.resume(self.port), 3)
            self.assertEqual(self.phase(), 'checking')
        self.assertEqual(ticket.resume(self.port), 1)
        self.assertEqual(self.port.mock_calls, [call.clear(BASE)] * 3)

    def test_closed(self):
        self.assertEqual(self.crash('closed').resume(self.port), 2)
        self.assertFalse(self.port.mock_calls)

    def test_unknown_exit(self):
        self.port.recover.return_value = 1
        ticket = self.crash('armed')
        self.assertEqual(ticket.resume(self.port), 3)
        self.assertEqual(ticket.resume(self.port), 3)
        self.assertEqual(self.port.mock_calls, [call.recover(BASE)])
        self.assertEqual(self.phase(), 'spent')

    def test_eof_not_death(self):
        pin = hosted.Pin(self.root)
        with subprocess.Popen([sys.executable, '-c', CHILD, str(self.root), 'alive'],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                self.assertEqual(child.stdout.read(), b'ready\n')
                with self.assertRaises(subprocess.TimeoutExpired):
                    pin.reap(child, timeout=0)
            finally:
                child.kill()
                child.wait()
        self.assertEqual(self.phase(), 'armed')

    def test_racing_owner(self):
        self.race('recover', 'spent')

    def test_locked_until_verified(self):
        self.race('clear', 'checking')

    def race(self, stage, expected):
        ticket = self.crash('armed')
        ctx = multiprocessing.get_context('spawn')
        entered, release = ctx.Event(), ctx.Event()
        peer = ctx.Process(target=compete, args=(ticket, entered, release, stage))
        peer.start()
        try:
            self.assertTrue(entered.wait(10))
            self.assertEqual(self.phase(), expected)
            self.assertEqual(ticket.resume(self.port), 3)
            self.assertFalse(self.port.mock_calls)
        finally:
            release.set()
            peer.join(20)
        self.assertEqual(peer.exitcode, 1)
        self.assertEqual(self.phase(), 'closed')

    def test_missing(self):
        ticket = self.crash('armed')
        self.path.unlink()
        self.assertEqual(ticket.resume(self.port), 3)
        self.assertFalse(self.path.exists())

    def test_replaced(self):
        ticket = self.crash('armed')
        old = self.path.rename(self.root / 'old')
        self.path.write_bytes(old.read_bytes())
        self.path.chmod(0o600)
        self.assertEqual(ticket.resume(self.port), 3)
        self.path.unlink()
        self.path.symlink_to(old)
        self.assertEqual(ticket.resume(self.port), 3)
        self.assertFalse(self.port.mock_calls)

    def test_public_root(self):
        ticket = self.crash('armed')
        self.root.chmod(0o755)
        self.assertEqual(ticket.resume(self.port), 3)
        self.assertFalse(self.port.mock_calls)

    def test_invalid_state(self):
        ticket = self.crash('armed')
        for phase, value in [('bad', '[42,[7]]'), ('armed', None), ('armed', 'oops'),
                             ('armed', '[true,[]]'), ('armed', '[42,[0]]'),
                             ('armed', '[42,[7,7]]'), ('armed', '[42,{}]')]:
            with self.subTest(value=value):
                with closing(sqlite3.connect(str(self.path))) as db:
                    db.execute('UPDATE run SET phase=?, baseline=?', (phase, value))
                    db.commit()
                self.assertEqual(ticket.resume(self.port), 3)
        self.assertFalse(self.port.mock_calls)

    def test_bad_arm_and_rearm(self):
        with hosted.journal(self.root) as run:
            for bad in [(1, 42, set()), (True, 0, set()), (True, 42, []), (True, 42, {True})]:
                with self.assertRaises(ValueError):
                    run.arm(bad)
            run.arm(BASE)
            self.assertEqual(self.phase(), 'armed')
            with self.assertRaises(ValueError):
                run.arm(BASE)

    def test_wrong_run(self):
        ticket = self.crash('armed')
        with closing(sqlite3.connect(str(self.path))) as db:
            db.execute('INSERT INTO run SELECT 2,phase,baseline FROM run')
            db.commit()
        self.assertEqual(ticket.resume(self.port), 3)
        self.assertFalse(self.port.mock_calls)

    def test_replaced_directory(self):
        ticket = self.crash('armed')
        moved = self.root.rename(self.root.with_name(self.root.name + '-moved'))
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o700)
        (moved / self.path.name).rename(self.path)
        moved.rmdir()
        self.assertEqual(ticket.resume(self.port), 3)
        self.assertFalse(self.port.mock_calls)
