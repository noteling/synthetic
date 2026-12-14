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
