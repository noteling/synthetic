"""One synchronous, bounded Noteling command stream. No application-level retry here."""
import errno
import json
import os
import select
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager

from . import glance


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous receipt")
    return result


def _invalid(value):
    raise ValueError("invalid JSON number")


def _report(line, fire):
    report = json.loads(line.decode("utf8"), object_pairs_hook=_object, parse_constant=_invalid)
    if not isinstance(report, dict) or type(report.get("exit")) is not int:
        raise ValueError("invalid receipt")
    if fire:
        if report.get("changed") is not None and type(report["changed"]) is not bool:
            raise ValueError("invalid change indicator")
        success = report["exit"] == 0
        if report.get("ok") is not success or report.get("pressed") is not success:
            raise ValueError("inconsistent press receipt")
    return report


def _remaining(deadline):
    delay = deadline - time.monotonic()
    if delay <= 0:
        raise TimeoutError
    return delay


def _reap(process):
    # Only the open wrapper is our child. Closing stdin tells Noteling to exit.
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class _Stream:
    def __init__(self, launcher, stack):
        self.launcher = launcher
        self.stack = stack
        self.process = None
        self.commands = 0
        self.started = self.last = time.monotonic()
        self.sent = False

    def start(self, deadline):
        folder = self.stack.enter_context(tempfile.TemporaryDirectory(prefix="noteling-"))
        src, dst = (os.path.join(folder, name) for name in ("commands", "reports"))
        for path in (src, dst):
            os.mkfifo(path, 0o600)
        self.out = os.open(dst, os.O_RDONLY | os.O_NONBLOCK)
        self.stack.callback(os.close, self.out)
        self.process = subprocess.Popen(
            [self.launcher.opener, "-n", "-g", "-W", "-a", self.launcher.app,
             "--stdin", src, "--stdout", dst, "--stderr", os.devnull, "--args", "--session"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.stack.callback(_reap, self.process)
        while True:
            try:
                self.writer = os.open(src, os.O_WRONLY | os.O_NONBLOCK)
                self.stack.callback(os.close, self.writer)
                return
            except OSError as exc:
                if exc.errno != errno.ENXIO or self.process.poll() is not None:
                    raise
                time.sleep(min(0.01, _remaining(deadline)))

    def exchange(self, args):
        self.sent = False
        deadline = time.monotonic() + self.launcher.timeout
        if self.process is None:
            self.start(deadline)
        elif self.process.poll() is not None or select.select([self.out], [], [], 0)[0]:
            # EOF or an unsolicited line. Neither can answer a new command.
            raise EOFError
        # Do not race a known bound with a fire. Count idle conservatively
        # from dispatch, not receipt. Unexpected early exits are still possible.
        now = time.monotonic()
        if self.commands >= 50 or now - self.started >= 120 or now - self.last >= 30:
            raise EOFError
        self.last = now
        self.commands += 1
        data = memoryview((json.dumps(args) + "\n").encode("ascii"))
        while data:
            if not select.select([], [self.writer], [], _remaining(deadline))[1]:
                raise TimeoutError
            n = os.write(self.writer, data)
            self.sent = True
            data = data[n:]
        line = bytearray()
        while len(line) < 4 * 1024 * 1024:
            if not select.select([self.out], [], [], _remaining(deadline))[0]:
                raise TimeoutError
            chunk = os.read(self.out, 65536)
            if not chunk:
                raise EOFError
            line.extend(chunk)
            if b"\n" in chunk:
                if not line.endswith(b"\n") or line.count(b"\n") != 1:
                    raise ValueError("extra receipt")
                return _report(line, "--fire" in args)
        raise ValueError("oversize receipt")


class _Reader:
    def __init__(self, launcher, stack):
        self.launcher = launcher
        self.stack = stack
        self.stream = None
        self.owner = threading.current_thread()
        self.single = False

    def check_owner(self):
        if self.owner is not threading.current_thread() or glance.session_reader.get() is not self:
            raise glance.GlanceError("busy", "Noteling session outside its synchronous scope.")

    def release(self):
        self.check_owner()
        self.single = True
        self.stack.close()

    def __call__(self, args):
        self.check_owner()
        if self.single or (glance.app_version(self.launcher.app) or ()) < (0, 10, 45):
            self.release()
            if args[0] in ("--read-page", "--find"):
                return glance.LaunchReader.__call__(self.launcher, args)
            return self.launcher(args)
        args = self.launcher.checked(args)
        if self.stream is None:
            self.stack.enter_context(self.launcher._hold())
            self.stream = _Stream(self.launcher, self.stack)
        try:
            return self.stream.exchange(args)
        except (EOFError, OSError, ValueError, RecursionError):
            self.release()
            # open masks Noteling's exit code. Even on a clean-looking
            # bound, a fire with any bytes sent is spent, not retryable.
            if self.stream.sent and "--fire" in args:
                raise glance.GlanceError("no_answer", glance.NO_ANSWER) from None
            return self.launcher._single(args)


@contextmanager
def session(launcher):
    """Single caller only. Leave the scope before waiting for approval or another turn."""
    if glance.session_reader.get() is not None:
        raise glance.GlanceError("busy", "Cannot nest Noteling sessions.")
    with ExitStack() as stack:
        read = _Reader(launcher, stack)
        token = glance.session_reader.set(read)
        try:
            yield read
        finally:
            read.owner = None
            glance.session_reader.reset(token)
