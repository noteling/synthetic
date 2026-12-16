"""Run-scoped rendezvous for a worker's in-memory browser sessions.

Same local account, not isolation against another process with that account.
One operation per connection; never reconnect/replay on ambiguous completion.
"""
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import tempfile

from .store import Store

_LIMIT = 512 * 1024
_UNKNOWN = "Browser operation interrupted; effect unknown. Do not retry."


def _file(home, run):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run):
        raise ValueError("Invalid browser run.")
    return home / "runs" / (".browser-" + run)


def _packet(value):
    data = json.dumps(value).encode() + b"\n"
    if len(data) > _LIMIT:
        raise ValueError("Browser packet too large.")
    return data


class Client:
    def __init__(self, home, run):
        try:
            home = Path(home).resolve()
            fd = os.open(_file(home, run), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(fd)
                if (info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode)
                        or info.st_mode & 0o077 or info.st_size > 8192):
                    raise ValueError
                data = json.loads(f.read(8192))
            if data["home"] != str(home) or data["run"] != run:
                raise ValueError
            self.address = data.pop("address")
            self.identity = data
        except Exception:
            raise ValueError("Browser worker unavailable.") from None

    def call(self, name, args):
        try:
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(90)
                sock.connect(self.address)
                sock.sendall(_packet(dict(self.identity, name=name, args=args)))
                with sock.makefile("rb") as stream:
                    line = stream.readline(_LIMIT)
                if not line.endswith(b"\n"):
                    raise ValueError
                result = json.loads(line)
                sock.sendall(b"+")
                return result
        except Exception:
            raise ValueError(_UNKNOWN) from None

    def close(self):
        pass  # no persistent connection


class Broker:
    def __init__(self, sessions):
        self.sessions = sessions
        self.home = sessions.store.home
        self.clients = set()
        self.lease = self.path = self.server = self.directory = None

    async def start(self):
        # macOS sockaddr_un cannot accommodate typical employee home paths.
        self.directory = tempfile.TemporaryDirectory(prefix="syn-browser-", dir="/tmp")
        self.address = str(Path(self.directory.name) / "calls")
        try:
            self.server = await asyncio.start_unix_server(self._accept, self.address, limit=_LIMIT)
        except BaseException:
            self.directory.cleanup()
            raise

    async def bind(self, run):
        if self.lease or not self.server:
            raise RuntimeError("Invalid browser worker state.")
        path = _file(self.home, run)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        lease = dict(home=str(self.home), run=run, token=secrets.token_hex(32))
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(_packet(dict(lease, address=self.address)))
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        self.path, self.lease = path, lease
        return path

    async def revoke(self):
        self.lease = None
        try:
            if self.path:
                self.path.unlink(missing_ok=True)
                self.path = None
        finally:
            clients = tuple(self.clients)
            for writer, _ in clients:
                writer.close()
            await asyncio.gather(*(task for _, task in clients))

    async def close(self):
        if self.server:
            self.server.close()
            try:
                await self.revoke()
                await self.server.wait_closed()
            finally:
                self.directory.cleanup()
                self.server = None

    def _accept(self, reader, writer):
        if not self.lease or len(self.clients) >= 8:
            writer.close()
            return
        task = asyncio.create_task(self._handle(reader, writer, self.lease))
        item = (writer, task)
        self.clients.add(item)
        task.add_done_callback(lambda _: self.clients.discard(item))

    async def _handle(self, reader, writer, lease):
        try:
            line = await asyncio.wait_for(reader.readuntil(b"\n"), 5)
            data = json.loads(line)
            name, args = data.pop("name"), data.pop("args")
            if (data != lease or self.lease is not lease
                    or name not in ("browser_session_request", "browser_session")
                    or not isinstance(args, dict)):
                return
            from .mcp import METHODS, validate_arguments
            validate_arguments(METHODS[name], args)
            store = Store(self.home, run_id=lease["run"])
            try:
                await self._exchange(reader, writer, lease, store, name, args)
            finally:
                store.close()
        except Exception:
            # Never echo frame contents, Store or driver errors.
            pass
        finally:
            writer.close()

    async def _exchange(self, reader, writer, lease, store, name, args):
        def valid():
            return self.lease is lease and not writer.is_closing() and not reader.at_eof()

        op = asyncio.create_task(self.sessions.worker_call(store, valid, name, args))
        peer = asyncio.create_task(reader.read(1))
        acknowledged = False
        try:
            await asyncio.wait((op, peer), timeout=85, return_when=asyncio.FIRST_COMPLETED)
            if not op.done() or peer.done() or not valid():
                return
            writer.write(_packet(op.result()))
            await asyncio.wait_for(writer.drain(), 2)
            acknowledged = await asyncio.wait_for(peer, 2) == b"+"
        finally:
            for task in (op, peer):
                if not task.done():
                    task.cancel()
            result, _ = await asyncio.gather(op, peer, return_exceptions=True)
            if (not acknowledged and isinstance(result, dict)
                    and (result.get("status") == "dispatched" or args.get("action") == "next_meeting")):
                self.sessions.sessions[args["session"]].uncertain = True
