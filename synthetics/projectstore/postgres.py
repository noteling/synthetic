"""Company project backend on Postgres (storage P2, P0 r0 3.2).

Behaviour is ``SqliteProjectBackend``'s, method for method: P2 adds the database, not new rules. The relay process
uses it in company mode (P3); single box keeps one SQLite file per project.

Layout. The tables live in the schema `projects` of the relay's own database (never a business database), next to
the relay's schema `relay`, with the relay's two roles:
- relay_owner owns the schema and the tables, runs `migrate`, and does the operator actions (D3): grant, revoke,
  redaction (the only in-place rewrites).
- relay_app, the login relay copies hold, has exactly what the token routes write. After migration 3, table by table:
  - projects: SELECT, and UPDATE of the columns head_seq (an append) and state (the fold) only; UPDATE on a column
    is also what lets it take the row lock (SELECT ... FOR UPDATE). No INSERT: only the owner makes a project (the
    relay CLI opens with create=True); no UPDATE of redact_gen (redaction is the owner's), created_at or name.
  - entries: SELECT, INSERT, except an entry authored ``operator:*`` (migration 2, storage P4c): owner entries
    (company roots, vouches, owner sources) come only from relay_owner, the relay CLI's login.
  - source_bytes, keys: SELECT, INSERT.
  - audit: SELECT, and INSERT of a row whose action is ``append`` only (each append writes its own row in the same
    transaction); grant, revoke, grants_on, import and warrant rows come from the owner.
  - meta: SELECT only (the grants flag); every meta write is an owner action (#255).
  - grants: SELECT.
  - runs_live: SELECT, INSERT, UPDATE (the /v1/runs lease routes).
  No DELETE anywhere and no UPDATE on entries, source bytes, keys or audit: a stolen app login can add to a log but
  not rewrite or erase it, turn grant checks off, or make a project.
Every table carries tenant_id and has Row Level Security on the transaction's `relay.tenant` setting (as the relay
does), FORCEd so that it binds relay_owner, the tables' owner, during operator actions too; every query also
filters on tenant_id and project.

Writes. ``begin()`` opens a transaction and locks the project's row in `projects` (SELECT ... FOR UPDATE): appends
to one project serialise, appends to other projects do not. The materialised fold is one column of that row
(``projects.state``), so replacing it is an UPDATE. ``head_seq`` is kept on the row too.

Opening refuses a database whose migrations are behind, newer or changed; only the owner runs ``migrate`` (the error
says so: "run `migrate` with the owner login").
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from .base import ProjectBackend

try:
    import psycopg
    from psycopg.pq import TransactionStatus
except ImportError:  # single box stays stdlib only
    psycopg = None
    TransactionStatus = None

SCHEMA = "projects"
OWNER_ROLE = "relay_owner"
APP_ROLE = "relay_app"
BODY_ENC = "json-v1"
# pg_advisory_xact_lock key for migrate: owners migrating at once take turns. Apart from the relay's key.
LOCK_KEY = 0x70726F6A73  # "projs"

# Run once per database by its administrator, after the relay's BOOTSTRAP_SQL (roles and database exist).
BOOTSTRAP_SQL = (
    "CREATE SCHEMA projects AUTHORIZATION relay_owner",
)

TABLES = ("projects", "entries", "source_bytes", "keys", "audit", "meta", "grants", "runs_live")


class SchemaError(Exception):
    """The database's recorded migrations do not match this code, or this login may not do what was asked."""


def _policy(table):
    return ("CREATE POLICY tenant_only ON %s USING (tenant_id = current_setting('relay.tenant', true)) "
            "WITH CHECK (tenant_id = current_setting('relay.tenant', true))" % table)


