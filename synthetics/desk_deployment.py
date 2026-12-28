"""What a deployment adds to Desk, and the two things every such addition needs (docs/answer-desk.md).

`ROOT/answer-desk/deployment.json` is the owner's own file: {"v": 1, "tabs": [...]}. Each reader takes its own
key. The service reads it once at start, so a running Desk never picks up a command that changed under it.

This is a stop for mistakes, not a boundary against another process of the same OS user.
"""
import json
import os
import signal
import stat
import subprocess
import time

from . import desk_enrollment

CONFIG = "deployment.json"
LOG = "owner-actions.jsonl"
MAX_CONFIG = 1 << 20
HOOK_TIMEOUT = 30


class Invalid(ValueError):
    """The deployment's file is wrong. The text names the problem for the owner; it never quotes a value."""


class HookFailed(Exception):
    """The command gave no usable answer. What it did before that is unknown to Desk."""


def _refuse_constant(_):
    raise ValueError("not a JSON number")


def strict(raw, number=None):
    """JSON without the parts that would not survive being read and written again. ``number`` reads a decimal."""
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=desk_enrollment._unique,
                          parse_constant=_refuse_constant, parse_float=number)
    except RecursionError:
        raise ValueError("nested too deeply") from None


def read_owned(path, limit):
    """The bytes and mode of a plain file of this user. A missing file raises FileNotFoundError."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fh:
        info = os.fstat(fh.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("not a plain file of this user")
        raw = fh.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("too large")
    return raw, stat.S_IMODE(info.st_mode)


def load(state):
    """The whole config, or {} when the deployment registered nothing."""
    try:
        raw, mode = read_owned(state / CONFIG, MAX_CONFIG)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise Invalid("%s can't be used: %s" % (CONFIG, getattr(error, "strerror", None) or error)) from None
    if mode & 0o022:
        raise Invalid("%s must not be writable by group or others (chmod 600)" % CONFIG)
    try:
        doc = strict(raw)
    except ValueError:
        raise Invalid("%s is not valid JSON" % CONFIG) from None
    if not isinstance(doc, dict) or type(doc.get("v")) is not int or doc["v"] != 1:
        raise Invalid("%s must be an object with \"v\": 1" % CONFIG)
    return doc


def command(value):
    """A registered command: a list of arguments, never a shell line, starting with an absolute path."""
    if (not isinstance(value, list) or not value or not all(isinstance(a, str) and "\0" not in a for a in value)
            or not os.path.isabs(value[0])):
        raise Invalid("a command must be a list of texts that starts with an absolute path")
    return tuple(value)


def run(argv, request, timeout=HOOK_TIMEOUT):
    """JSON in, one JSON object out. Anything else, including a late answer, is a failure."""
    try:
        child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
    except (OSError, ValueError):
        raise HookFailed("could not start") from None
    try:
        out, _ = child.communicate(json.dumps(request).encode("ascii"), timeout=timeout)
    except subprocess.TimeoutExpired:
        raise HookFailed("no answer in time") from None
    finally:
        # Also after a normal end: a helper it left behind must not outlive the answer.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        child.wait()
        for pipe in (child.stdin, child.stdout):
            try:
                pipe.close()
            except OSError:  # what a stopped command never read
                pass
    if child.returncode != 0:
        raise HookFailed("ended with an error")
    try:
        answer = strict(out)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise HookFailed("gave no valid answer")
    return answer


def record(folder, human, action, **fields):
    """One line in the owner's log, on disk before this returns. The caller must not act if it raises."""
    line = json.dumps(dict(at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), human=human, action=action, **fields))
    fd = os.open(folder / LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        data = (line + "\n").encode("ascii")
        if os.write(fd, data) != len(data):
            raise OSError("short write")
        os.fsync(fd)
    finally:
        os.close(fd)
