"""Internal service transaction; not a command or installer."""
from contextlib import ExitStack, contextmanager
import fcntl
import os
import re
import secrets

from . import steward, steward_live as live, steward_review as review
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
    try:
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
        # Never recurse into an unexpected entry. Leave it for owner inspection.
        _check(os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=service, follow_symlinks=False)),
               "unsafe_stage")
        os.rmdir(name, dir_fd=service)
    finally:
        os.close(fd)


def _claim(stack, layout, key, digest):
    _check(review._actor()["owner"], "owner_required")
    root = live._root()
    service = _service(stack, root)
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
def claim(layout, *, id, review_digest):
    with ExitStack() as stack:
        try:
            result = _claim(stack, layout, id, review_digest)
        except Refusal as exc:
            result = dict(error=str(exc), audited=False)
        except (ValueError, OSError, KeyError, TypeError):
            result = dict(error="unsafe_stage", audited=False)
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