MIGRATIONS = (
    (1, "project memory tables; RLS; relay_app rights (no DELETE, no rewrite of the log)", (
        "CREATE TABLE projects (tenant_id text NOT NULL, name text NOT NULL, created_at timestamptz NOT NULL, "
        "head_seq bigint NOT NULL DEFAULT 0, redact_gen integer NOT NULL DEFAULT 0, state text, "
        "PRIMARY KEY (tenant_id, name))",
        "CREATE TABLE entries (tenant_id text NOT NULL, project text NOT NULL, seq bigint NOT NULL, id text NOT NULL, "
        "batch text NOT NULL, kind text NOT NULL, author text NOT NULL, run text, at text NOT NULL, "
        "body text NOT NULL, body_enc text NOT NULL DEFAULT 'json-v1', PRIMARY KEY (tenant_id, project, seq), "
        "UNIQUE (tenant_id, project, id), FOREIGN KEY (tenant_id, project) REFERENCES projects (tenant_id, name))",
        "CREATE INDEX entries_kind ON entries (tenant_id, project, kind, seq)",
        "CREATE INDEX entries_author ON entries (tenant_id, author, at)",
        "CREATE TABLE source_bytes (tenant_id text NOT NULL, project text NOT NULL, id text NOT NULL, "
        "bytes bytea NOT NULL, PRIMARY KEY (tenant_id, project, id), "
        "FOREIGN KEY (tenant_id, project) REFERENCES projects (tenant_id, name))",
        "CREATE TABLE keys (tenant_id text NOT NULL, project text NOT NULL, key text NOT NULL, payload text NOT NULL, "
        "ids text NOT NULL, PRIMARY KEY (tenant_id, project, key), "
        "FOREIGN KEY (tenant_id, project) REFERENCES projects (tenant_id, name))",
        "CREATE TABLE audit (tenant_id text NOT NULL, project text NOT NULL, "
        "seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, at text NOT NULL, action text NOT NULL, "
        "detail text NOT NULL, FOREIGN KEY (tenant_id, project) REFERENCES projects (tenant_id, name))",
        "CREATE TABLE meta (tenant_id text NOT NULL, project text NOT NULL, k text NOT NULL, v text NOT NULL, "
        "PRIMARY KEY (tenant_id, project, k), FOREIGN KEY (tenant_id, project) REFERENCES projects (tenant_id, name))",
        "CREATE TABLE grants (tenant_id text NOT NULL, project text NOT NULL, employee text NOT NULL, "
        "mode text NOT NULL, granted_by text NOT NULL, at text NOT NULL, PRIMARY KEY (tenant_id, project, employee), "
        "FOREIGN KEY (tenant_id, project) REFERENCES projects (tenant_id, name))",
        "CREATE TABLE runs_live (tenant_id text NOT NULL, employee text NOT NULL, run text NOT NULL, "
        "host text NOT NULL, started_at timestamptz NOT NULL, lease_until timestamptz NOT NULL, "
        "ended_at timestamptz, PRIMARY KEY (tenant_id, run))",
    ) + tuple("ALTER TABLE %s ENABLE ROW LEVEL SECURITY" % t for t in TABLES)
      + tuple("ALTER TABLE %s FORCE ROW LEVEL SECURITY" % t for t in TABLES)
      + tuple(_policy(t) for t in TABLES) + (
        "GRANT USAGE ON SCHEMA projects TO relay_app",
        "GRANT SELECT, INSERT ON entries, source_bytes, keys, audit TO relay_app",
        "GRANT SELECT, INSERT, UPDATE ON projects, meta, runs_live TO relay_app",
        "GRANT SELECT ON grants TO relay_app",
    )),
    (2, "P4c finding (a): relay_app may not insert an owner-authored (operator:*) entry", (
        "CREATE POLICY app_not_owner ON entries AS RESTRICTIVE FOR INSERT TO relay_app "
        "WITH CHECK (author NOT LIKE 'operator:%')",
    )),
    (3, "#255 (P5c): relay_app may not make a project, write meta, bump redact_gen or write a non-append audit row", (
        # Revoking UPDATE on the table also revokes its column grants, so the column grant comes after.
        "REVOKE INSERT, UPDATE ON projects FROM relay_app",
        "GRANT UPDATE (head_seq, state) ON projects TO relay_app",
        "REVOKE INSERT, UPDATE ON meta FROM relay_app",
        "CREATE POLICY app_audit_append ON audit AS RESTRICTIVE FOR INSERT TO relay_app "
        "WITH CHECK (action = 'append')",
    )),
)


