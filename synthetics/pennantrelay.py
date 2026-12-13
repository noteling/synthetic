"""Pennant v1 transport. One direct TLS request; retries belong to the queue owner."""
from http.client import HTTPException, HTTPSConnection
import json
import os
import re
import stat
from urllib.parse import urlsplit

# Four 64 KiB requests can expand when the relay ASCII-escapes Unicode.
MAX_REPLY = 2_000_000


class RelayError(Exception):
    def __init__(self, status=None, delay=5):
        self.status, self.delay = status, delay
        super().__init__("Pennant relay error: %s" % (status or "connection or invalid response"))


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _validate(op, reply):
    if not isinstance(reply, dict):
        raise ValueError
    if op == "poll":
        rows = reply.get("items")
        if not isinstance(rows, list) or len(rows) > 4:
            raise ValueError
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"employee", "item", "body"}
                    or not all(isinstance(v, str) and v for v in row.values())
                    or not re.fullmatch("employee-[0-9a-f]{32}", row["employee"])
                    or not re.fullmatch("[a-zA-Z0-9._:-]{1,128}", row["item"])):
                raise ValueError
    elif op == "claim":
        if reply != {"permit": True} or reply["permit"] is not True:
            raise ValueError
    elif "state" not in reply or reply["state"] not in ("pending", "delivered", "rejected", "uncertain"):
        if op != "status" or "state" not in reply or reply["state"] is not None:
            raise ValueError
    return reply


class Relay:
    def __init__(self, server, token_file, role):
        try:
            parts = urlsplit(server)
            if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                    or parts.path not in ("", "/") or parts.query or parts.fragment or parts.port == 0
                    or role not in ("hub", "employee")):
                raise ValueError
            self.host, self.port = parts.hostname, parts.port or 443
            self.path = "/v1/pennant/" + role
            fd = os.open(token_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid()
                        or info.st_size > 4096):
                    raise ValueError
                token = stream.read(4097).decode("ascii").strip()
            kind = "pennant-hub" if role == "hub" else "pennant"
            if not re.fullmatch("rly_" + kind + "_[a-zA-Z0-9_-]+", token):
                raise ValueError
            self._token = token
        except (OSError, ValueError, TypeError, AttributeError):
            raise RelayError("check HTTPS origin and private role token file") from None

    def __call__(self, request):
        data = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
        if len(data) > 65536:
            raise RelayError(413)
        try:
            conn = HTTPSConnection(self.host, self.port, timeout=15)
            try:
                conn.request("POST", self.path, data, {"Authorization": "Bearer " + self._token,
                                                       "Content-Type": "application/json"})
                response = conn.getresponse()
                if response.status != 200:
                    wait = response.getheader("Retry-After") or ""
                    delay = int(wait) if re.fullmatch("[0-9]{1,5}", wait) else 5
                    raise RelayError(response.status, max(5, min(300, delay)))
                raw = response.read(MAX_REPLY + 1)
                if len(raw) > MAX_REPLY or response.length:
                    raise ValueError
                return _validate(request["op"], json.loads(raw.decode(), object_pairs_hook=unique))
            finally:
                conn.close()
        except (HTTPException, OSError, ValueError, RecursionError):
            raise RelayError() from None
