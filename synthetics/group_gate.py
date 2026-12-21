"""Group contract side only. Owner provisioning requires stopped, drained
Desk and workers; other policy/identity writers must stay stopped while
enabled. Disable first, under this gate. No lock held during inference.
"""
import fcntl
import json
import os
import re
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path

from . import chat_history, desk_enrollment, desk_policy
from .answer_desk import _write_private
from .group_ledger import Denied, Ledger, _require
from .store import ChannelError, SESSION_ENV, Store, read_credential_file


def _private(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600)


def _read(path):
    _private(path)
    return json.loads(path.read_text("utf8"), object_pairs_hook=desk_enrollment._unique)


@contextmanager
def _gate(root, *, provision=False):
    try:
        _require(not os.environ.get(SESSION_ENV) and desk_policy.legacy())
        state = Path(root).resolve(strict=True) / "answer-desk"
        info = state.lstat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                 and stat.S_IMODE(info.st_mode) == 0o700)
        lock = state / ".groups-lock"
        if provision and not desk_enrollment._exists(lock):
            lock.touch(mode=0o600, exist_ok=False)
        _private(lock)
        with lock.open("r+b") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield state
    except (ChannelError, OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        raise Denied from None


def _verify(state, grant, *, provision=False):
    enrollment = desk_enrollment.load(state.parent, grant["pin"])
    _require(enrollment and enrollment.human == grant["owner"])
    _require([m.employee for m in enrollment.members] == grant["employees"]
             and len(enrollment.members) >= 2)
    labels = {}
    for member in enrollment.members:
        expected = dict(grant, employee=member.employee)
        path = member.home / "desk-groups.json"
        if not provision:
            _require(_read(path) == expected)
        key_path = state / member.slot
        _private(key_path)
        key = read_credential_file(key_path)
        db = (member.home / "state.sqlite3").lstat()
        _require(stat.S_ISREG(db.st_mode) and db.st_nlink == 1)
        with Store(member.home) as store:
            store._refuse_sealed()
            identity = store.identity()
            _require(identity["id"] == member.employee)
            policy, _ = chat_history._grant(store, key, enrollment.human, member.employee,
                                            (enrollment.generation, member))
            _require(policy.get("compose") is True)
            labels[member.employee] = identity["name"]
    return enrollment, labels


def enable(root, pin, *, owner, employees):
    """Operator supplies company owner and exact ordered pins independently.
    Publish last: interruption leaves inert files, never a partially live grant.
    """
    with _gate(root, provision=True) as state:
        marker = state / "groups.json"
        _require(not desk_enrollment._exists(marker))
        epoch = secrets.token_hex(16)
        grant = dict(version="groups-v1", owner=owner, employees=employees, epoch=epoch, pin=pin)
        enrollment, _ = _verify(state, grant, provision=True)
        path = state / ("groups-" + epoch + ".sqlite3")
        path.touch(mode=0o600, exist_ok=False)
        _private(path)
        with closing(sqlite3.connect(path)) as db:
            Ledger(db, owner, epoch, None, None).initialize()
        for member in enrollment.members:
            _write_private(member.home / "desk-groups.json", dict(grant, employee=member.employee))
        _write_private(marker, grant)
        return epoch


def disable(root):
    """Drain in-flight effects; retain inert ledger and home records."""
    with _gate(root) as state:
        (state / "groups.json").unlink()


@contextmanager
def active(root, pin, human, epoch, pairing):
    with _gate(root) as state:
        _require(re.fullmatch("[0-9a-f]{32}", epoch))
        grant = _read(state / "groups.json")
        _require(grant == dict(version="groups-v1", owner=human, employees=grant["employees"],
                               epoch=epoch, pin=pin))
        _, labels = _verify(state, grant)
        path = state / ("groups-" + epoch + ".sqlite3")
        _private(path)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
            _require(db.execute("PRAGMA user_version").fetchone() == (1,))

            def check(members):
                _require(set(members) <= labels.keys())

            yield Ledger(db, human, epoch, pairing, check), labels
