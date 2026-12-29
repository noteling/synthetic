"""Internal service transaction; not a command or installer."""
from contextlib import ExitStack, contextmanager
import fcntl
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import subprocess
import sys
import time

from . import steward_boot, steward, steward_live as live, steward_review as review
from .steward_review import Refusal, _check

_DIR = steward._READ | os.O_DIRECTORY


def _service(stack, root):
    private = root / ".synthetics-steward"
    path = private / "service"
    before = review._safe(private, True)
    parent = os.open(private, _DIR)
    stack.callback(os.close, parent)
    _check(os.path.samestat(before, os.fstat(parent)), "directory_changed")
    fd = os.open("service", _DIR, dir_fd=parent)
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Refusal("service_busy")
    _check(os.path.samestat(os.fstat(fd), review._safe(path, True)), "directory_changed")
    return fd


def _verify(fd, report):
    # Stage permissions differ; the digest describes the reviewed source mode.
    files = steward._read(None, os.geteuid(), None, staged_fd=fd)
    source = {name: (0o600, data) for name, (_, data) in files.items()}
    _check(steward._digest(source) == report["digest"], "unsafe_stage")


def _stage(service, root, report):
    artifact = report["artifact"]
    _check(re.fullmatch("[a-f0-9]{32}", artifact), "invalid_id")
    try:
        files = steward._read(root, os.geteuid(), artifact)
    except (ValueError, OSError):
        raise Refusal("unsafe_bundle")
    name = secrets.token_hex(16)
    os.mkdir(name, 0o700, dir_fd=service)
    fd = os.open(name, _DIR, dir_fd=service)
    def remove_empty():
        # Never recurse into an unexpected entry. Leave it for owner inspection.
        _check(os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=service, follow_symlinks=False)),
               "unsafe_stage")
        os.rmdir(name, dir_fd=service)

    with ExitStack() as stage:
        stage.callback(os.close, fd)
        stage.callback(remove_empty)
        with ExitStack() as cleanup:
            for leaf, (_, data) in files.items():
                out = os.open(leaf, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                              0o400, dir_fd=fd)
                cleanup.callback(os.unlink, leaf, dir_fd=fd)
                with os.fdopen(out, "wb") as f:
                    f.write(data)
            os.fchmod(fd, 0o500)
            cleanup.callback(os.fchmod, fd, 0o700)
            _verify(fd, report)


def _claim(stack, layout, key, digest, locks):
    _check(review._actor()["owner"], "owner_required")
    root = live._root()
    service = _service(stack, root)
    locks.append(service)
    shown = live.decide(layout, "show", id=key)
    if "error" in shown:
        return shown
    _check(shown["review_digest"] == digest, "review_digest_mismatch")
    _check(shown["status"] == "queued", "spent" if shown["status"] in
           live._OUTCOMES | {"started"} else "not_queued")
    # No stage path or file is needed after comparison. START re-inspects
    # the live source and binds the same report via the review digest.
    _stage(service, root, shown["pins"]["report"])
    _check(os.path.samestat(os.fstat(service),
                            review._safe(root / ".synthetics-steward" / "service", True)),
           "directory_changed")
    return live.decide(layout, "start", id=key, review_digest=digest)


@contextmanager
def claim(layout, *, id, review_digest, _locks=None):
    with ExitStack() as stack:
        try:
            result = _claim(stack, layout, id, review_digest, [] if _locks is None else _locks)
        except Refusal as exc:
            result = live.decide(layout, "preflight", id=id, reason=str(exc))
        except (ValueError, OSError, KeyError, TypeError):
            result = live.decide(layout, "preflight", id=id, reason="unsafe_stage")
        yield result


_TARGET = "Synthetics-meetings"


@contextmanager
def _account(pins):
    root = live._root()
    fd = os.open(root, _DIR)
    try:
        def validate():
            s = os.fstat(fd)
            identity = review._digest([str(root.resolve(strict=True)), s.st_dev, s.st_ino])
            _check(identity == pins["policy"]["account"] and s.st_uid == os.geteuid()
                   and os.path.samestat(s, root.lstat()), "account_changed")
        validate()
        yield fd
        validate()
    finally:
        os.close(fd)


