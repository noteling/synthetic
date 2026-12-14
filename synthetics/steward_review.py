"""Optional local review rehearsal. Never consumed by an executor."""
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import sqlite3
import stat
import sys
import time
from contextlib import ExitStack, contextmanager

from . import authority, roster, remoteproject, steward

_SCHEMA = (
    "CREATE TABLE policy (generation TEXT PRIMARY KEY, body TEXT NOT NULL)",
    "CREATE TABLE requests (id TEXT PRIMARY KEY, pins TEXT NOT NULL, revoked INTEGER NOT NULL)",
    "CREATE TABLE votes (id TEXT, reviewer TEXT, home TEXT, run TEXT, PRIMARY KEY(id, reviewer))",
    "CREATE TABLE audit (utc TEXT, action TEXT, actor TEXT, run TEXT, request TEXT, digest TEXT, reason TEXT)",
)
_EMPLOYEE = r"employee-[0-9a-f]{32}"


class Refusal(Exception):
    pass


def _check(condition, reason):
    if not condition:
        raise Refusal(reason)


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _new_id():
    return secrets.token_hex(16)


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(b"steward-review-v1\0" + _json(value).encode("ascii")).hexdigest()


def _runtime():
    from . import cli
    files = {m.__name__: m.__file__ for m in (cli, authority, roster, steward, sys.modules[__name__])}
    files["python"] = sys.executable
    return {key: hashlib.sha256(Path(path).read_bytes()).hexdigest() for key, path in files.items()}


def _identity(path):
    path = path.resolve(strict=True)
    s = path.stat()
    return _digest([str(path), s.st_dev, s.st_ino])


def _safe(path, directory=False):
    s = path.lstat()
    if directory:
        ok = stat.S_ISDIR(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o700
    else:
        ok = stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and stat.S_IMODE(s.st_mode) == 0o600
    _check(ok and s.st_uid == os.geteuid(), "unsafe_ledger")
    return s


@contextmanager
def _ledger(root, create, *, name="dry.sqlite3", schema=_SCHEMA):
    folder = root / ".synthetics-steward"
    path = folder / name
    with ExitStack() as stack:
        before = _safe(folder, True)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        _check(os.path.samestat(before, os.fstat(fd)), "directory_changed")
        # Serialize sidecar checks as well as creation among cooperating clients.
        deadline = time.monotonic() + 2
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                _check(time.monotonic() < deadline, "ledger_busy")
                time.sleep(.02)

        def directory():
            _check(os.path.samestat(before, _safe(folder, True)), "directory_changed")
            for suffix in ("-journal", "-wal", "-shm"):
                try:
                    os.stat(path.name + suffix, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise Refusal("unexpected_sidecar")

        directory()
        fresh = create and not os.path.lexists(path)
        if fresh:
            new = os.open(path.name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=fd)
            os.close(new)
        original = _safe(path)

        def stable():
            _check(os.path.samestat(original, _safe(path)), "ledger_changed")
            _check(os.path.samestat(before, _safe(folder, True)), "directory_changed")

        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=1, isolation_level=None)
        stack.callback(db.close)
        stable()
        db.execute("PRAGMA trusted_schema=OFF")
        _check(db.execute("PRAGMA journal_mode").fetchone() == ("delete",), "wrong_journal")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        if fresh:
            for sql in schema:
                db.execute(sql)
            db.execute("PRAGMA user_version=1")
        actual = db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid")
        _check(tuple(row[0] for row in actual) == schema and
               db.execute("PRAGMA user_version").fetchone() == (1,), "wrong_schema")
        _check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "corrupt_ledger")
        yield db, fresh, stable
        stable()
        directory()


def _actor():
    try:
        a = authority.actor()
    except authority.AuthorityError:
        raise Refusal("session_not_running")
    if not a["owner"]:
        _check(re.fullmatch(_EMPLOYEE, a["id"]) and re.fullmatch(r"run-[0-9a-f]{32}", a["run"]),
               "invalid_session")
    return a


