"""Offline only: one trusted parent, one synthetic script, one exact child.

As in zoom_hosted, assume private local storage, retained attempt paths,
no rollback and a sole waiter. Use a canonical, stable path per attempt;
never allocate a new path to retry. Lost parent or state means manual
reconciliation. No launcher, real links, personal data or native commands.
"""
import json
import math
import os
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from subprocess import DEVNULL, Popen, TimeoutExpired

from .zoom_hosted import Pin, journal


@dataclass(frozen=True)
class _Bound:
    """Trusted fixture callbacks must verify exit and clearance independently."""
    pin: Pin
    room: str
    adapter: object

    def recover(self, before):
        return self.adapter.recover(self.pin, self.room, before)

    def clear(self, before):
        return self.adapter.clear(self.pin, self.room, before)


def _create(root):
    if root.parent.resolve(strict=True) != root.parent:
        raise ValueError('canonical parent required')
    root.mkdir(mode=0o700)
    path = root / 'fixture.sqlite'
    path.touch(mode=0o600, exist_ok=False)
    pin = Pin(root)
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE run(id INTEGER PRIMARY KEY, phase, baseline)')
        db.execute('CREATE TABLE trace(name TEXT)')
        db.execute("INSERT INTO run VALUES(1,'fresh',NULL)")
        db.commit()
    return pin


_ACTIONS = {'start', 'observe', 'invite', 'presence', 'audio_joined',
            'mute', 'consent', 'unmute', 'leave'}


def _validate(room, steps):
    # Trusted injected plan, not a product flow. Only single-shot actions;
    # phone confirmation cannot double as fresh unmute consent.
    names = [name for name, row in steps]
    if (type(room) is not str or not room.strip()
            or not names or names[0] != 'start' or names[-1] != 'leave'
            or len(set(names)) != len(names) or not set(names) <= _ACTIONS
            or ('unmute' in names and names[names.index('unmute') - 1] != 'consent')):
        raise ValueError('invalid script')


def _supervise(payload):
    root, directory, database, room, baseline, steps, deadline, fault, parent = json.loads(payload)

    def active():
        return os.getppid() == parent and time.clock_gettime(time.CLOCK_MONOTONIC) < deadline

    root = Path(root)
    pin = Pin(root)
    if pin.directory != tuple(directory) or pin.database != tuple(database):
        return 3
    with journal(root, expected=pin) as run:
        if not active():
            return 3
        pid, windows = baseline
        run.arm((True, pid, set(windows)))
        if fault == 'armed':
            os._exit(3)
        if fault == 'hang':
            time.sleep(30)
        for name, row in steps:
            if not active():
                return 3
            # A crash during ANY simulated effect must not look recoverable.
            phase, raw = run._read()
            if phase != 'armed':
                return 3
            run._move('armed', 'spent', raw)
            with run.db:
                run.db.execute('INSERT INTO trace VALUES(?)', (name,))
            if fault == 'during:' + name:
                os._exit(3)
            # Synthetic attestations only, not a native response schema.
            if (type(row) is not dict or row.get('room') != room
                    or row.get('action') != name or row.get('verified') is not True
                    or not active()):
                return 3
            run._move('spent', 'checking' if name == 'leave' else 'armed', raw)
        if fault == 'checking':
            os._exit(3)
        return 0


_BOOT = """
import sys
sys.path.insert(0, sys.argv[1])
from synthetics._hosted_worker import _supervise
sys.exit(_supervise(sys.argv[2]))
"""


def attempt(root, room, before, steps, adapter, *, timeout=10, fault=None):
    """0 complete, 1 interrupted but cleared, 3 manual. Never reconstruct.

    steps: finite list of (action, synthetic attestation) pairs.
    adapter: bounded, trusted offline callbacks taking (pin, room, before).
    Only the child is timeboxed. fault injects process failures for tests.
    """
    try:
        _validate(room, steps)
        gone, pid, windows = before
        if (gone is not True or type(windows) is not set
                or not math.isfinite(timeout) or timeout <= 0):
            return 3
        pin = _create(root)
        bound = _Bound(pin, room, adapter)
        # macOS Python 3.9 monotonic() has a per-process origin.
        deadline = time.clock_gettime(time.CLOCK_MONOTONIC) + timeout
        payload = json.dumps([str(root), pin.directory, pin.database, room,
                              [pid, sorted(windows)], steps, deadline, fault, os.getpid()])
        child = Popen([sys.executable, '-I', '-c', _BOOT,
                       str(Path(__file__).resolve().parents[1]), payload],
                      stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL)
        try:
            ticket = pin.reap(child, timeout=max(0, deadline - time.clock_gettime(time.CLOCK_MONOTONIC)))
        except (TimeoutExpired, KeyboardInterrupt):
            child.kill()
            ticket = pin.reap(child, timeout=2)
        result = ticket.resume(bound)
        if result == 1 and child.returncode == 0:
            return 0
        return 1 if result == 1 else 3
    except (Exception, KeyboardInterrupt):
        return 3