def _observe(fd):
    try:
        s = os.stat(_TARGET, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return live._target_info(s)


def _proof(pins, observed):
    # Correlation, not authentication: no assertion against hostile same-uid code.
    _check(observed is not None, "target_missing")
    _check(pins["target"] is None or observed == pins["target"], "target_changed")
    return live._digest(["meetings.mkdir", live._digest(pins), observed])


def _child(layout, *, id, review_digest):
    result = live.decide(layout, "handoff", id=id, review_digest=review_digest)
    _check(result.get("status") == "handed_off" and result.get("audited") is True,
           "handoff_required")
    pins = result["pins"]
    _check(pins["id"] == id and live._digest(pins) == review_digest, "handoff_mismatch")
    with _account(pins) as fd:
        _check(_observe(fd) == pins["target"], "target_changed")
        if pins["target"] is None:
            # EEXIST (including a concurrent mkdir) is not a successful no-op.
            os.mkdir(_TARGET, 0o700, dir_fd=fd)
        return _proof(pins, _observe(fd))


def _postcheck(pins, proof):
    try:
        with _account(pins) as fd:
            _check(_proof(pins, _observe(fd)) == proof, "postcheck_failed")
    except (OSError, Refusal, RuntimeError):
        return "uncertain"
    return "created" if pins["target"] is None else "unchanged"


_LIMIT = 30
# Installed zip only. No script, interpreter, path or options from the bundle.
# If the parent dies, the inherited service lock must not outlive a hung
# child indefinitely. Arm before checking the archive or importing its code.
_BOOT = f"""
import signal
signal.signal(signal.SIGALRM, signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGALRM])
signal.alarm({_LIMIT})
""" + steward_boot._VERIFY + """
archive, release, runtime, config, key, digest, lock, channel = sys.argv[1:]
os.environ.clear()
os.umask(0o077)
pins = dict(archive=archive, executable=sys.executable, runtime=runtime,
            release=release, config=config)
data = installed(pins)
sys.path.insert(0, archive)
from synthetics.steward_service import child_main
os.write(int(channel), child_main(key, digest, pins, data).encode('ascii'))
"""


def _receive(child, fd, deadline):
    # Keep the leader unreaped until EOF: inherited writers cannot keep the
    # pipe open past the deadline and the process group ID cannot be recycled.
    data = bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while selector.select(max(0, deadline - time.monotonic())):
                block = os.read(fd, 65 - len(data))
                if not block:
                    if child.wait(timeout=max(0, deadline - time.monotonic())) == 0:
                        if time.monotonic() < deadline and re.fullmatch(b"[0-9a-f]{64}", data):
                            return data.decode("ascii")
                    break
                data.extend(block)
                if len(data) > 64:
                    break
    except subprocess.TimeoutExpired:
        pass
    finally:
        if child.returncode is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # macOS answers EPERM when the child has just ended and isn't reaped yet; wait() reaps it
            child.wait(timeout=2)


def _launch(pins, service):
    policy = pins["policy"]
    archive = live._root() / ".synthetics-steward" / "release.zip"
    deadline = time.monotonic() + min(_LIMIT, pins["timeout_seconds"])
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as source:
        try:
            child = subprocess.Popen(
                [str(Path(sys.executable).resolve(strict=True)), "-I", "-S", "-B", "-c", _BOOT, str(archive),
                 policy["release"], policy["python"], policy["config"], pins["id"],
                 live._digest(pins), str(service), str(writer)],
                cwd="/", env={}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, pass_fds=(service, writer), start_new_session=True)
        finally:
            os.close(writer)
        return _receive(child, source.fileno(), deadline)


def run(layout, *, id, review_digest):
    request = dict(id=id, review_digest=review_digest)
    locks = []
    with claim(layout, _locks=locks, **request) as result:
        if result.get("status") != "started" or result.get("audited") is not True:
            return result
        pins = result["pins"]
        outcome = "uncertain"
        try:
            if pins["id"] == id and live._digest(pins) == review_digest:
                proof = _launch(pins, locks[0])
                if proof is not None:
                    outcome = _postcheck(pins, proof)
        except Exception:
            # Do not persist exception strings, paths or output. A failed
            # finish leaves START unresolved, also blocking the next claim.
            pass
        return live.decide(layout, "finish", outcome=outcome, **request)


def recover(layout):
    # The child inherits the flock. Never finalize an orphan while the
    # creator or the isolated child could still be applying its effect.
    with ExitStack() as stack:
        try:
            _check(review._actor()["owner"], "owner_required")
            _service(stack, live._root())
            return live.decide(layout, "recover")
        except Refusal as exc:
            return dict(error=str(exc), audited=False)
        except OSError:
            return dict(error="unsafe_service", audited=False)