def _active(home, people):
    roster_people = roster.company_state_for_home(home)["people"]
    for person in people:
        row = roster_people.get(person, {})
        _check(re.fullmatch(_EMPLOYEE, person) and row.get("kind") == "employee"
               and not row.get("retired"), "inactive_employee")


def _context(args, actor, company=None):
    owner = args.steward_command in ("dry-init", "dry-reset")
    _check(actor["owner"] == owner, "owner_required" if owner else "session_required")
    home = Path(args.home if owner else actor["home"]).expanduser().resolve(strict=True)
    root = _identity(home.parent)
    _check(company is None or company == root, "different_company")
    _check(not remoteproject.is_company(home), "remote_company")
    if args.steward_command != "dry-revoke":
        _check(authority.member_home(home, home), "not_active_member")
    if owner:
        _check(2 <= len(args.scope) <= 16 and len(set(args.scope)) == len(args.scope), "invalid_scope")
        _active(home, args.scope)
    return home, root


def _inspect(artifact):
    report = steward.inspect_bundle(artifact, clock=_now)
    if "error" in report:
        raise Refusal(report["error"])
    return report


def _pins(root, policy, author, run, home_hash, key, report):
    return dict(v=1, policy=policy, submitter=author, run=run, submitter_home=home_hash,
                id=key, report=report, contributors=report["claimed_contributors"],
                uid=os.geteuid(), account=_identity(root), timeout_seconds=30, runtime=_runtime())


def _current(root, home, policy, pins, votes):
    _check(policy == pins["policy"], "policy_changed")
    report = _inspect(pins["report"]["artifact"])
    expected = _pins(root, policy, pins["submitter"], pins["run"], pins["submitter_home"],
                     pins["id"], report)
    _check(expected == pins, "pins_changed")
    _active(home, pins["contributors"] + list(votes))
    for reviewer in votes:
        _eligible(pins, reviewer)


def _eligible(pins, who):
    _check(who in pins["policy"]["scope"], "outside_scope")
    _check(who != pins["submitter"] and who not in pins["contributors"], "contributor_conflict")


def _decide(db, args, actor, root, fresh, audit):
    command = args.steward_command
    who = actor["id"]
    policy = None if fresh else json.loads(db.execute(
        "SELECT body FROM policy ORDER BY rowid DESC LIMIT 1").fetchone()[0])
    home, company = _context(args, actor, policy and policy["company"])
    if actor["owner"]:
        _check(command != "dry-init" or fresh, "already_initialized")
        policy = dict(host=_new_id() if fresh else policy["host"], generation=_new_id(),
                      company=company, scope=sorted(args.scope), operation="meetings.mkdir")
        db.execute("INSERT INTO policy VALUES (?,?)", (policy["generation"], _json(policy)))
        audit["digest"] = _digest(policy)
        return dict(policy=policy)

    home_hash = _identity(home)
    if command == "dry-submit":
        _check(args.all_contributors_listed, "contributors_not_attested")
        report = _inspect(args.artifact)
        _check(report["digest"] == args.digest, "bundle_digest_mismatch")
        _check(who in report["claimed_contributors"], "submitter_missing")
        _active(home, report["claimed_contributors"])
        key = _new_id()
        _check(not db.execute("SELECT 1 FROM requests WHERE id=?", (key,)).fetchone(), "id_collision")
        pins = _pins(root, policy, who, actor["run"], home_hash, key, report)
        db.execute("INSERT INTO requests VALUES (?,?,0)", (key, _json(pins)))
        audit.update(request=key, digest=_digest(pins))
        return dict(pins, review_digest=audit["digest"], status="awaiting_reviews")

    key = args.id
    _check(re.fullmatch(r"[a-f0-9]{32}", key), "invalid_id")
    audit["request"] = key
    row = db.execute("SELECT pins, revoked FROM requests WHERE id=?", (key,)).fetchone()
    _check(row, "unknown_id")
    pins, revoked = json.loads(row[0]), row[1]
    _check(pins["id"] == key, "invalid_record")
    digest = audit["digest"] = _digest(pins)
    record = db.execute("SELECT digest FROM audit WHERE request=? AND action='dry-submit' AND reason='ok'",
                        (key,)).fetchall()
    _check(record == [(digest,)], "invalid_record")
    votes = dict(db.execute("SELECT reviewer, home FROM votes WHERE id=?", (key,)))
    if command != "dry-show":
        _check(args.review_digest == digest, "review_digest_mismatch")
    if command == "dry-revoke":
        _check(votes.get(who) == home_hash, "original_reviewer_required")
        db.execute("UPDATE requests SET revoked=1 WHERE id=?", (key,))
        return dict(status="revoked")
    try:
        _check(not revoked, "revoked")
        _current(root, home, policy, pins, votes)
    except Refusal as exc:
        if command != "dry-show":
            raise
        return dict(pins, review_digest=digest, reviewers=sorted(votes), reason=str(exc),
                    status="revoked" if revoked else "stale")
    if command == "dry-approve":
        _check(args.reviewed_provenance_and_effects, "review_not_attested")
        _eligible(pins, who)
        _check(who not in votes, "already_reviewed")
        _check(len(votes) < 2, "quorum_already_met")
        db.execute("INSERT INTO votes VALUES (?,?,?,?)", (key, who, home_hash, actor["run"]))
        votes[who] = home_hash
    quorum = len(votes) == 2
    if command == "dry-verify":
        _check(quorum, "two_reviews_required")
    return dict(pins, review_digest=digest, reviewers=sorted(votes),
                status="quorum" if quorum else "awaiting_reviews",
                reason="two_reviews_recorded" if quorum else "two_reviews_required")