def migration_sha(statements) -> str:
    return hashlib.sha256("\n;\n".join(statements).encode("utf-8")).hexdigest()


def _require_driver():
    if psycopg is None:
        raise RuntimeError("the Postgres project backend needs psycopg 3 (the relay's requirements-postgres.txt)")


def _now():
    return datetime.now(timezone.utc)


class PostgresProjectBackend(ProjectBackend):
    """One project of one tenant on Postgres. One connection per backend (a ProjectStore is opened per request).

    conninfo: a libpq connection string (the password, if any, from PGPASSFILE, never in code). create=True makes
    the project's lock row if it does not exist (the single-box opener creates the file the same way).
    migrating=True opens a database whose migrations are behind (for ``migrate``)."""

    def __init__(self, conninfo: str, tenant: str, project: str, *, create: bool = False, migrating: bool = False):
        _require_driver()
        if not tenant or not project:
            raise ValueError("tenant and project are required")
        self.tenant = tenant
        self.project = project
        self.conn = None
        try:
            self.conn = psycopg.connect(conninfo, autocommit=True)
            # pg_temp last: a temporary table can never shadow a project table.
            self.conn.execute("SELECT set_config('search_path', 'projects, pg_temp', false)")
            applied = self._applied()
            self._check(applied)
            missing = [v for v, _n, _s in MIGRATIONS if v not in applied]
            if missing and not migrating:
                raise SchemaError("database is at project schema version %d, this engine needs %d; run `migrate` "
                                  "with the owner login" % (max(applied) if applied else 0, MIGRATIONS[-1][0]))
            if create and not missing:
                self._q("INSERT INTO projects (tenant_id, name, created_at) VALUES (%s, %s, %s) "
                        "ON CONFLICT DO NOTHING", (tenant, project, _now()))
        except BaseException:
            self.close()  # a refused database leaves no connection open
            raise

    def __repr__(self):  # never the connection string: it may hold a password
        return "<PostgresProjectBackend %s/%s>" % (self.tenant, self.project)

    # ---- migrations -----------------------------------------------------------------------------
    def _applied(self) -> dict:
        conn = self.conn
        # Before migration 1 grants it, relay_app has no USAGE on the schema and cannot even look: not migrated.
        if not conn.execute("SELECT has_schema_privilege(%s, 'USAGE')", (SCHEMA,)).fetchone()[0]:
            return {}
        if conn.execute("SELECT to_regclass('projects.schema_migrations')").fetchone()[0] is None:
            return {}
        return {r[0]: r[1] for r in conn.execute("SELECT version, sha256 FROM projects.schema_migrations")}

    @staticmethod
    def _check(applied: dict) -> None:
        known = {v: migration_sha(stmts) for v, _name, stmts in MIGRATIONS}
        for version, sha in sorted(applied.items()):
            if version not in known:
                raise SchemaError("database has project migration %d, which this engine does not know" % version)
            if known[version] != sha:
                raise SchemaError("project migration %d in the database differs from this engine's" % version)

    @property
    def is_owner(self) -> bool:
        row = self.conn.execute("SELECT pg_get_userbyid(nspowner) = current_user FROM pg_namespace "
                                "WHERE nspname = %s", (SCHEMA,)).fetchone()
        return bool(row and row[0])

    def migrate(self) -> list[int]:
        """Apply the missing migrations, each in its own transaction under an advisory lock. Owner only."""
        if not self.is_owner:
            raise SchemaError("only the owner role (%s) runs migrate" % OWNER_ROLE)
        conn = self.conn
        done = []
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
            conn.execute("CREATE TABLE IF NOT EXISTS projects.schema_migrations (version int PRIMARY KEY, "
                         "name text NOT NULL, sha256 text NOT NULL, applied_at timestamptz NOT NULL)")
            conn.execute("GRANT SELECT ON projects.schema_migrations TO relay_app")  # copies check on open
        for version, name, statements in MIGRATIONS:
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
                applied = self._applied()  # under the lock: two owners migrating at once apply it once
                self._check(applied)
                if version in applied:
                    continue
                for statement in statements:
                    conn.execute(statement)
                conn.execute("INSERT INTO projects.schema_migrations (version, name, sha256, applied_at) "
                             "VALUES (%s, %s, %s, %s)", (version, name, migration_sha(statements), _now()))
                done.append(version)
        return done

    def schema_version(self) -> int:
        applied = self._applied()
        return max(applied) if applied else 0

    def schema_state(self) -> dict:
        """Corp deploy CD4 (Codex's CD2 ruling 1): the public read the relay's /v1/health needs, instead of the
        private _applied(). {"version": highest applied migration (0 when none), "missing": this engine's migrations
        the database has not applied, ascending}. Read-only; takes no lock."""
        applied = self._applied()
        return {"version": max(applied) if applied else 0,
                "missing": sorted(v for v, _name, _stmts in MIGRATIONS if v not in applied)}

    # ---- connection and transactions ----------------------------------------------------------
    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    @property
    def in_transaction(self) -> bool:
        return self.conn is not None and self.conn.info.transaction_status != TransactionStatus.IDLE

    def _set_tenant(self) -> None:
        self.conn.execute("SELECT set_config('relay.tenant', %s, true)", (self.tenant,))

    def begin(self) -> None:
        self.conn.execute("BEGIN")
        try:
            self._set_tenant()
            row = self.conn.execute("SELECT 1 FROM projects WHERE tenant_id = %s AND name = %s FOR UPDATE",
                                    (self.tenant, self.project)).fetchone()
            if row is None:
                raise LookupError("unknown_project: %s" % self.project)
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    def commit(self) -> None:
        self.conn.execute("COMMIT")

    def rollback(self) -> None:
        self.conn.execute("ROLLBACK")

    def _q(self, sql: str, args: tuple = ()):
        """Run one statement: inside the open write transaction, or in its own transaction with the tenant set
        (RLS needs ``relay.tenant``, which set_config(..., true) scopes to a transaction). Returns all rows, or []
        for a statement without a result."""
        if self.in_transaction:
            cur = self.conn.execute(sql, args)
            return cur.fetchall() if cur.description else []
        with self.conn.transaction():
            self._set_tenant()
            cur = self.conn.execute(sql, args)
            return cur.fetchall() if cur.description else []

    def _one(self, sql: str, args: tuple = ()):
        rows = self._q(sql, args)
        return rows[0] if rows else None

    # ---- run fence: the run register is runs_live in the same database, read inside the write transaction. The
    # row is locked FOR SHARE, so a run's end (an UPDATE of the row) waits for an append that saw it running.
    def fence_open(self, fence) -> None:
        self._fence = fence

    def fence_close(self) -> None:
        self._fence = None

    def fence_run_status(self, run: str) -> str | None:
        row = self._one("SELECT ended_at IS NOT NULL, lease_until > now() FROM runs_live "
                        "WHERE tenant_id = %s AND run = %s FOR SHARE", (self.tenant, run))
        if row is None:
            return None
        ended, live = row
        if ended:
            return "ended"
        return "running" if live else "expired"

    # ---- entries and source bytes ---------------------------------------------------------------
    def head_seq(self) -> int:
        row = self._one("SELECT head_seq FROM projects WHERE tenant_id = %s AND name = %s",
                        (self.tenant, self.project))
        return 0 if row is None else row[0]

    def entries(self, as_of: int | None = None) -> list[dict]:
        sql = ("SELECT seq, id, batch, kind, author, run, at, body FROM entries "
               "WHERE tenant_id = %s AND project = %s")
        args: tuple = (self.tenant, self.project)
        if as_of is not None:
            sql += " AND seq <= %s"
            args += (as_of,)
        rows = self._q(sql + " ORDER BY seq", args)
        return [{"seq": r[0], "id": r[1], "batch": r[2], "kind": r[3], "author": r[4], "run": r[5],
                 "at": r[6], "body": json.loads(r[7])} for r in rows]

    def entry_raw(self, entry_id: str) -> tuple[str, str] | None:
        row = self._one("SELECT kind, body FROM entries WHERE tenant_id = %s AND project = %s AND id = %s",
                        (self.tenant, self.project, entry_id))
        return None if row is None else (row[0], row[1])

    def last_at(self) -> str | None:
        row = self._one("SELECT at FROM entries WHERE tenant_id = %s AND project = %s ORDER BY seq DESC LIMIT 1",
                        (self.tenant, self.project))
        return None if row is None else row[0]

    def redact_targets(self) -> list[str]:
        return [r[0] for r in self._q("SELECT body::jsonb ->> 'target' FROM entries WHERE tenant_id = %s AND "
                                      "project = %s AND kind = 'redact' ORDER BY seq", (self.tenant, self.project))]

    def insert_entry(self, seq, entry_id, batch, kind, author, run, at, body_text) -> None:
        self._q("INSERT INTO entries (tenant_id, project, seq, id, batch, kind, author, run, at, body, body_enc) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (self.tenant, self.project, seq, entry_id, batch, kind, author, run, at, body_text, BODY_ENC))
        self._q("UPDATE projects SET head_seq = GREATEST(head_seq, %s) WHERE tenant_id = %s AND name = %s",
                (seq, self.tenant, self.project))

    def entry_set_body(self, entry_id: str, body_text: str) -> None:
        self._q("UPDATE entries SET body = %s WHERE tenant_id = %s AND project = %s AND id = %s",
                (body_text, self.tenant, self.project, entry_id))
        self._bump_redact_gen()

    def _bump_redact_gen(self) -> None:
        # P0 3.2 L8: a server cache keyed on (head_seq, redact_gen) drops a project whose bodies were rewritten.
        self._q("UPDATE projects SET redact_gen = redact_gen + 1 WHERE tenant_id = %s AND name = %s",
                (self.tenant, self.project))

    def source_get(self, entry_id: str) -> bytes | None:
        row = self._one("SELECT bytes FROM source_bytes WHERE tenant_id = %s AND project = %s AND id = %s",
                        (self.tenant, self.project, entry_id))
        return None if row is None else bytes(row[0])

    def source_put(self, entry_id: str, data: bytes) -> None:
        self._q("INSERT INTO source_bytes (tenant_id, project, id, bytes) VALUES (%s, %s, %s, %s)",
                (self.tenant, self.project, entry_id, data))

    def source_clear(self, entry_id: str) -> None:
        self._q("UPDATE source_bytes SET bytes = %s WHERE tenant_id = %s AND project = %s AND id = %s",
                (b"", self.tenant, self.project, entry_id))
        self._bump_redact_gen()

    # ---- idempotency keys -----------------------------------------------------------------------
    def key_get(self, key: str) -> tuple[str, str] | None:
        row = self._one("SELECT payload, ids FROM keys WHERE tenant_id = %s AND project = %s AND key = %s",
                        (self.tenant, self.project, key))
        return None if row is None else (row[0], row[1])

    def key_put(self, key: str, payload: str, ids: str) -> None:
        self._q("INSERT INTO keys (tenant_id, project, key, payload, ids) VALUES (%s, %s, %s, %s, %s)",
                (self.tenant, self.project, key, payload, ids))

    def keys_naming(self, entry_id: str) -> list[tuple[str, str]]:
        # The whole quoted id as a plain substring (SQLite uses LIKE; strpos has no wildcards).
        return [(k, p) for k, p in self._q(
            "SELECT key, payload FROM keys WHERE tenant_id = %s AND project = %s AND strpos(ids, %s) > 0 "
            "ORDER BY key", (self.tenant, self.project, json.dumps(entry_id)))]

    def key_set_payload(self, key: str, payload: str) -> None:
        self._q("UPDATE keys SET payload = %s WHERE tenant_id = %s AND project = %s AND key = %s",
                (payload, self.tenant, self.project, key))

    # ---- audit, materialised fold, meta ---------------------------------------------------------
    def audit(self, at: str, action: str, detail: str) -> None:
        self._q("INSERT INTO audit (tenant_id, project, at, action, detail) VALUES (%s, %s, %s, %s, %s)",
                (self.tenant, self.project, at, action, detail))

    def state_rows(self) -> list[tuple[str, str]]:
        row = self._one("SELECT state FROM projects WHERE tenant_id = %s AND name = %s",
                        (self.tenant, self.project))
        if row is None or row[0] is None:
            return []
        return [(n, v) for n, v in json.loads(row[0])]

    def replace_state(self, rows: list[tuple[str, str]]) -> None:
        self._q("UPDATE projects SET state = %s WHERE tenant_id = %s AND name = %s",
                (json.dumps([[n, v] for n, v in rows]), self.tenant, self.project))

    def meta_get(self, k: str) -> str | None:
        row = self._one("SELECT v FROM meta WHERE tenant_id = %s AND project = %s AND k = %s",
                        (self.tenant, self.project, k))
        return None if row is None else row[0]

    def meta_put(self, k: str, v: str) -> None:
        self._q("INSERT INTO meta (tenant_id, project, k, v) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, project, k) DO UPDATE SET v = EXCLUDED.v", (self.tenant, self.project, k, v))

    # ---- grants (writes are operator actions: relay_owner) --------------------------------------
    def grants(self) -> list[tuple[str, str, str, str]]:
        return [tuple(r) for r in self._q(
            "SELECT employee, mode, granted_by, at FROM grants WHERE tenant_id = %s AND project = %s "
            "ORDER BY employee", (self.tenant, self.project))]

    def grant_mode(self, employee: str) -> str | None:
        row = self._one("SELECT mode FROM grants WHERE tenant_id = %s AND project = %s AND employee = %s",
                        (self.tenant, self.project, employee))
        return None if row is None else row[0]

    def grant_put(self, employee: str, mode: str, by: str, at: str) -> None:
        self._q("INSERT INTO grants (tenant_id, project, employee, mode, granted_by, at) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, project, employee) "
                "DO UPDATE SET mode = EXCLUDED.mode, granted_by = EXCLUDED.granted_by, at = EXCLUDED.at",
                (self.tenant, self.project, employee, mode, by, at))

    def grant_del(self, employee: str) -> bool:
        rows = self._q("DELETE FROM grants WHERE tenant_id = %s AND project = %s AND employee = %s RETURNING 1",
                       (self.tenant, self.project, employee))
        return bool(rows)

    def projects(self) -> list[str]:
        """Names of this tenant's projects."""
        return [r[0] for r in self._q("SELECT name FROM projects WHERE tenant_id = %s ORDER BY name",
                                      (self.tenant,))]

    # ---- storage P3: the /v1/project/P/entries route pages the log ---------------------------------------
    def entries_after(self, after: int, limit: int | None = None) -> list[dict]:
        sql = ("SELECT seq, id, batch, kind, author, run, at, body FROM entries "
               "WHERE tenant_id = %s AND project = %s AND seq > %s ORDER BY seq")
        args: tuple = (self.tenant, self.project, after)
        if limit is not None:
            sql += " LIMIT %s"
            args += (limit,)
        return [{"seq": r[0], "id": r[1], "batch": r[2], "kind": r[3], "author": r[4], "run": r[5],
                 "at": r[6], "body": json.loads(r[7])} for r in self._q(sql, args)]


# ---- storage P3: the run register (P0 4) ------------------------------------------------------------------
LEASE_SECONDS = 120  # ruling D2: a short lease the engine renews every 40 s


class RunError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.message = message


class PostgresRunRegister:
    """runs_live of one tenant, for the relay's /v1/runs routes. Times come only from the database's now() (p5):
    a caller's clock never extends a lease. A run belongs to the employee that started it; start and renew of a run
    another employee holds are refused (run_conflict); end is idempotent."""

    _applied = PostgresProjectBackend._applied
    _check = staticmethod(PostgresProjectBackend._check)

    def __init__(self, conninfo: str, tenant: str):
        _require_driver()
        if not tenant:
            raise ValueError("tenant is required")
        self.tenant = tenant
        self.conn = None
        try:
            self.conn = psycopg.connect(conninfo, autocommit=True)
            self.conn.execute("SELECT set_config('search_path', 'projects, pg_temp', false)")
            applied = self._applied()
            self._check(applied)
            if [v for v, _n, _s in MIGRATIONS if v not in applied]:
                raise SchemaError("project schema is not migrated; run `migrate` with the owner login")
        except BaseException:
            self.close()
            raise

    def __repr__(self):
        return "<PostgresRunRegister %s>" % self.tenant

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _q(self, sql: str, args: tuple = ()):
        with self.conn.transaction():
            self.conn.execute("SELECT set_config('relay.tenant', %s, true)", (self.tenant,))
            cur = self.conn.execute(sql, args)
            return cur.fetchall() if cur.description else []

    def _owner(self, run: str):
        rows = self._q("SELECT employee, ended_at IS NOT NULL FROM runs_live WHERE tenant_id = %s AND run = %s",
                       (self.tenant, run))
        return rows[0] if rows else None

    def _refuse(self, employee: str, run: str) -> None:
        row = self._owner(run)
        if row is not None and row[0] != employee:
            raise RunError("run_conflict", "run %s belongs to another employee" % run)
        if row is not None and row[1]:
            raise RunError("run_inactive", "run %s has ended" % run)
        raise RunError("run_inactive", "run %s is not running (its lease expired or it never started)" % run)

    def start(self, employee: str, run: str, host: str) -> dict:
        if not employee or not run:
            raise ValueError("employee and run are required")
        rows = self._q(
            "INSERT INTO runs_live (tenant_id, employee, run, host, started_at, lease_until) "
            "VALUES (%s, %s, %s, %s, now(), now() + make_interval(secs => %s)) "
            "ON CONFLICT (tenant_id, run) DO UPDATE SET lease_until = EXCLUDED.lease_until, host = EXCLUDED.host "
            "WHERE runs_live.employee = EXCLUDED.employee AND runs_live.ended_at IS NULL "
            "RETURNING lease_until", (self.tenant, employee, run, host or "", LEASE_SECONDS))
        if not rows:
            self._refuse(employee, run)
        return {"run": run, "lease_until": rows[0][0].isoformat(), "lease_seconds": LEASE_SECONDS}

    def renew(self, employee: str, run: str) -> dict:
        rows = self._q(
            "UPDATE runs_live SET lease_until = now() + make_interval(secs => %s) WHERE tenant_id = %s AND run = %s "
            "AND employee = %s AND ended_at IS NULL AND lease_until > now() RETURNING lease_until",
            (LEASE_SECONDS, self.tenant, run, employee))
        if not rows:
            self._refuse(employee, run)
        return {"run": run, "lease_until": rows[0][0].isoformat(), "lease_seconds": LEASE_SECONDS}

    def end(self, employee: str, run: str) -> dict:
        rows = self._q("UPDATE runs_live SET ended_at = now() WHERE tenant_id = %s AND run = %s AND employee = %s "
                       "AND ended_at IS NULL RETURNING 1", (self.tenant, run, employee))
        if rows:
            return {"run": run, "ended": True}
        row = self._owner(run)
        if row is not None and row[0] != employee:
            raise RunError("run_conflict", "run %s belongs to another employee" % run)
        # already ended, or never started (a start that never landed): nothing to do, and a retry is a no-op
        return {"run": run, "ended": row is not None, "known": row is not None}

    def status(self, employee: str, run: str) -> str | None:
        rows = self._q("SELECT employee, ended_at IS NOT NULL, lease_until > now() FROM runs_live "
                       "WHERE tenant_id = %s AND run = %s", (self.tenant, run))
        if not rows or rows[0][0] != employee:
            return None
        return "ended" if rows[0][1] else ("running" if rows[0][2] else "expired")
