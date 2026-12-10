"""Single-box project backend: one SQLite file per project (the store as it was before storage P1).

The SQL here is the SQL ``projects.py`` ran before the split, statement for statement; the file schema is
unchanged, so existing ``memory.sqlite3`` files open as they are.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from .base import ProjectBackend

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
  seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, batch TEXT NOT NULL, kind TEXT NOT NULL,
  author TEXT NOT NULL, run TEXT, at TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS source_bytes (id TEXT PRIMARY KEY, bytes BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS keys (key TEXT PRIMARY KEY, payload TEXT NOT NULL, ids TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS grants (
  employee TEXT PRIMARY KEY, mode TEXT NOT NULL, granted_by TEXT NOT NULL, at TEXT NOT NULL);
"""


class SqliteProjectBackend(ProjectBackend):
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=10)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    def begin(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")

    def commit(self) -> None:
        self.conn.execute("COMMIT")

    def rollback(self) -> None:
        self.conn.execute("ROLLBACK")

    @property
    def in_transaction(self) -> bool:
        return self.conn.in_transaction

    # ---- run fence: ATTACH the caller's employee Store before BEGIN IMMEDIATE so the write lock is taken on
    # both files; the run-active check and the project write then share one transaction (r6 5.1).
    def fence_open(self, fence) -> None:
        self.conn.execute("ATTACH DATABASE ? AS emp", (str(fence),))

    def fence_close(self) -> None:
        self.conn.execute("DETACH DATABASE emp")

    def fence_run_status(self, run: str) -> str | None:
        row = self.conn.execute("SELECT data FROM emp.runs WHERE id=?", (run,)).fetchone()
        return None if row is None else json.loads(row[0]).get("status")

    # ---- entries and source bytes ---------------------------------------------------------------
    def head_seq(self) -> int:
        return self.conn.execute("SELECT COALESCE(MAX(seq),0) FROM entries").fetchone()[0]

    def entries(self, as_of: int | None = None) -> list[dict]:
        sql = "SELECT seq,id,batch,kind,author,run,at,body FROM entries"
        args: tuple = ()
        if as_of is not None:
            sql += " WHERE seq <= ?"
            args = (as_of,)
        rows = self.conn.execute(sql + " ORDER BY seq", args).fetchall()
        return [{"seq": r[0], "id": r[1], "batch": r[2], "kind": r[3], "author": r[4], "run": r[5],
                 "at": r[6], "body": json.loads(r[7])} for r in rows]

    def entry_raw(self, entry_id: str) -> tuple[str, str] | None:
        row = self.conn.execute("SELECT kind, body FROM entries WHERE id=?", (entry_id,)).fetchone()
        return None if row is None else (row[0], row[1])

    def last_at(self) -> str | None:
        row = self.conn.execute("SELECT at FROM entries ORDER BY seq DESC LIMIT 1").fetchone()
        return None if row is None else row[0]

    def redact_targets(self) -> list[str]:
        return [t for (t,) in self.conn.execute(
            "SELECT json_extract(body,'$.target') FROM entries WHERE kind='redact' ORDER BY seq").fetchall()]

    def insert_entry(self, seq, entry_id, batch, kind, author, run, at, body_text) -> None:
        self.conn.execute("INSERT INTO entries(seq,id,batch,kind,author,run,at,body) VALUES (?,?,?,?,?,?,?,?)",
                          (seq, entry_id, batch, kind, author, run, at, body_text))

    def entry_set_body(self, entry_id: str, body_text: str) -> None:
        self.conn.execute("UPDATE entries SET body=? WHERE id=?", (body_text, entry_id))

    def source_get(self, entry_id: str) -> bytes | None:
        row = self.conn.execute("SELECT bytes FROM source_bytes WHERE id=?", (entry_id,)).fetchone()
        return None if row is None else bytes(row[0])

    def source_put(self, entry_id: str, data: bytes) -> None:
        self.conn.execute("INSERT INTO source_bytes(id,bytes) VALUES (?,?)", (entry_id, data))

    def source_clear(self, entry_id: str) -> None:
        self.conn.execute("UPDATE source_bytes SET bytes=? WHERE id=?", (b"", entry_id))

    # ---- idempotency keys -----------------------------------------------------------------------
    def key_get(self, key: str) -> tuple[str, str] | None:
        row = self.conn.execute("SELECT payload, ids FROM keys WHERE key=?", (key,)).fetchone()
        return None if row is None else (row[0], row[1])

    def key_put(self, key: str, payload: str, ids: str) -> None:
        self.conn.execute("INSERT INTO keys(key,payload,ids) VALUES (?,?,?)", (key, payload, ids))

    def keys_naming(self, entry_id: str) -> list[tuple[str, str]]:
        like = "%" + json.dumps(entry_id) + "%"
        return [(k, p) for k, p in self.conn.execute("SELECT key, payload FROM keys WHERE ids LIKE ?",
                                                     (like,)).fetchall()]

    def key_set_payload(self, key: str, payload: str) -> None:
        self.conn.execute("UPDATE keys SET payload=? WHERE key=?", (payload, key))

    # ---- audit, materialised fold, meta ---------------------------------------------------------
    def audit(self, at: str, action: str, detail: str) -> None:
        self.conn.execute("INSERT INTO audit(at,action,detail) VALUES (?,?,?)", (at, action, detail))

    def state_rows(self) -> list[tuple[str, str]]:
        return [(n, v) for n, v in self.conn.execute("SELECT name,value FROM state").fetchall()]

    def replace_state(self, rows: list[tuple[str, str]]) -> None:
        self.conn.execute("DELETE FROM state")
        for name, value in rows:
            self.conn.execute("INSERT INTO state(name,value) VALUES (?,?)", (name, value))

    def meta_get(self, k: str) -> str | None:
        row = self.conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return None if row is None else row[0]

    def meta_put(self, k: str, v: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta(k,v) VALUES (?,?)", (k, v))

    # ---- grants ---------------------------------------------------------------------------------
    def grants(self) -> list[tuple[str, str, str, str]]:
        return [tuple(r) for r in self.conn.execute(
            "SELECT employee,mode,granted_by,at FROM grants ORDER BY employee").fetchall()]

    def grant_mode(self, employee: str) -> str | None:
        row = self.conn.execute("SELECT mode FROM grants WHERE employee=?", (employee,)).fetchone()
        return None if row is None else row[0]

    def grant_put(self, employee: str, mode: str, by: str, at: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO grants(employee,mode,granted_by,at) VALUES (?,?,?,?)",
                          (employee, mode, by, at))

    def grant_del(self, employee: str) -> bool:
        return self.conn.execute("DELETE FROM grants WHERE employee=?", (employee,)).rowcount > 0