def _commit(db):
    db.commit()


def _transaction(db, args, root, fresh, stable):
    last = db.execute("SELECT utc FROM audit ORDER BY rowid DESC LIMIT 1").fetchone()
    start = _now()
    _check(fresh or (last and start.isoformat() >= last[0]), "clock_rollback")
    audit = dict(actor=None, run=None, request=None, digest=None)
    db.execute("SAVEPOINT decision")
    try:
        actor = _actor()
        audit.update(actor=actor["id"], run=actor.get("run"))
        result = _decide(db, args, actor, root, fresh, audit)
        _check(_actor() == actor, "session_changed")
        end = _now()
        if "report" in result and args.steward_command != "dry-show":
            expiry = dt.datetime.fromisoformat(result["report"]["expires"][:-1] + "+00:00")
            _check(end < expiry, "expired")
    except Refusal as exc:
        if fresh:
            raise
        db.execute("ROLLBACK TO decision")
        result = {"error": str(exc)}
        end = _now()
    _check(end >= start, "clock_rollback")
    db.execute("INSERT INTO audit VALUES (?,?,?,?,?,?,?)",
               (end.isoformat(), args.steward_command, audit["actor"], audit["run"],
                audit["request"], audit["digest"], result.get("error", result.get("reason", "ok"))))
    stable()
    _commit(db)
    return dict(result, audited=True)


def rehearse(args):
    flags = dict(dry_run=True, approved=False, executable=False)
    try:
        uid = os.geteuid()
        root = Path(pwd.getpwuid(uid).pw_dir)
        _check(uid and root.is_absolute() and root.lstat().st_uid == uid
               and stat.S_ISDIR(root.lstat().st_mode), "unsafe_account")
        create = args.steward_command == "dry-init"
        if create and not os.path.lexists(root / ".synthetics-steward" / "dry.sqlite3"):
            _context(args, _actor())
        with _ledger(root, create) as (db, fresh, stable):
            result = _transaction(db, args, root, fresh, stable)
        return dict(flags, **result)
    except Refusal as exc:
        reason = str(exc)
        if reason == "wrong_schema" and args.steward_command == "dry-init":
            flags["recovery"] = "Stop dry clients and preserve the ledger. See docs/steward.md before retrying."
    except Exception:
        # Never echo untrusted paths, evidence or exception text.
        reason = "ledger_or_input_unavailable"
    return dict(flags, audited=False, error=reason, audit_error="audit_not_confirmed")
