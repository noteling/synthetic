"""Bounded Stand 0.3.1 request/reply. Never start an app or retry."""
import json
import os
import socket
import stat
import sys
import time
from pathlib import Path

_RUNNER = None  # Separate deployment review: (canonical home Path, employee id).
_WINDOWS = None  # Separately reviewed (absolute helper Path, SHA256).
_TIMEOUT = 2.0
_OK = b"accepted\n"


def worker(store):
    """No partial activation. Check the reopened store again before native work."""
    from functools import partial
    from . import zoom_launch, zoom_observer

    if _RUNNER is None or _WINDOWS is None or sys.platform != "darwin":
        return zoom_launch.Meeting()
    home, employee = _RUNNER

    def allowed(current):
        return (home == home.resolve(strict=True) == current.home.resolve(strict=True)
                and employee and current.identity()["id"] == employee)

    if not allowed(store):
        return zoom_launch.Meeting()
    observer = zoom_observer.Observer(partial(zoom_observer.snapshot, *_WINDOWS),
                                      zoom_launch.audio_pinned)
    return zoom_launch.Meeting(Sender(Path.home() / ".stand-ipc", str(home)),
                               allowed=allowed, speech_observer=observer.arm,
                               mic_run=observer.run, recover=zoom_launch.recover)


def _private(path, mode):
    info = path.lstat()
    return info.st_uid == os.geteuid() and info.st_mode == mode


class Sender:
    def __init__(self, directory, home):
        self.home = home
        self.directory = directory

    def __call__(self, request):
        path = self.directory / "control.sock"
        try:
            if (not isinstance(request, dict)
                    or request.get("home") != self.home
                    or request.keys() != {"action", "meeting", "home"}
                    or request["action"] not in ("attend", "end")):
                return False
            data = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
            if (len(data) > 4096
                    or not _private(self.directory, stat.S_IFDIR | 0o700)
                    or not _private(path, stat.S_IFSOCK | 0o600)):
                return False
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                deadline = time.monotonic() + _TIMEOUT

                def bound():
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError
                    peer.settimeout(left)

                bound()
                peer.connect(str(path))
                bound()
                peer.sendall(data)
                peer.shutdown(socket.SHUT_WR)
                reply = b""
                while _OK.startswith(reply):
                    bound()
                    chunk = peer.recv(len(_OK) + 1 - len(reply))
                    if not chunk:
                        return reply == _OK
                    reply += chunk
        except (OSError, ValueError, TypeError, socket.timeout):
            pass
        return False
