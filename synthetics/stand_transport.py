"""Bounded Stand 0.3.1 request/reply. Never start an app or retry."""
import json
import os
import socket
import stat
import sys
import time
from pathlib import Path

_ENABLED = False
_TIMEOUT = 2.0
_OK = b"accepted\n"


def transport():
    if _ENABLED and sys.platform == "darwin":
        return Sender(Path.home() / ".stand-ipc")
    return None


def _private(path, mode):
    info = path.lstat()
    return info.st_uid == os.geteuid() and info.st_mode == mode


class Sender:
    def __init__(self, directory):
        self.directory = directory

    def __call__(self, request):
        path = self.directory / "control.sock"
        try:
            if (request.keys() != {"action", "meeting", "home"}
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
