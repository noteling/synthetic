"""Private inbound Desk snapshots. Caller supplies a trusted home and a generated storage ID.

Neither client names nor public handles are filesystem keys. The caller owns authorization,
quota and transactional references. As elsewhere in Store, the home owner is trusted.
"""
import hashlib
import os
import re
import stat
from contextlib import contextmanager

from .imagefile import MAX_BYTES

_FOLDER = "desk-media"
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _directory(home, key, size, *, create=False, inbox=False):
    folder = "inbox-media" if inbox else _FOLDER
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ValueError("Invalid storage ID.")
    if not 0 < size <= MAX_BYTES:
        raise ValueError("Invalid attachment size.")
    root = os.open(home, _DIR)
    try:
        if create:
            try:
                os.mkdir(folder, 0o700, dir_fd=root)
            except FileExistsError:
                pass
            os.fsync(root)
        directory = os.open(folder, _DIR, dir_fd=root)
    finally:
        os.close(root)
    try:
        _private(os.fstat(directory))
        yield directory
    finally:
        os.close(directory)


def _private(info):
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("Unsafe attachment permissions.")


def write(home, key, data, *, inbox=False):
    """Create exclusively and sync before the caller publishes a reference."""
    with _directory(home, key, len(data), create=True, inbox=inbox) as directory:
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            try:
                remaining = memoryview(data)
                while remaining:
                    count = os.write(fd, remaining)
                    if not count:
                        raise OSError("Attachment write failed.")
                    remaining = remaining[count:]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(directory)
        except BaseException:
            os.unlink(key, dir_fd=directory)
            raise


def read(home, key, size, sha256, *, inbox=False):
    """Verify the actual opened bytes, never return a path to reopen."""
    with _directory(home, key, size, inbox=inbox) as directory:
        fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(fd)
            _private(info)
            if info.st_mode & 0o111 or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PermissionError("Unsafe attachment file.")
            data = bytearray()
            while len(data) <= size:
                chunk = os.read(fd, min(1 << 20, size + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
        finally:
            os.close(fd)
    if len(data) != size or hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("Attachment changed.")
    return bytes(data)
