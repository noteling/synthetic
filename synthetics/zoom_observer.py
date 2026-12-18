"""Public-test Zoom speech observer. Trusted worker ports, never model input."""
from __future__ import annotations

import json
import logging
import subprocess
import time


_LOG = logging.getLogger(__name__)
OUTER_SECONDS = 4
_ID = ("pid", "pid_started", "window_id")


def _require(condition):
    if not condition:
        raise ValueError("unverified Zoom generation")


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def snapshot(path, digest, timeout):
    """Run only the separately built and pinned helpers/zoom-windows binary."""
    from .zoom_launch import pinned_binary

    deadline = time.monotonic() + timeout
    _require(pinned_binary(path, digest))
    result = subprocess.run([str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=_remaining(deadline), check=True)
    return json.loads(result.stdout)


class Observer:
    """Serialized under Meeting.lock. One armed generation, consumed on bind.

    snapshot(timeout) reads [pid, launchDate marker, *CG window IDs on all layers]
    for exactly one Zoom copy. pinned(path) checks the configured executable.
    Noteling baseline success excludes an existing meeting, not other UI.
    Require only one new window, even if that rejects a helper dialog.
    """

    def __init__(self, snapshot, pinned):
        self.snapshot = snapshot
        self.pinned = pinned
        self.bound = None

    def _windows(self, deadline):
        row = self.snapshot(_remaining(deadline))
        _require(type(row) is list and len(row) >= 2
                 and all(type(v) is int and v > 0 for v in row)
                 and len(set(row[2:])) == len(row) - 2)
        return tuple(row[:2]), set(row[2:])

    def arm(self, audio):
        self.bound = self.armed = None
        _require(self.pinned(audio.executable) is True)
        baseline = audio.baseline
        parts = baseline.split(".")
        # prepare requires a successful baseline with exactly one copy.
        # Its kernel start digits are NOT AppKit launchDate. Use the latter
        # only to detect changes between our own independent CG snapshots.
        pid, started = parts[2].split("_")
        old = {int(v) for v in parts[3].split(",") if v}
        origin, prior = self._windows(time.monotonic() + OUTER_SECONDS)
        _require(pid == str(origin[0]) and prior <= old)
        marker = self.armed = object()

        def observe(current):
            _require(self.armed is marker)
            self.armed = None
            _require(current is audio and current.baseline == baseline
                     and current.can_leave is True and current.entry_muted is True)
            process, windows = self._windows(time.monotonic() + OUTER_SECONDS)
            new = windows - old
            _require(process == origin and len(new) == 1)
            generation = (origin[0], started, new.pop())
            # At minimum, the initial audio read and the joined receipt.
            _require(len(audio.entry_ids) >= 2)
            for report in audio.entry_ids:
                self._match(report, generation)
            identity = dict(session=baseline, number=audio.number.decode("ascii"),
                            mode="verified number", continuous=True, exclusive=True)
            self.bound = audio.executable, identity, generation, old, origin
            _LOG.info("speech worker: public test mic deadline native=2s outer=%ss",
                      OUTER_SECONDS)
            return dict(identity, before=0, after=1, unique_new=True,
                        own_launch=True, prompt=True)

        return observe

    def run(self, args, digits, deadline):
        executable, identity, generation, old, origin = self.bound
        if args.count("--baseline") != 1:
            raise ValueError("expected one --baseline")
        index = args.index("--baseline") + 1
        if index >= len(args) or not args[index]:
            raise ValueError("missing --baseline value")
        _require(self.pinned(executable) is True and digits == identity["number"].encode()
                 and args[index] == identity["session"])

        def check():
            process, windows = self._windows(deadline)
            _require(process == origin and windows - old == {generation[2]})

        check()
        # Synchronous run kills and waits on timeout before releasing ownership.
        result = subprocess.run([executable, *args], input=digits, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=_remaining(deadline),
                                check=False)
        report = json.loads(result.stdout)
        _require(type(report) is dict and type(report.get("exit")) is int
                 and report["exit"] == result.returncode)
        if result.returncode:
            return report, None
        check()
        self._match(report, generation)
        _remaining(deadline)
        # _Audio owns strict state_before/state_after and number verification.
        return report, dict(identity, unique=True)

    @staticmethod
    def _match(report, generation):
        _require(all(type(report.get(k)) is int and str(report[k]) == str(value)
                     for k, value in zip(_ID, generation)))
