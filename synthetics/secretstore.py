"""Host-local credentials. Only a trusted adapter resolves a value, for one home and purpose.

The owner's grants, role memberships and audit live beside the material, outside
employee state. A role here has no relationship to a job title or a model claim.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import uuid

from .ids import EMPLOYEE_ID
from .sqlro import connect_ro

MAX_BYTES = 16384
TELEGRAM = "telegram"
_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_SCHEMA = (
    """CREATE TABLE secrets (
        name TEXT PRIMARY KEY, material TEXT NOT NULL, version INTEGER NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE grants (
        id TEXT PRIMARY KEY, name TEXT NOT NULL REFERENCES secrets(name), scope TEXT NOT NULL,
        subject TEXT NOT NULL, UNIQUE(name, scope, subject))""",
    """CREATE TABLE members (
        id TEXT PRIMARY KEY, role TEXT NOT NULL, subject TEXT NOT NULL, UNIQUE(role, subject))""",
    """CREATE TABLE audit (
        seq INTEGER PRIMARY KEY, at TEXT NOT NULL, action TEXT NOT NULL, details TEXT NOT NULL)""",
)


class SecretError(ValueError):
    """Safe to report to the caller. Never include material or a supplied name."""


class GrantDenied(SecretError):
    """The store is available but no grant matches this credential, home and purpose."""


def checked_name(name):
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise SecretError("Use a public name of 1–64 lowercase letters, digits, dots, dashes or underscores, "
                          "starting with a letter.")
    return name


def gateway_scope(fingerprint):
    if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise SecretError("A pinned gateway configuration is required.")
    return "gateway:" + fingerprint


def _check_scope(scope):
    if scope != TELEGRAM and not (isinstance(scope, str) and re.fullmatch(r"gateway:[0-9a-f]{64}", scope)):
        raise SecretError("Unsupported managed credential purpose.")


def _now():
    return datetime.now(timezone.utc).isoformat()


def _private(path, directory):
    info = path.lstat()
    expected = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not expected or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SecretError("Unsafe secret store. Require an owner-only directory and private regular files, no links.")


def _database_path(create):
    # Fixed location. No employee config, workspace, or command arguments choose a backend path.
    host = Path.home().resolve()
    config = host / ".config"
    root = config / "synthetics-secrets"
    path = root / "store.sqlite3"
    if any((p / "state.sqlite3").exists() for p in (root, *root.parents)):
        raise SecretError("Keep the secret store outside employee homes.")
    owner = host.stat()
    if owner.st_uid != os.getuid() or owner.st_mode & 0o022:
        raise SecretError("The owner's home must belong to this user with no group or other write access.")
    if create:
        config.mkdir(mode=0o700, exist_ok=True)
    parent = config.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise SecretError("The owner's .config must be a real directory with no group or other write access.")
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    _private(root, True)
    if create:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    _private(path, False)
    for suffix in ("-journal", "-wal", "-shm"):
        side = root / (path.name + suffix)
        try:
            _private(side, False)
        except FileNotFoundError:
            pass  # A concurrent writer may finish and unlink the rollback journal.
    return path


@contextmanager
def _transaction(*, create=False, write=True):
    if os.environ.get("SYNTHETICS_SESSION_RUN"):
        raise SecretError("Managed credentials are unavailable inside employee sessions.")
    try:
        path = _database_path(create)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and create:
                for sql in _SCHEMA:
                    db.execute(sql)
                db.execute("PRAGMA user_version=1")
            elif version != 1:
                raise SecretError("Unsupported secret store version.")
            yield db
            db.commit()
    except FileNotFoundError:
        raise SecretError("No local secret store. Use secret create to provision the first credential.") from None
    except (OSError, sqlite3.Error):
        raise SecretError("Local secret store unavailable. Check ownership and permissions.") from None


def _employee(home):
    home = Path(home).resolve()
    if (home / "SEALED.json").exists():
        raise SecretError("A sealed employee cannot use managed credentials.")
    try:
        with closing(connect_ro(home / "state.sqlite3")) as db:
            rows = db.execute("SELECT id, data FROM identity LIMIT 2").fetchall()
            if len(rows) != 1 or not EMPLOYEE_ID.fullmatch(rows[0][0]):
                raise SecretError("An initialized employee is required.")
            employee = rows[0][0]
            identity = json.loads(rows[0][1])
            if not isinstance(identity, dict) or identity.get("id") != employee:
                raise SecretError("Employee identity mismatch.")
            # Even a restore back to the same path with the same employee ID needs new grants.
            restored = db.execute(
                "SELECT at FROM audit WHERE action='satchel.restored' ORDER BY seq DESC LIMIT 1").fetchone()
    except (sqlite3.Error, TypeError, OSError, json.JSONDecodeError):
        raise SecretError("Cannot verify the employee home.") from None
    return dict(employee_id=employee, home=str(home), restored_at=restored[0] if restored else None)


def _subject(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _audit(db, action, **details):
    db.execute("INSERT INTO audit(at,action,details) VALUES (?,?,?)", (_now(), action, json.dumps(details)))
    return details


def put(name, value, *, rotate=False):
    checked_name(name)
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value.encode()) > MAX_BYTES:
        raise SecretError("Supply one nonempty printable line of at most 16 KiB.")
    with _transaction(create=not rotate) as db:
        row = db.execute("SELECT version FROM secrets WHERE name=?", (name,)).fetchone()
        if rotate and not row:
            raise SecretError("No such credential to rotate.")
        if row and not rotate:
            raise SecretError("Credential already exists. Use rotate to keep its grants.")
        version = row[0] + 1 if row else 1
        if rotate:
            db.execute("UPDATE secrets SET material=?, version=?, updated_at=? WHERE name=?",
                       (value, version, _now(), name))
        else:
            db.execute("INSERT INTO secrets VALUES (?,?,?,?)", (name, value, version, _now()))
        return _audit(db, "rotate" if rotate else "create", name=name, version=version)


def remove(name):
    checked_name(name)
    with _transaction() as db:
        if db.execute("SELECT 1 FROM grants WHERE name=?", (name,)).fetchone():
            raise SecretError("Revoke all grants for this credential first.")
        if not db.execute("DELETE FROM secrets WHERE name=?", (name,)).rowcount:
            raise SecretError("No such credential.")
        return _audit(db, "remove", name=name)


def grant(name, scope, *, home=None, role=None):
    checked_name(name)
    _check_scope(scope)
    if (home is None) == (role is None):
        raise SecretError("Choose an employee or an access role.")
    target = _employee(home) if home is not None else dict(role=checked_name(role))
    with _transaction() as db:
        if not db.execute("SELECT 1 FROM secrets WHERE name=?", (name,)).fetchone():
            raise SecretError("No such credential.")
        key = (name, scope, _subject(target))
        row = db.execute("SELECT id FROM grants WHERE name=? AND scope=? AND subject=?", key).fetchone()
        if row:
            return dict(id=row[0], already=True)
        identifier = "grant-" + uuid.uuid4().hex
        db.execute("INSERT INTO grants VALUES (?,?,?,?)", (identifier, *key))
        return _audit(db, "grant", id=identifier, name=name, scope=scope, subject=target)


def add_member(role, home):
    checked_name(role)
    employee = _employee(home)
    with _transaction() as db:
        key = (role, _subject(employee))
        row = db.execute("SELECT id FROM members WHERE role=? AND subject=?", key).fetchone()
        if row:
            return dict(id=row[0], already=True)
        identifier = "member-" + uuid.uuid4().hex
        db.execute("INSERT INTO members VALUES (?,?,?)", (identifier, *key))
        return _audit(db, "add-member", id=identifier, role=role, subject=employee)


def _binding(row):
    return dict(row, subject=json.loads(row["subject"]))


def revoke(identifier):
    with _transaction() as db:
        for table in ("grants", "members"):
            row = db.execute("SELECT * FROM " + table + " WHERE id=?", (identifier,)).fetchone()
            if row:
                db.execute("DELETE FROM " + table + " WHERE id=?", (identifier,))
                return _audit(db, "revoke", **_binding(row))
        raise SecretError("Unknown grant or membership ID.")


def _effective(db, employee):
    subject = _subject(employee)
    subjects = {subject}
    for row in db.execute("SELECT role FROM members WHERE subject=?", (subject,)):
        subjects.add(_subject(dict(role=row[0])))
    return [_binding(g) for g in db.execute("SELECT * FROM grants ORDER BY name, scope, id")
            if g["subject"] in subjects]


def access(home):
    employee = _employee(home)
    with _transaction(write=False) as db:
        return _effective(db, employee)


def inventory():
    with _transaction(write=False) as db:
        public = db.execute("SELECT name, version, updated_at FROM secrets ORDER BY name")
        return dict(secrets=[dict(row) for row in public],
                    grants=[_binding(row) for row in db.execute("SELECT * FROM grants")],
                    members=[_binding(row) for row in db.execute("SELECT * FROM members")])


def history(*, before=None, changes_only=False):
    """Page backwards by sequence so new adapter activity cannot shift earlier pages."""
    query = "SELECT * FROM audit"
    filters, params = [], []
    if before is not None:
        if type(before) is not int or not 1 <= before < 2**63:
            raise SecretError("--before requires a positive audit sequence number.")
        filters.append("seq < ?")
        params.append(before)
    if changes_only:
        filters.append("action NOT IN ('resolve', 'denied')")
    if filters:
        query += " WHERE " + " AND ".join(filters)
    with _transaction(write=False) as db:
        rows = db.execute(query + " ORDER BY seq DESC LIMIT 100", params)
        return [dict(row, details=json.loads(row["details"])) for row in rows]


def resolve(name, home, scope):
    """Adapter use only. Check current authorization and read the current version in one transaction."""
    checked_name(name)
    _check_scope(scope)
    employee = _employee(home)
    with _transaction() as db:
        match = next((g for g in _effective(db, employee) if g["name"] == name and g["scope"] == scope), None)
        row = db.execute("SELECT material, version FROM secrets WHERE name=?", (name,)).fetchone() if match else None
        if row:
            _audit(db, "resolve", name=name, scope=scope, subject=employee, grant=match["id"], version=row["version"])
        else:
            _audit(db, "denied", name=name, scope=scope, subject=employee)
    if not row:
        raise GrantDenied("No matching credential grant for this employee and purpose.")
    return row["material"]
