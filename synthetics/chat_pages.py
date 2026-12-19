"""Bounded, process-local pagination for Answer Desk. Never cache chat bodies."""
import hashlib
import hmac
import json
import secrets
import threading
from collections import OrderedDict

CAPACITY = 64
SIZE = 100


class NotFound(Exception):
    """Unknown or out-of-scope cursor (404)."""


class Restart(Exception):
    """A valid cursor's snapshot was evicted or is no longer visible (409)."""


def _digest(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).digest()


class Pages:
    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._snapshots = OrderedDict()

    def _token(self, scope, path, nonce, offset):
        data = json.dumps([scope, path, nonce, offset]).encode()
        signature = hmac.new(self._key, data, hashlib.sha256).hexdigest()
        return f"{nonce}_{offset}_{signature}"

    def page(self, scope, path, rows, older=None):
        """Supply the current session digest + principal and fresh authorized rows on EVERY call.

        Preserve the original order on append. Any lost/changed row (including a
        new latest message on the thread index) requires a fresh first page.
        """
        if older is None:
            offset = 0
            if len(rows) > SIZE:
                # Foreground clients poll every two seconds. Reuse an unchanged
                # snapshot within its scope instead of evicting live cursors.
                digest = _digest(rows)
                owner = _digest([scope, path])
                with self._lock:
                    for nonce, (_, saved, binding) in self._snapshots.items():
                        if saved == digest and binding == owner:
                            break
                    else:
                        nonce = secrets.token_hex(16)
                        self._snapshots[nonce] = tuple(row["id"] for row in rows), digest, owner
                        if len(self._snapshots) > CAPACITY:
                            self._snapshots.popitem(last=False)
                    self._snapshots.move_to_end(nonce)
        else:
            try:
                nonce, start, _ = older.split("_")
                offset = int(start)
                if not hmac.compare_digest(older, self._token(scope, path, nonce, offset)):
                    raise NotFound
            except (ValueError, TypeError, AttributeError):
                raise NotFound from None
            with self._lock:
                snapshot = self._snapshots.get(nonce)
            if snapshot is None:
                raise Restart
            ids, digest, _ = snapshot
            current = {row["id"]: row for row in rows}
            try:
                rows = [current[key] for key in ids]
            except KeyError:
                raise Restart from None
            if _digest(rows) != digest:
                raise Restart
        end = offset + SIZE
        token = self._token(scope, path, nonce, end) if end < len(rows) else None
        return dict(path=path, cursor=older, older=token, rows=rows[offset:end])
