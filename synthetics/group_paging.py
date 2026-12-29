"""Read-only paging for a live group worker. The session process gets
neither cross-home credentials nor an exception to the session guard.
Same account rendezvous, not isolation against a hostile local process.
"""
import json
import os
import re
import secrets
import socket
import socketserver
import stat
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from . import group_turns
from .store import Store


def _lease(home, run):
    if not re.fullmatch(r"run-[0-9a-f]{32}", run):
        raise ValueError
    return Path(home) / "runs" / (".group-" + run)


@contextmanager
def serving(home, run):
    path = _lease(home, run)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    token = secrets.token_hex(32)

    class Reader(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                self.connection.settimeout(3)
                key, before = json.loads(self.rfile.readline(256))
                if key != token or type(before) is not int:
                    return
                with Store(home) as store:
                    page = group_turns.window(store, run, before)
                self.wfile.write(json.dumps(page, ensure_ascii=False).encode())
            except Exception:
                return  # refuse, never transmit a worker exception

    # Short path for macOS sockaddr_un.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="syn-group-") as directory:
        address = directory + "/read"
        with socketserver.UnixStreamServer(address, Reader) as server:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump([address, token], f)
                thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
                thread.start()
                try:
                    yield
                finally:
                    server.shutdown()
                    thread.join()
            finally:
                path.unlink(missing_ok=True)


def read(home, run, before):
    try:
        fd = os.open(_lease(home, run), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_size > 512):
                raise ValueError
            address, token = json.loads(f.read(512))
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(10)
            client.connect(address)
            client.sendall(json.dumps([token, before]).encode() + b"\n")
            with client.makefile("rb") as stream:
                return json.loads(stream.read(1024 * 1024))
    except Exception:
        raise ValueError("Group history unavailable.") from None
