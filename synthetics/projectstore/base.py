"""The row store under one project's memory (storage P1).

Every method reads or writes rows of one project; none of them validates. ``ProjectStore`` holds the rules and
calls these inside ``begin()``/``commit()`` for a write. A write transaction holds the project's lock: appends to
one project serialise (SQLite: BEGIN IMMEDIATE on the project file).

Row shapes: an entry is ``{seq, id, batch, kind, author, run, at, body}`` with ``body`` parsed from its canonical
JSON text; ``entry_raw`` returns the stored text unparsed (redaction hashes those exact bytes).
"""

from __future__ import annotations


class ProjectBackend:
    # ---- connection and transactions ----------------------------------------------------------
    def close(self) -> None:
        raise NotImplementedError

    def begin(self) -> None:
        """Open a write transaction holding the project's lock."""
        raise NotImplementedError

    def commit(self) -> None:
        raise NotImplementedError

    def rollback(self) -> None:
        raise NotImplementedError

    @property
    def in_transaction(self) -> bool:
        raise NotImplementedError

    # ---- run fence (r6 5.1) ---------------------------------------------------------------------
    def fence_open(self, fence) -> None:
        """Make the caller's run register visible to the next write transaction (SQLite: ATTACH its home)."""
        raise NotImplementedError

    def fence_close(self) -> None:
        raise NotImplementedError

    def fence_run_status(self, run: str) -> str | None:
        """Status of ``run`` in the caller's run register, read inside the write transaction; None if unknown."""
        raise NotImplementedError

    # ---- entries and source bytes ---------------------------------------------------------------
    def head_seq(self) -> int:
        raise NotImplementedError

    def entries(self, as_of: int | None = None) -> list[dict]:
        raise NotImplementedError

    def entry_raw(self, entry_id: str) -> tuple[str, str] | None:
        """(kind, stored body text) of one entry, or None."""
        raise NotImplementedError

    def last_at(self) -> str | None:
        raise NotImplementedError

    def redact_targets(self) -> list[str]:
        """Target of every ``redact`` entry, in seq order."""
        raise NotImplementedError

    def insert_entry(self, seq: int, entry_id: str, batch: str, kind: str, author: str, run, at: str,
                     body_text: str) -> None:
        raise NotImplementedError

    def entry_set_body(self, entry_id: str, body_text: str) -> None:
        """Redaction only: rewrite one entry's body in place."""
        raise NotImplementedError

    def source_get(self, entry_id: str) -> bytes | None:
        raise NotImplementedError

    def source_put(self, entry_id: str, data: bytes) -> None:
        raise NotImplementedError

    def source_clear(self, entry_id: str) -> None:
        """Redaction only: empty a source's bytes."""
        raise NotImplementedError

    # ---- idempotency keys -----------------------------------------------------------------------
    def key_get(self, key: str) -> tuple[str, str] | None:
        """(payload, ids JSON) stored for ``key``, or None."""
        raise NotImplementedError

    def key_put(self, key: str, payload: str, ids: str) -> None:
        raise NotImplementedError

    def keys_naming(self, entry_id: str) -> list[tuple[str, str]]:
        """(key, payload) of every key whose result names ``entry_id``."""
        raise NotImplementedError

    def key_set_payload(self, key: str, payload: str) -> None:
        raise NotImplementedError

    # ---- audit, materialised fold, meta ---------------------------------------------------------
    def audit(self, at: str, action: str, detail: str) -> None:
        raise NotImplementedError

    def state_rows(self) -> list[tuple[str, str]]:
        raise NotImplementedError

    def replace_state(self, rows: list[tuple[str, str]]) -> None:
        raise NotImplementedError

    def meta_get(self, k: str) -> str | None:
        raise NotImplementedError

    def meta_put(self, k: str, v: str) -> None:
        raise NotImplementedError

    # ---- grants ---------------------------------------------------------------------------------
    def grants(self) -> list[tuple[str, str, str, str]]:
        """(employee, mode, granted_by, at), sorted by employee."""
        raise NotImplementedError

    def grant_mode(self, employee: str) -> str | None:
        raise NotImplementedError

    def grant_put(self, employee: str, mode: str, by: str, at: str) -> None:
        raise NotImplementedError

    def grant_del(self, employee: str) -> bool:
        """Remove a grant; True if one existed."""
        raise NotImplementedError
