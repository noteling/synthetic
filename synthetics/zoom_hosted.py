"""Offline hosted supervisor contract. No live dispatch or launcher.

A trusted outer parent pins an initialized stage-1 journal before launching
its one supervisor, owns the Popen (sole waiter), and can hand the resulting
ticket to recovery processes. Tickets are trusted internal data, not IPC
from the attempt. Loss of the parent or pin requires manual reconciliation.
Assume a local private tree, no hostile same-user writers or rollback.
"""
import fcntl
import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from subprocess import Popen
from typing import Protocol


class Recovery(Protocol):
    """Bound to this run; no join, dispatch or fresh-attempt API."""

    def recover(self, before) -> bool:
        """True only for positive, bound exit evidence (never absence)."""
        ...

    def clear(self, before) -> bool:
        """Independently verify helpers gone and baseline restored."""
        ...


def _identity(path, directory):
    info = path.lstat()
    if directory:
        valid = stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
    else:
        valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or info.st_uid != os.getuid():
        raise ValueError('invalid hosted journal')
    return info.st_dev, info.st_ino


@dataclass(frozen=True, init=False)
class Pin:
    root: Path
    directory: tuple
    database: tuple

    def __init__(self, root):
        if root.resolve(strict=True) != root:
            raise ValueError('expected canonical run directory')
        object.__setattr__(self, 'root', root)
        object.__setattr__(self, 'directory', _identity(root, True))
        object.__setattr__(self, 'database', _identity(root / 'fixture.sqlite', False))

    def reap(self, child: Popen, *, timeout: float):
        """Timeout or wait failure: no ticket. Never infer death from EOF."""
        child.wait(timeout=timeout)
        return _Ticket(self)


@dataclass(frozen=True)
class _Ticket:
    pin: Pin

    def resume(self, adapter: Recovery) -> int:
        try:
            with journal(self.pin.root, self.pin) as run:
                return run.resume(adapter)
        except (Exception, KeyboardInterrupt):
            return 3


@contextmanager
def journal(root, expected=None):
    """Open existing state only. The initial supervisor holds this across
    arm and dispatch; recovery holds it through the last verification.
    """
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pin = Pin(root)
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != pin.directory or (expected and pin != expected):
            raise ValueError('replaced journal')
        uri = (root / 'fixture.sqlite').as_uri() + '?mode=rw'
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db:
            if Pin(root) != pin:
                raise ValueError('journal changed during open')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('PRAGMA fullfsync=ON')
            yield _Run(db)
    finally:
        os.close(fd)


def _baseline(pid, windows):
    if (type(windows) is not list
            or not all(type(i) is int and i > 0 for i in [pid, *windows])
            or sorted(set(windows)) != windows):
        raise ValueError('invalid baseline')
    return True, pid, set(windows)


class _Run:
    def __init__(self, db):
        self.db = db

    def _read(self):
        (key, phase, baseline), = self.db.execute('SELECT id, phase, baseline FROM run')
        if key != 1:
            raise ValueError('wrong run')
        return phase, baseline

    def _move(self, old, new, baseline):
        with self.db:
            changed = self.db.execute(
                'UPDATE run SET phase=?, baseline=? WHERE id=1 AND phase=?',
                (new, baseline, old))
            if changed.rowcount != 1:
                raise ValueError('invalid transition')

    def arm(self, before):
        """Initial supervisor only. Commit before any possible dispatch."""
        gone, pid, windows = before
        if gone is not True or type(windows) is not set or self._read() != ('fresh', None):
            raise ValueError('cannot arm')
        ordered = sorted(windows)
        _baseline(pid, ordered)
        self._move('fresh', 'armed', json.dumps([pid, ordered]))

    def resume(self, adapter):
        """1 verified recovery, 2 already closed, 3 manual. Never attempt."""
        phase, raw = self._read()
        if phase not in ('armed', 'checking', 'closed'):
            return 3
        data = json.loads(raw)
        if type(data) is not list or len(data) != 2:
            return 3
        before = _baseline(*data)
        if phase == 'closed':
            return 2
        if phase == 'armed':
            self._move('armed', 'spent', raw)
            if adapter.recover(before) is not True:
                return 3
            self._move('spent', 'checking', raw)
        if adapter.clear(_baseline(*data)) is not True:
            return 3
        self._move('checking', 'closed', raw)
        return 1
