"""#25 "answer desk": a local page where the human answers an employee's tracked question (docs/answer-desk.md).

Shape (P0 sha 65915708, approved by Codex 2026-11-19 with D1=(b), D2, D3 and C1-C5):
  - A separate process and port (default 8766). Lookout stays GET/HEAD-only and holds no key (D3).
  - An ordinary channel adapter: it never imports the Store or opens SQLite. Every read and write is a
    `synthetics --home H channel …` contract call with the desk's key: `question` (D1) to show the full
    question, `inbound` to submit the answer, `event-status` for the status page. The answer's sender is the
    question's `to` as `channel question` returned it, which is that home's default_human; `routed` is never
    set (C1).
  - Authentication (D2): `answer-desk pair` in the human's own terminal prints a one-time code (5 minutes,
    5 wrong tries kill it, compared in constant time; only a salted hash is on disk). Typing it at /pair sets
    an HttpOnly SameSite=Strict cookie whose SHA-256 alone is stored. Every request checks Host; every POST
    also checks Origin, Sec-Fetch-Site and a per-form HMAC token.
  - Status (C2): submitted / employee read it / outcome, each from a record (inbound result, event-status,
    status.json), never from the HTTP response alone.
  - P2 (P2.md sha 114e1ac1, approved by Codex with D1-D3): a "context, keep the question open" button (a plain
    inbound with in_reply_to = the question, no question_id); a desk journal (answer-desk/submissions.json, IDs
    and states only) so the same form sent again after a lost response reaches the idempotent inbound instead of
    the open check; failures re-render the form with the human's own text; `event-status` gives the question ID
    and finds an unconfirmed submit by its external_id.
The desk never logs, caches or writes a question body, an answer, the key, a cookie or a code.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import (capture, chat_history, chat_pages, desk_blob, desk_content, desk_enrollment, desk_feed, desk_fix,
               desk_policy, desk_settings, lookout, sharedstatus)
from .store import SESSION_ENV

BIND = "127.0.0.1"
DEFAULT_PORT = 8766
SOURCE = "lookout:desk"
COOKIE = "desk"
SESSION_SECONDS = 43200
# The native app asks for this at pairing: it ends after this long without use, and use renews it.
KEEP_SECONDS = 30 * 86400
RENEW_SECONDS = 86400  # rewrite sessions.json at most daily per session, not on every poll
PAIR_SECONDS = 300
PAIR_TRIES = 5
MAX_BODY = 8192
CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
QID = re.compile(r"^question-[0-9a-f]{32}$")
EID = re.compile(r"^event-[0-9a-f]{32}$")
NONCE = re.compile(r"^[0-9a-f]{32}$")
SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
KINDS = ("answer", "context")
# #181 s2: the two buttons of an approval question. The desk sends the record's exact approving reply or "no"; the
# human's typing never becomes the reply, and the store decides exactly as for a typed one (docs/countersign.md).
APPROVAL_KINDS = ("approve", "decline")
DECLINE_TEXT = "no"
JOURNAL_DAYS = 7
JOURNAL_MAX = 200
CONTRACT_TIMEOUT = 60
PEOPLE_LIMIT = 10  # seconds to ask everyone, for the people list or the inbox: the Desk app gives up after 15
# Vesper's #71 L1: a `pending` entry still missing this long after its claim can't be in flight any more (the
# inbound call is bounded by CONTRACT_TIMEOUT), so it settles `lost` and `/` stops looking it up on every view.
LOST_AFTER = 2 * CONTRACT_TIMEOUT
FINAL_CODES = ("conflict", "invalid_state")  # the store's settled refusals; anything else may be sent again
PACKAGE_ROOT = str(Path(__file__).resolve().parents[1])
CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
E = html.escape


UPLOAD_TYPE = "Desk couldn’t read this file; check the format (e.g. PNG) or send as a generic file."
UPLOAD_SIZE = "This file is too large; choose a file of 10 MiB or less."
UPLOAD_CAP = "There isn’t enough attachment space in this chat; remove an older file or try a smaller one."


class Refused(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status = status


class Unavailable(Refused):
    """The session can't be checked right now. Not the same as ended: a client keeps its login and retries."""
    def __init__(self):
        super().__init__(503, "Desk can't check this session right now; try again.")


def refuse_in_session(command):
    if os.environ.get(SESSION_ENV):
        raise SystemExit("answer-desk %s is the human's own operation and is refused inside an employee session "
                         "(%s is set)." % (command, SESSION_ENV))


def state_dir(root):
    path = Path(root) / "answer-desk"
    if path.is_symlink():
        raise ValueError("Unsafe desk state directory.")
    path.mkdir(mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


_STATE_LOCK = threading.Lock()


@contextmanager
def _locked(root):
    """Serialize every read-modify-write of pairing.json and sessions.json: a thread lock for the threaded
    server, plus flock on answer-desk/.lock because `answer-desk pair` and `logout-all` are other processes.
    Without it, concurrent wrong codes each read tries=N and the 5-try cap fails (PR #67 review F1)."""
    with _STATE_LOCK:
        fd = os.open(state_dir(root) / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _write_private(path, value):
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read_private(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- pairing and sessions


def new_code():
    return "-".join("".join(secrets.choice(CODE_ALPHABET) for _ in range(5)) for _ in range(4))


def _owner(home):
    if home.is_symlink() or not SLUG.fullmatch(home.name):
        return None
    try:
        return capture.default_human(home)
    except (OSError, ValueError):
        return None


def _resolve_owner(root, human, manifest):
    try:
        scope = desk_enrollment.load(root, manifest)
    except (OSError, TypeError, ValueError):
        raise SystemExit("Desk enrollment unavailable.") from None
    if scope:
        if human != scope.human or any(_owner(m.home) != human for m in scope.members):
            raise SystemExit("Enrollment owner mismatch.")
    else:
        owners = {_owner(home) for home in lookout.homes(root)}
        owners.discard(None)
        if human is None and len(owners) > 1:
            raise SystemExit("Different home owners; specify --human ID.")
        if human is None and owners:
            human, = owners
        if human not in owners:
            raise SystemExit("No matching default_human for this pairing.")
    return human


def pair(root, now=None, *, human=None, manifest=None, seconds=None):
    """Issue a one-time code under the launcher's exact scope, or legacy owner discovery."""
    desk_policy.require_legacy()
    with _locked(root):
        human = _resolve_owner(root, human, manifest)
        now = time.time() if now is None else now
        code = new_code()
        salt = secrets.token_hex(16)
        _write_private(state_dir(root) / "pairing.json",
                       dict(human=human, manifest=manifest, salt=salt, hash=_sha(salt + code),
                            expires=now + (PAIR_SECONDS if seconds is None else seconds), tries=0))
    return code


def _normal(code):
    return re.sub(r"[^a-z0-9]", "", str(code or "").lower())


def redeem(root, code, now=None, *, manifest=None, keep=False):
    """Check a typed code. Success: a new session cookie value (the pairing is used up). Failure: None; the
    fifth wrong try, an expired pairing or no pairing leaves no pairing, so a new `pair` is needed."""
    if not desk_policy.legacy():
        return None
    with _locked(root):
        return _redeem_locked(root, code, now, manifest, keep)


def _matches(root, manifest, human):
    try:
        scope = desk_enrollment.load(root, manifest)
    except (OSError, TypeError, ValueError):
        return False
    return scope is None or scope.human == human


def _redeem_locked(root, code, now, manifest, keep):
    path = state_dir(root) / "pairing.json"
    pairing = _read_private(path)
    if not pairing or not pairing.get("human"):
        return None
    if pairing.get("manifest") != manifest or not _matches(root, manifest, pairing["human"]):
        return None
    now = time.time() if now is None else now
    if now >= float(pairing.get("expires") or 0):
        path.unlink(missing_ok=True)
        return None
    typed = _normal(code)
    expected = str(pairing.get("hash") or "")
    salt = str(pairing.get("salt") or "")
    if hmac.compare_digest(_sha(salt + "-".join(typed[i:i + 5] for i in range(0, len(typed), 5))), expected):
        path.unlink(missing_ok=True)
        cookie = secrets.token_hex(32)
        try:
            sessions = _sessions(root, now)
        except Unavailable:
            sessions = {}  # the owner's new code replaces a session file nothing can read
        record = dict(expires=now + SESSION_SECONDS, human=pairing["human"], manifest=manifest)
        if keep:
            record.update(expires=now + KEEP_SECONDS, keep=True)
        sessions[_sha(cookie)] = record
        _write_private(state_dir(root) / "sessions.json", dict(sessions=sessions))
        return cookie
    pairing["tries"] = int(pairing.get("tries") or 0) + 1
    if pairing["tries"] >= PAIR_TRIES:
        path.unlink(missing_ok=True)
    else:
        _write_private(path, pairing)
    return None


def _sessions(root, now):
    """The live sessions. A missing file means none (logout-all); one that can't be read says nothing."""
    try:
        sessions = json.loads((state_dir(root) / "sessions.json").read_text(encoding="utf-8"))["sessions"]
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError):
        raise Unavailable from None
    if not isinstance(sessions, dict):
        raise Unavailable
    active = {}
    for digest, record in sessions.items():
        expires = record.get("expires") if isinstance(record, dict) else record
        if isinstance(expires, (int, float)) and expires > now:
            active[digest] = record
    return active


def _pinned_to(record, manifest):
    """A login belongs to one exact list. While the service replaces its own list the login names both, so that a stop
    at any point in between doesn't end it (`move_logins`)."""
    record = record if isinstance(record, dict) else {}
    return record.get("manifest") == manifest or manifest is not None and record.get("next") == manifest


def move_logins(root, old, new, replace):
    """`replace()` puts the list `new` in the place of `old`; the logins of `old` go with it. Only for the service that
    made `new` from the list it has pinned (desk_follow.py). The caller holds `_locked`."""
    path = state_dir(root) / "sessions.json"
    sessions = _sessions(root, time.time())
    mine = [record for record in sessions.values() if isinstance(record, dict) and _pinned_to(record, old)]
    if mine:
        for record in mine:
            record.update(manifest=old, next=new)
        _write_private(path, dict(sessions=sessions))
    replace()  # settle_logins follows, now or after a restart


def settle_logins(root, pin):
    """Each login that names two lists names only `pin`, the one in place, or stays with one that no longer counts."""
    sessions = _sessions(root, time.time())
    moving = [record for record in sessions.values() if isinstance(record, dict) and "next" in record]
    for record in moving:
        following = record.pop("next")
        if following == pin:
            record["manifest"] = pin
    if moving:
        _write_private(state_dir(root) / "sessions.json", dict(sessions=sessions))


def _principal(root, cookie, now=None, *, manifest=None):
    """Return None for absent/expired, empty string for a live but unbound legacy session.
    Raise Unavailable when the session file or the enrollment can't be read."""
    if not desk_policy.legacy():
        return None
    now = time.time() if now is None else now
    if cookie and re.fullmatch(r"[0-9a-f]{64}", cookie):
        digest = _sha(cookie)
        for known, record in _sessions(root, now).items():
            if hmac.compare_digest(digest, known):
                human = record.get("human") if isinstance(record, dict) else None
                if not _pinned_to(record, manifest):
                    return None
                try:
                    scope = desk_enrollment.load(root, manifest)
                except (OSError, TypeError, ValueError):
                    raise Unavailable from None
                if scope is not None and scope.human != human:
                    return None
                if isinstance(human, str) and human:
                    return human
                return ""
    return None


def valid_session(root, cookie, now=None, *, manifest=None):
    try:
        return bool(_principal(root, cookie, now, manifest=manifest))
    except Unavailable:
        return False


def renew(root, cookie, now=None):
    """Push out the end of a kept session that is in use. Only a session still on disk under the lock is
    extended, so a request in flight can't bring back one that logout-all or a disconnect just removed."""
    now = time.time() if now is None else now
    digest = _sha(cookie)

    def due(sessions):
        record = sessions.get(digest)
        return (isinstance(record, dict) and record.get("keep") is True
                and record["expires"] < now + KEEP_SECONDS - RENEW_SECONDS)
    if not due(_sessions(root, now)):
        return
    with _locked(root):
        sessions = _sessions(root, now)
        if due(sessions):
            sessions[digest]["expires"] = now + KEEP_SECONDS
            _write_private(state_dir(root) / "sessions.json", dict(sessions=sessions))


def revoke(root, cookie):
    """End this one session. Other paired clients stay connected."""
    with _locked(root):
        sessions = _sessions(root, time.time())
        if sessions.pop(_sha(cookie), None) is not None:
            _write_private(state_dir(root) / "sessions.json", dict(sessions=sessions))


def logout_all(root):
    desk_policy.require_legacy()
    with _locked(root):
        for name in ("sessions.json", "pairing.json"):
            (state_dir(root) / name).unlink(missing_ok=True)


def csrf(cookie, qid, nonce):
    return hmac.new(cookie.encode("ascii"), ("%s|%s" % (qid, nonce)).encode("ascii"), hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- the desk journal (P2 §3): IDs and states only

JOURNAL_FIELDS = ("home", "question_id", "nonce", "kind", "sender", "thread", "work_ids", "state", "event_id",
                  "error_code", "at")


def _journal_path(root):
    return state_dir(root) / "submissions.json"


def _journal_read(root, now):
    value = _read_private(_journal_path(root)) or {}
    entries = [e for e in value.get("entries") or [] if isinstance(e, dict)]
    fresh = [e for e in entries if isinstance(e.get("at"), (int, float)) and e["at"] > now - JOURNAL_DAYS * 86400]
    return fresh[-JOURNAL_MAX:]


def journal(root, now=None):
    """All recent desk submissions (newest last). Never a body, cookie, code or token: only JOURNAL_FIELDS."""
    with _locked(root):
        return _journal_read(root, time.time() if now is None else now)


def journal_find(root, home, qid, nonce):
    for entry in reversed(journal(root)):
        if (entry.get("home"), entry.get("question_id"), entry.get("nonce")) == (home, qid, nonce):
            return entry
    return None


def journal_claim(root, home, qid, nonce, kind, sender, thread, work_ids=(), now=None):
    """Record a first send as pending, or return the entry a concurrent send of the same form already made."""
    now = time.time() if now is None else now
    with _locked(root):
        entries = _journal_read(root, now)
        for entry in entries:
            if (entry.get("home"), entry.get("question_id"), entry.get("nonce")) == (home, qid, nonce):
                if entry.get("state") in ("lost", "pending"):
                    # Sent again: in flight once more. A fresh `at` also makes a reconcile that read the old
                    # entry fail its compare-and-set (Vesper's #72 L1/n1), so it can't settle this send `lost`.
                    entry.update(state="pending", at=now)
                    _write_private(_journal_path(root), dict(entries=entries))
                return entry
        entry = dict(home=home, question_id=qid, nonce=nonce, kind=kind, sender=sender, thread=thread,
                     work_ids=list(work_ids or []), state="pending", event_id=None, error_code=None, at=now)
        entries.append(entry)
        _write_private(_journal_path(root), dict(entries=entries[-JOURNAL_MAX:]))
        return entry


def journal_settle(root, home, qid, nonce, state, event_id=None, error_code=None, now=None, expect_at=None):
    """Settle one entry. With expect_at (reconcile), only by compare-and-set: the entry must still be `pending`
    with that same `at`, so a send accepted meanwhile (another tab) is never overwritten (Vesper's #72 L1)."""
    now = time.time() if now is None else now
    with _locked(root):
        entries = _journal_read(root, now)
        for entry in entries:
            if (entry.get("home"), entry.get("question_id"), entry.get("nonce")) == (home, qid, nonce):
                if expect_at is not None and (entry.get("state") != "pending" or entry.get("at") != expect_at):
                    return False
                entry.update(state=state, event_id=event_id or entry.get("event_id"), error_code=error_code)
        _write_private(_journal_path(root), dict(entries=entries))
        return True


def external_id(qid, nonce):
    return "desk:%s:%s" % (qid, nonce)


# ---------------------------------------------------------------- the channel contract (never the Store)


def home_of(root, slug):
    if not SLUG.match(slug or ""):
        return None
    home = Path(root) / slug
    return home if home.is_dir() and sharedstatus.path(home).exists() else None


def contract(home, key_file, command, *args, lines=None, timeout=None):
    env = dict(os.environ)  # keeps SYNTHETICS_SESSION_RUN if set, so the contract refuses (fail closed)
    env["PYTHONPATH"] = PACKAGE_ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    stdin = "".join(json.dumps(item) + "\n" for item in lines) if lines is not None else None
    try:
        out = subprocess.run([sys.executable, "-m", "synthetics", "--home", str(home), "channel", command,
                              "--key-file", str(key_file)] + list(args),
                             input=stdin, capture_output=True, text=True, env=env,
                             timeout=CONTRACT_TIMEOUT if timeout is None else timeout)
    except subprocess.TimeoutExpired:
        return dict(result="rejected", error=dict(code="no_response", message="the contract call timed out"))
    rows = []
    # JSON strings may contain literal Unicode line separators.
    for text in out.stdout.split("\n"):
        try:
            rows.append(json.loads(text))
        except ValueError:
            continue
    if not rows:
        return dict(result="rejected", error=dict(code="no_response", message="no contract response"))
    return rows[0]


# ---------------------------------------------------------------- pages


def page(title, body):
    return ("<!doctype html><html><head><meta charset='utf-8'><title>%s · Answer desk</title>"
            "<style>body{font:15px -apple-system,sans-serif;max-width:46em;margin:2em auto;padding:0 1em}"
            "pre{white-space:pre-wrap;background:#f6f6f6;padding:.8em}.muted{color:#666}textarea{width:100%%}"
            "</style></head><body><h1>%s</h1>%s</body></html>" % (E(title), E(title), body))


@dataclass(frozen=True)
class ChatBinding:
    home: Path
    employee: str
    human: str
    manifest: str = None

    def call(self, key_file, action, request=None, *, session=None, payload=None, timeout=None):
        if self.manifest is None:
            args = {} if request is None else dict(lines=[dict(request, v=1)])
            if timeout is not None:
                args["timeout"] = timeout
            return contract(self.home, key_file, "chat-" + action, "--human", self.human, **args)

        # The pinned manifest + unique employee bind generation, home and slot.
        # Child re-resolves that exact tuple, never a key supplied by the client.
        data = dict(root=str(self.home.parent), pin=self.manifest, human=self.human,
                    employee=self.employee, action=action, request=request, scope=session)
        env = dict(os.environ)
        env["PYTHONPATH"] = PACKAGE_ROOT + os.pathsep + env.get("PYTHONPATH", "")
        try:
            cmd = [sys.executable, "-m", "synthetics.desk_contract"]
            raw = json.dumps(data).encode()
            if payload is not None:
                cmd.append("--media")
                raw += b"\n" + payload
            out = subprocess.run(cmd, input=raw, capture_output=True, env=env, check=True,
                                 timeout=CONTRACT_TIMEOUT if timeout is None else timeout)
            header, _, body = out.stdout.partition(b"\n")
            result = json.loads(header)
            if isinstance(result, dict):
                if payload is not None and len(body) <= desk_blob.MAX_BYTES:
                    return result, body
                if payload is None and not body:
                    return result
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        raise Refused(503, "Chat unavailable.")


class Scope:
    """One authenticated request. Recheck ownership before using a home or a journal entry."""

    def __init__(self, root, key_file, human, manifest=None):
        self.manifest = manifest
        self.session = None
        self.members = None
        self.report = lambda home, code: None  # told about each home the people list couldn't read
        self.read_only_questions = False
        if manifest is not None:
            try:
                enrollment = desk_enrollment.load(root, manifest)
                if enrollment.human != human:
                    raise Refused(401, "Not paired; please pair again.")
                self.members = {m.home.name: m for m in enrollment.members}
                self.read_only_questions = enrollment.members[0].owner_questions is not None
            except (OSError, TypeError, ValueError):
                raise Unavailable from None
        self.root, self.key_file, self.human = root, key_file, human

    def home(self, slug):
        if self.members is not None:
            member = self.members.get(slug)
            if not member or (sharedstatus.read(member.home) or {}).get("employee") != member.employee:
                return None
        home = home_of(self.root, slug)
        return home if home and _owner(home) == self.human else None

    def homes(self):
        if self.members is not None:
            for slug in self.members:
                home = self.home(slug)
                if home:
                    yield home
            return
        for home in lookout.homes(self.root):
            if self.home(home.name):
                yield home

    def read_by(self, deadline, binding, key_file, action):
        """One home's answer, or Refused if it isn't there by `deadline` (None: the usual limit)."""
        more = {}
        if deadline is not None:
            more["timeout"] = deadline - time.monotonic()
            if more["timeout"] <= 0:  # its turn never came
                raise Refused(503, "Chat unavailable.")
        return binding.call(key_file, action, session=self.session, **more)

    def histories(self, employee=None, unreadable=None):
        """Homes whose chat can be read. Moved (sealed) homes and homes without a grant are skipped. Any other failure
        refuses the whole request, unless the caller passes the list `unreadable` to get those bindings in. Then all
        reads together get PEOPLE_LIMIT seconds, and a home that isn't done by then counts as unreadable."""
        seen, bindings = set(), []
        deadline = None if unreadable is None else time.monotonic() + PEOPLE_LIMIT
        for home in self.homes():
            if not (home / "desk-chat.json").is_file():
                continue
            target = (sharedstatus.read(home) or {}).get("employee")
            if not target or (employee is not None and target != employee):
                continue
            if self.members is not None and target != self.members[home.name].employee:
                continue
            bindings.append(ChatBinding(home, target, self.human, self.manifest))
        if unreadable is not None and self.members is not None:
            for slug in sorted(set(self.members) - {binding.home.name for binding in bindings}):
                self.report(slug, "not_routed" if sharedstatus.read(self.members[slug].home) else "no_status")

        def read(binding):
            try:
                return self.read_by(deadline, binding, self.key_file, "history")
            except Refused:  # its process failed or took too long; the other homes still answer
                return dict(error=dict(code="no_response"))
        for binding, result in zip(bindings, desk_feed.together(read, bindings)):
            target = binding.employee
            if result.get("error"):
                code = result["error"].get("code")
                if unreadable is not None:
                    self.report(binding.home.name, code)
                if code in ("not_routed", "sealed"):
                    continue
                if unreadable is None:
                    raise Refused(503, "History unavailable.")
                if target in seen:
                    raise Refused(503, "Ambiguous identity.")
                seen.add(target)
                unreadable.append(binding)
                continue
            if result.get("human") != self.human or result.get("employee") != target:
                if unreadable is not None:
                    self.report(binding.home.name, "wrong_identity")
                continue
            if target in seen:
                raise Refused(503, "Ambiguous identity.")
            seen.add(target)
            yield binding, result

    def link_pins(self, cards):
        # Finish the whole employee scan before linking: a later home may
        # make an earlier identity ambiguous. Questions stand on their own.
        try:
            employees = {binding.home.name: h["employee"] for binding, h in self.histories()}
        except Refused:
            return
        for card in cards:
            if card["ref"]["kind"] == "question" and card["home"] in employees:
                card["employee_id"] = employees[card["home"]]

    def compose_binding(self, employee):
        matches = list(self.histories(employee))
        if not matches:
            raise Refused(404, "Unknown employee.")
        binding, history = matches[0]
        if history.get("compose") is not True:
            raise Refused(403, "Compose disabled.")
        return binding

    def write_binding(self, employee):
        """For one write, without reading the chat first. The write's own process checks the pin, key, grant and
        compose permission again, inside its transaction, so a read before it would add only waiting."""
        if self.members is None:  # no pinned list: only a read tells whose home this is
            return self.compose_binding(employee)
        for home in self.homes():
            if self.members[home.name].employee != employee:
                continue
            try:
                policy = chat_history._policy(SimpleNamespace(home=home))
            except FileNotFoundError:
                break
            except (OSError, ValueError):
                raise Refused(403, "Compose disabled.") from None
            if policy.get("compose") is not True:
                raise Refused(403, "Compose disabled.")
            return ChatBinding(home, employee, self.human, self.manifest)
        raise Refused(404, "Unknown employee.")

    def chat_rows(self, parts):
        if parts == ["employees"]:
            unreadable = []
            rows = [dict(id=h["employee"], name=h["name"], route=h["route"],
                         latest_reply_id=h.get("latest_reply_id"), processing=h.get("processing"))
                    for _, h in self.histories(unreadable=unreadable)]
            # Still listed, so that nobody vanishes; their own collections keep answering 503.
            rows += [dict(id=b.employee, name=desk_feed._name(sharedstatus.read(b.home) or {}, b.home),
                          route="unavailable", latest_reply_id=None, processing=None, unavailable=True)
                     for b in unreadable]
            return sorted(rows, key=lambda r: r["id"])
        if len(parts) == 2 and parts[1] == "timeline":
            for _, history in list(self.histories(parts[0])):
                try:
                    rows = {row["id"]: row for group in history["messages"].values() for row in group}
                    return [rows[mid] for mid in history["timeline"]]
                except (KeyError, TypeError, AttributeError):
                    raise Refused(503, "History unavailable.") from None
        if len(parts) in (2, 3) and parts[1] == "threads":
            for _, history in list(self.histories(parts[0])):
                if len(parts) == 2:
                    return history["threads"]
                if parts[2] in history["messages"]:
                    return history["messages"][parts[2]]
        raise Refused(404, "Unknown collection.")

    def owns(self, entry):
        slug = entry.get("home")
        return entry.get("sender") == self.human and isinstance(slug, str) and self.home(slug) is not None

    def all_owner_questions(self, members):
        """(state, rows) for each member. All reads together get PEOPLE_LIMIT seconds; whoever isn't done is `error`."""
        deadline = time.monotonic() + PEOPLE_LIMIT
        return desk_feed.together(lambda member: self.owner_questions(member, deadline), members)

    def owner_questions(self, member, deadline=None):
        if member.owner_questions is not True:
            return "not_shared", []
        binding = ChatBinding(member.home, member.employee, self.human, self.manifest)
        try:
            result = self.read_by(deadline, binding, None, "questions")
            if result.get("error"):
                return "refused", []
            if result["human"] != self.human or result["employee"] != member.employee:
                return "refused", []
            rows = result["rows"]
            if not isinstance(rows, list):
                return "error", []
            for item in rows:
                if (not QID.fullmatch(item["id"]) or item["group"] not in ("needs_you", "you_could")
                        or not isinstance(item["body"], str)
                        or not isinstance(item["title"], str) or not isinstance(item["created_at"], str)):
                    return "error", []
            return "ok", rows
        except (Refused, KeyError, TypeError):
            return "error", []

    def question(self, home, qid):
        if self.read_only_questions:
            return None
        if not home or not isinstance(qid, str) or not QID.fullmatch(qid):
            return None
        row = contract(home, self.key_file, "question", "--id", qid)
        if row.get("error"):
            return row
        if row.get("to") != self.human or row.get("question_id") != qid:
            return None
        return row


def _when(at):
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(at)) if isinstance(at, (int, float)) else "?"


def lookup(home, key_file, qid, nonce):
    """D2(b): this form's event ID if the store has it; None only when the contract said `not_routed` (no such
    event of this channel); "no_response" if the contract is silent; "unknown" for any other refusal or a
    malformed row (auth_failed after a key rotation, bad_line, in_session...): the desk couldn't ask, so it
    must not conclude the store has no record (Vesper's #72 F1)."""
    row = contract(home, key_file, "event-status", "--source", SOURCE, "--external-id", external_id(qid, nonce))
    if not isinstance(row, dict):
        return "unknown"
    code = (row.get("error") or {}).get("code")
    if code == "no_response":
        return "no_response"
    if code == "not_routed":
        return None
    if not code and EID.match(str(row.get("event_id") or "")):
        return row["event_id"]
    return "unknown"


def reconcile_pending(root, key_file, now=None, *, scope=None):
    """P2 §3: a submit left `pending` (the desk was killed, or the response was lost) is settled from a record:
    `event-status --source --external-id` finds the event only if this channel fed it (D2(b)). Vesper's #71
    L1: one still missing LOST_AFTER after its claim settles `lost`, so it costs one lookup (and one audit row)
    at most once more, not one per view for 7 days. A same-form resend of a lost entry still looks it up first."""
    now = time.time() if now is None else now
    for entry in journal(root, now):
        if entry.get("state") != "pending" or (scope and not scope.owns(entry)):
            continue
        home = home_of(root, entry.get("home") or "")
        if not home:
            continue
        at = entry.get("at")
        found = lookup(home, key_file, entry["question_id"], entry["nonce"])
        if found in ("no_response", "unknown"):
            continue  # couldn't ask: stays pending
        if found:
            journal_settle(root, entry["home"], entry["question_id"], entry["nonce"], "accepted", event_id=found,
                           expect_at=at)
        elif isinstance(at, (int, float)) and at <= now - LOST_AFTER:
            journal_settle(root, entry["home"], entry["question_id"], entry["nonce"], "lost", expect_at=at)


def index_page(scope):
    reconcile_pending(scope.root, scope.key_file, scope=scope)
    entries = [e for e in journal(scope.root) if scope.owns(e)]
    rows = ["<li><a href='/q/%s/%s'>%s</a> — %s</li>" % (
        quote(row["home"]), quote(row["ref"]["id"]), E(row["employee"]), E(row["title"]))
        for _, row in desk_feed.questions(scope)]
    body = "<ul>%s</ul>" % "".join(rows) if rows else "<p>No open questions.</p>"
    pending = [e for e in entries if e.get("state") == "pending"]
    if pending:
        body += ("<h2>Unconfirmed submits</h2><p class='muted'>The desk sent these but has no record that they "
                 "arrived. If a question is no longer listed above, it was probably taken; open it to send the "
                 "same form again safely.</p><ul>%s</ul>") % "".join(
            "<li>%s · %s for %s in %s</li>" % (E(_when(e.get("at"))), E(str(e.get("kind"))),
                                               E(str(e.get("question_id"))), E(str(e.get("home"))))
            for e in pending)
    lost = [e for e in entries if e.get("state") == "lost"]
    if lost:
        body += ("<h2>Not received</h2><p class='muted'>The desk sent these but the store has no record of them. "
                 "If the question is still listed above, answer it again.</p><ul>%s</ul>") % "".join(
            "<li>%s · %s for %s in %s</li>" % (E(_when(e.get("at"))), E(str(e.get("kind"))),
                                               E(str(e.get("question_id"))), E(str(e.get("home"))))
            for e in lost)
    return page("Open questions", body)


def pair_page(message=""):
    return page("Pair this browser", "%s<p>Run <code>python3 -m synthetics answer-desk pair</code> in your own "
                "terminal and type the code it prints.</p><form method='post' action='/pair'>"
                "<input name='code' autocomplete='off' autofocus> <button>Pair</button></form>" % (
                    "<p class='muted'>%s</p>" % E(message) if message else ""))


BUTTONS = {
    "answer": ("Send as the answer", "This closes the question."),
    "context": ("Send as context, keep the question open",
                "The question stays open. The employee reads it and decides whether it answers the question."),
}


def answer_form(slug, qid, cookie, nonce=None, text="", kinds=KINDS):
    """The form. A re-rendered form (after a failure) keeps its nonce, so sending it again can't count twice."""
    nonce = nonce or secrets.token_hex(16)
    buttons = "".join("<p><button name='kind' value='%s'>%s</button> <span class='muted'>%s</span></p>"
                      % (kind, E(BUTTONS[kind][0]), E(BUTTONS[kind][1])) for kind in kinds)
    return ("<form method='post' action='/a/%s/%s'><input type='hidden' name='nonce' value='%s'>"
            "<input type='hidden' name='csrf' value='%s'><textarea name='answer' rows='8' maxlength='%d'>%s"
            "</textarea>%s</form>") % (quote(slug), quote(qid), nonce, csrf(cookie, qid, nonce), MAX_BODY,
                                       E(text), buttons)


APPROVAL_BUTTONS = {
    "approve": ("Approve", "Allows this one action. The employee can act for a short time after this."),
    "decline": ("Decline", "Refuses it. The employee is told at once."),
}


def approval_form(slug, qid, cookie, nonce=None):
    """#181 s2: Approve / Decline for an approval question. No text field: the reply comes from the record. A
    re-rendered form keeps its nonce, so pressing again can't count twice or switch the decision."""
    nonce = nonce or secrets.token_hex(16)
    buttons = "".join("<p><button name='kind' value='%s'>%s</button> <span class='muted'>%s</span></p>"
                      % (kind, E(APPROVAL_BUTTONS[kind][0]), E(APPROVAL_BUTTONS[kind][1])) for kind in APPROVAL_KINDS)
    return ("<form method='post' action='/a/%s/%s'><input type='hidden' name='nonce' value='%s'>"
            "<input type='hidden' name='csrf' value='%s'>%s</form>") % (quote(slug), quote(qid), nonce,
                                                                     csrf(cookie, qid, nonce), buttons)


def context_rows(root, slug, question):
    """P2 §1: only what status.json already exports (Lookout shows it) plus the desk's own journal. Never thread
    messages, other questions' bodies, work notes or memories."""
    qid = question["question_id"]
    status = sharedstatus.read(Path(root) / slug) or {}
    rows = []
    if status.get("name"):
        rows.append("Asked by %s%s" % (status["name"], " (%s)" % status["role"] if status.get("role") else ""))
    item = next((i for i in ((status.get("docket") or {}).get("items") or [])
                 if isinstance(i, dict) and i.get("question_id") == qid), None)
    if item:
        routes = ", ".join(str(r) for r in item.get("routes") or [])
        delivery = "Delivery: %s" % (item.get("ack") or "unknown")
        if item.get("delivered_at"):  # review L1: ack says "delivered", the channel names are in routes
            delivery += " elsewhere too%s; only the first answer counts" % (" (routes: %s)" % routes if routes
                                                                            else "")
        rows.append(delivery)
    works = {w.get("id"): w for w in status.get("works") or [] if isinstance(w, dict)}
    for wid in question.get("work_ids") or []:
        work = works.get(wid) or {}
        rows.append("Blocks %s: %s (%s%s)" % (wid, work.get("title") or "?", work.get("status") or "no longer open",
                                             ", priority %s" % work["priority"] if work.get("priority") is not None
                                             else ""))
    open_q = next((q for q in status.get("questions_open") or [] if isinstance(q, dict) and q.get("id") == qid),
                  None)
    for link in (open_q or {}).get("carries") or []:
        rows.append("Carries %s from %s" % (link.get("question_id"), link.get("asker")))
    for entry in journal(root):
        if (entry.get("home") == slug and entry.get("question_id") == qid
                and entry.get("sender") == question["to"]):
            rows.append("Sent here earlier: %s · %s · %s%s" % (
                _when(entry.get("at")), entry.get("kind"), entry.get("state"),
                " · %s" % entry["event_id"] if entry.get("event_id") else ""))
    return rows


def question_page(root, slug, question, cookie):
    rows = "".join("<li>%s</li>" % E(text) for text in context_rows(root, slug, question))
    approval = question.get("approval")
    if isinstance(approval, dict):
        return page("Approve or decline: %s" % slug, (
            "<p class='muted'>Asked %s</p><ul class='muted'>%s</ul><p><b>%s</b></p><p class='muted'>Answer by "
            "%s. Approve or Decline is final; the first answer anywhere counts. These buttons work only on this "
            "Mac (the desk is local); elsewhere, reply to the message.</p>%s<pre>%s</pre><h2>Ask back instead"
            "</h2><p class='muted'>Your text goes to the employee as context; the request stays open.</p>%s") % (
                E(str(question.get("created_at") or "")), rows, E(str(approval.get("action") or "")),
                E(str(approval.get("answer_by") or "")), approval_form(slug, question["question_id"], cookie),
                E(question.get("body") or ""), answer_form(slug, question["question_id"], cookie,
                                                          kinds=("context",))))
    return page("Answer %s" % slug, (
        "<p class='muted'>Asked %s</p><ul class='muted'>%s</ul><pre>%s</pre>%s") % (
            E(str(question.get("created_at") or "")), rows, E(question.get("body") or ""),
            answer_form(slug, question["question_id"], cookie)))


def outcome(root, slug, qid, event_status):
    """C2: (employee read it, answered), each from a record: event-status says processed, and the home's
    status.json no longer lists the question as open. An HTTP 200 alone never makes either true."""
    read = isinstance(event_status, dict) and event_status.get("state") == "processed"
    status = sharedstatus.read(Path(root) / slug)
    if not isinstance(status, dict) or not qid:  # unreadable or missing status.json is no evidence (review F2)
        return read, False
    still_open = any(isinstance(q, dict) and q.get("id") == qid for q in status.get("questions_open") or [])
    answered = read and not still_open
    return read, answered


def event_kind(event_status):
    """From the event record (D2(a)), never from the URL: (kind, question ID)."""
    if not isinstance(event_status, dict) or event_status.get("error"):
        return None, None
    if QID.match(str(event_status.get("question_id") or "")):
        return "answer", event_status["question_id"]
    if QID.match(str(event_status.get("in_reply_to") or "")):
        return "context", event_status["in_reply_to"]
    return None, None


def status_page(root, slug, event_id, event_status, replies=None):
    kind, qid = event_kind(event_status)
    read, answered = outcome(root, slug, qid, event_status)
    submitted = isinstance(event_status, dict) and event_status.get("event_id") == event_id
    status = sharedstatus.read(Path(root) / slug)
    if not submitted:
        sent = "no record of this event for the desk"
    elif kind == "answer":
        sent = "event %s accepted as the answer to %s; the question closed in the same step" % (event_id, qid)
    elif kind == "context":
        sent = "event %s accepted as context for %s; the question stays open" % (event_id, qid)
    else:
        sent = "event %s accepted through the desk" % event_id
    if kind == "context":
        still_open = isinstance(status, dict) and any(
            isinstance(q, dict) and q.get("id") == qid for q in status.get("questions_open") or [])
        result_ok = read and isinstance(status, dict)
        result = ("still open: the employee may close it with your message or ask again" if still_open else
                  "no longer open in %s's status" % slug) if result_ok else "can't tell yet"
    else:
        result_ok = answered
        result = "the question is no longer open in %s's status" % slug if answered else "still open"
        if answered:
            entry = next((e for e in journal(root) if e.get("event_id") == event_id), None)
            works = {w.get("id"): w for w in (status or {}).get("works") or [] if isinstance(w, dict)}
            for wid in (entry or {}).get("work_ids") or []:
                result += "; %s is %s" % (wid, (works.get(wid) or {}).get("status") or "no longer open")
    steps = [
        ("Submitted", submitted, sent),
        ("Employee read it", read, "in run %s" % event_status.get("run_id") if read else
         "not yet: the employee's session has not finished reading it"),
        ("Outcome", result_ok, result),
    ]
    rows = "".join("<li>%s %s — <span class='muted'>%s</span></li>" % ("✓" if ok else "…", E(name), E(text))
                   for name, ok, text in steps)
    base = "/s/%s/%s" % (quote(slug), quote(event_id))
    followup = "<h2>Employee follow-up</h2>"
    if not isinstance(replies, dict) or replies.get("error"):
        followup += "<p>Follow-up unavailable. Try refreshing.</p>"
    elif not replies.get("count"):
        followup += "<p>No explicitly correlated follow-up yet.</p>"
    elif not replies.get("reply"):
        followup += "<p>That reply is unavailable. <a href='%s'>Show newest</a></p>" % base
    else:
        item = replies["reply"]
        index, offset, count = replies["index"], replies["offset"], replies["count"]
        length = item["length"]
        end = offset + len(item["body"])
        position = []
        if count > 1:
            position.append("reply %d of %d" % (index + 1, count))
        if offset or end < length:
            position.append("characters %d–%d of %d" % (min(offset + 1, length), end, length))
        followup += "<p>From %s</p>" % E(item["name"])
        if position:
            followup += "<p class='muted'>%s</p>" % E(" · ".join(position))
        followup += ("<pre>%s</pre><p class='muted'>This is the employee's report. "
                     "Work status is shown above.</p>" % E(item["body"]))
        links = []
        if offset:
            links.append(("Previous text", item["id"], max(0, offset - 4096)))
        if end < length:
            links.append(("More text", item["id"], end))
        if replies.get("newer"):
            links.append(("Newer reply", replies["newer"], 0))
        if replies.get("older"):
            links.append(("Older reply", replies["older"], 0))
        followup += "<p>%s</p>" % " · ".join("<a href='%s?cursor=%s&amp;offset=%d'>%s</a>" %
                                               (base, quote(i), o, label) for label, i, o in links)
    return page("Answer status", "<ol>%s</ol>%s<p><a href='%s'>Refresh</a> · <a href='/'>All questions</a>"
                "</p>" % (rows, followup, base))


# ---------------------------------------------------------------- HTTP


class Gate:
    """Lets the service change its list between two requests, so that no request ever sees two lists."""

    def __init__(self):
        self._changed, self._running, self._closed = threading.Condition(), 0, False

    @contextmanager
    def request(self):
        with self._changed:
            self._changed.wait_for(lambda: not self._closed)
            self._running += 1
        try:
            yield
        finally:
            with self._changed:
                self._running -= 1
                self._changed.notify_all()

    @contextmanager
    def alone(self, idle, hold):
        """Yields whether no request runs; new ones wait until the caller is done. First it looks out for a moment
        without requests for `idle` seconds, then it makes new ones wait up to `hold` seconds for the running ones."""
        try:
            with self._changed:
                quiet = self._changed.wait_for(lambda: not self._running, idle)
                self._closed = True
                quiet = quiet or self._changed.wait_for(lambda: not self._running, hold)
            yield quiet
        finally:
            with self._changed:
                self._closed = False
                self._changed.notify_all()


def make_handler(root, key_file, *, manifest=None, sources=(desk_feed.local,), report=None):
    """`report(folder, code)`: called for every home the people list couldn't read, on every read of the list."""
    root = str(root)
    settings = desk_settings.Settings(root, Path(root) / "answer-desk", lambda: _locked(root))

    if manifest is not None:
        sources = (desk_feed.questions,)
    pages = chat_pages.Pages()
    transfers = threading.BoundedSemaphore(2)
    gate = Gate()

    def change_list(build, idle, hold):
        """`build(pin)` may put a new list in place; it returns the pin from then on. False: requests kept the service
        busy and nothing was tried."""
        nonlocal manifest
        with gate.alone(idle, hold) as quiet:
            if quiet:
                manifest = build(manifest)
            return quiet

    class Handler(BaseHTTPRequestHandler):
        server_version = "AnswerDesk/1"
        timeout = 15  # idle clients must not hold shutdown open indefinitely

        def _send(self, code, body, extra=(), head_only=False, mime="text/html"):
            binary = isinstance(body, bytes)
            data = body if binary else body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", mime if binary else mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            # no-referrer makes native form POSTs send Origin:null, breaking the CSRF check.
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Content-Security-Policy", CSP)
            for name, value in extra:
                self.send_header(name, value)
            self.end_headers()
            if not head_only:
                self.wfile.write(data)

        def _json(self, status, data, head_only=False):
            self._send(status, json.dumps(data), head_only=head_only, mime="application/json")

        def _redirect(self, location, extra=()):
            self._send(303, page("See other", "<p><a href='%s'>Continue</a></p>" % E(location)),
                       extra=[("Location", location)] + list(extra))

        def _cookie(self):
            for part in (self.headers.get("Cookie") or "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == COOKIE:
                    return value
            return None

        def _host(self):
            return "%s:%d" % (BIND, self.server.server_address[1])

        def _check_host(self):
            if self.headers.get("Host") != self._host():
                raise Refused(403, "Wrong Host.")

        def _origin(self):
            self._check_host()
            if self.headers.get("Origin") != "http://" + self._host():
                raise Refused(403, "Cross-origin or missing Origin.")
            site = self.headers.get("Sec-Fetch-Site")
            if site is not None and site != "same-origin":
                raise Refused(403, "Not same-origin.")

        def _check_post(self, native=False, chat=False):
            self._origin()
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != ("application/json" if native else "application/x-www-form-urlencoded"):
                raise Refused(400, "Wrong content type.")
            try:
                length = int(self.headers.get("Content-Length") or "-1")
            except ValueError:
                length = -1
            if length < 0 or length > (MAX_BODY * 6 + 2048 if chat else MAX_BODY * 4):
                raise Refused(400, "Missing or oversized body.")
            raw = self.rfile.read(length)
            if native:
                try:
                    if chat == "groups":
                        fields = json.loads(raw.decode("utf-8"), object_pairs_hook=desk_enrollment._unique)
                        if not isinstance(fields, dict):
                            raise ValueError
                        return fields
                    if chat == "typing":
                        fields = json.loads(raw.decode("utf-8"), object_pairs_hook=desk_enrollment._unique)
                        if (not isinstance(fields, dict) or set(fields) != {"typing"}
                                or type(fields["typing"]) is not bool):
                            raise ValueError
                        for name in ("nonce", "token"):
                            values = self.headers.get_all("X-Desk-" + name, [])
                            if len(values) != 1:
                                raise Refused(403, "Bad token.")
                            fields[name] = values[0]
                        return fields
                    if chat == "remove":
                        fields = json.loads(raw.decode("utf-8"), object_pairs_hook=desk_enrollment._unique)
                        if (not isinstance(fields, dict) or set(fields) != {"nonce", "token", "handle"}
                                or not all(isinstance(v, str) for v in fields.values())
                                or not re.fullmatch("[0-9a-f]{64}", fields["handle"])):
                            raise ValueError
                        return fields
                    fields = json.loads(raw.decode("utf-8"))
                    if chat == "answer":
                        names = {"nonce", "token", "question", "text", "request_id"}
                        if (not isinstance(fields, dict) or set(fields) != names | {"done"}
                                or type(fields["done"]) is not bool
                                or not all(isinstance(fields[k], str) for k in names)):
                            raise ValueError
                        return fields
                    if chat == "display":
                        if (not isinstance(fields, dict) or set(fields) != {"nonce", "token", "id"}
                                or not all(isinstance(v, str) for v in fields.values())):
                            raise ValueError
                        return fields
                    if chat:
                        allowed = {"nonce", "token", "request_id", "thread", "text"}
                        if (manifest and isinstance(fields, dict) and "attachment_handle" in fields):
                            allowed.add("attachment_handle")
                            if not re.fullmatch("[0-9a-f]{64}", str(fields["attachment_handle"])):
                                raise ValueError
                        if (not isinstance(fields, dict)
                                or set(fields) != allowed
                                or not all(isinstance(fields[k], str) for k in fields if k != "thread")
                                or fields["thread"] is not None and not isinstance(fields["thread"], str)):
                            raise ValueError
                        return fields
                    if (not isinstance(fields, dict) or set(fields) != {"answer", "nonce", "token"}
                            or not all(isinstance(v, str) for v in fields.values())):
                        raise ValueError
                    fields["answer"].encode("utf-8")
                except (ValueError, RecursionError):
                    raise Refused(400, "Invalid answer.")
                return fields
            fields = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
            return {k: v[-1] for k, v in fields.items()}

        def _authed(self, redirect=False):
            cookie = self._cookie()
            human = _principal(root, cookie, manifest=manifest)
            if not human:
                if redirect and human is None:
                    return None
                raise Refused(401, "Not paired; please pair again.")
            try:
                renew(root, cookie)
            except (OSError, Unavailable):
                pass  # still valid until its current end; the next request tries again
            self.scope = Scope(root, key_file, human, manifest)
            self.scope.session = _sha(cookie)
            self.scope.report = report or self.scope.report
            return cookie

        def _parts(self):
            split = urlsplit(self.path)
            return [unquote(p) for p in split.path.split("/") if p], parse_qs(split.query)

        def _recheck_chat(self, cookie):
            # Body reads and keyed history checks can outlast the pairing.
            if _principal(root, cookie, manifest=manifest) != self.scope.human:
                raise Refused(401, "Not paired; please pair again.")

        def _compose(self, path, employee, cookie, post, head_only):
            if not post:
                self.scope.write_binding(employee)
                self._recheck_chat(cookie)
                nonce = secrets.token_hex(16)
                return self._json(200, dict(nonce=nonce, token=csrf(cookie, path, nonce)), head_only)
            action = path.rsplit("/", 1)[1]
            fields = self._check_post(native=True, chat=action)
            nonce, token = fields.pop("nonce"), fields.pop("token")
            if (not NONCE.fullmatch(nonce) or not token.isascii()
                    or not hmac.compare_digest(csrf(cookie, path, nonce), token)):
                raise Refused(403, "Bad token.")
            binding = self.scope.write_binding(employee)
            self._recheck_chat(cookie)
            result = binding.call(key_file, action, dict(fields, employee=employee), session=self.scope.session)
            if result.get("error"):
                code = result["error"].get("code")
                if action == "answer" and code == "invalid_state":
                    raise Refused(410, "Already closed.")  # answered elsewhere or withdrawn; nothing was saved
                raise Refused({"conflict": 409, "bad_line": 400, "not_routed": 403,
                               "unknown_message": 404}.get(code, 503), "Not confirmed.")
            if action == "answer":
                if result.get("receipt") != "answered" or result.get("question") != fields["question"]:
                    raise Refused(503, "Not confirmed.")
                return self._json(200, dict(question=result["question"], receipt="answered"))
            if action == "remove":
                if result != {"receipt": "removed"}:
                    raise Refused(503, "Not confirmed.")
                return self._json(200, result)
            if action == "typing":
                if result.get("receipt") != "accepted":
                    raise Refused(503, "Not confirmed.")
                self.send_response(204)
                self.send_header("Cache-Control", "no-store")
                return self.end_headers()
            if action == "display":
                if result.get("receipt") != "delivered" or result.get("id") != fields["id"]:
                    raise Refused(503, "Not confirmed.")
                return self._json(200, dict(id=result["id"], receipt="delivered"))
            if (result.get("receipt") != "accepted"
                    or not all(isinstance(result.get(k), str) and re.fullmatch("[0-9a-f]{64}", result[k])
                               for k in ("thread", "id"))):
                raise Refused(503, "Not confirmed.")
            return self._json(200, {k: result[k] for k in ("thread", "id", "receipt")})

        def _small_json(self, names):
            """A native POST body: one small JSON object with exactly these string fields."""
            self._origin()
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                raise Refused(400, "Wrong content type.")
            length = self.headers.get("Content-Length") or ""
            if not re.fullmatch("[0-9]{1,4}", length):
                raise Refused(400, "Missing or oversized body.")
            try:
                fields = json.loads(self.rfile.read(int(length)).decode("utf-8"),
                                    object_pairs_hook=desk_enrollment._unique)
            except (ValueError, RecursionError):
                raise Refused(400, "Invalid body.") from None
            if (not isinstance(fields, dict) or set(fields) != set(names)
                    or not all(isinstance(v, str) for v in fields.values())):
                raise Refused(400, "Invalid body.")
            return fields

        def _fix(self, parts, cookie, post, head_only):
            """#392: GET says what one fix would do now, POST does it. The token covers what GET said."""
            path = "/api/v1/" + "/".join(parts)
            if (manifest is None or len(parts) != 3 or self.path != path
                    or not re.fullmatch("employee-[0-9a-f]{32}", parts[1]) or parts[2] not in desk_fix.LABELS):
                raise Refused(404, "Unknown fix.")
            employee, action = parts[1:]
            request = dict(employee=employee, action=action, step="prepare")
            if post:
                fields = self._small_json(("nonce", "token", "seen"))
                nonce, seen = fields["nonce"], fields["seen"]
                if (not NONCE.fullmatch(nonce) or not fields["token"].isascii() or not seen.isascii()
                        or not hmac.compare_digest(csrf(cookie, path + "\n" + seen, nonce), fields["token"])):
                    raise Refused(403, "Bad token.")
                request.update(step="run", nonce=nonce, seen=seen)
            home = next((h for h in self.scope.homes() if self.scope.members[h.name].employee == employee), None)
            if home is None:
                raise Refused(404, "Unknown employee.")
            self._recheck_chat(cookie)
            result = ChatBinding(home, employee, self.scope.human, manifest).call(key_file, "fix", request)
            error = result.get("error")
            if error:
                if not error.get("text"):
                    raise Refused(403 if error.get("code") == "not_routed" else 503, "Not confirmed.")
                return self._json(503 if error["code"] == "failed" else 409,
                                  dict(error=error["code"], message=error["text"]), head_only)
            if post:
                return self._json(200, {k: result[k] for k in ("receipt", "text")})
            nonce = secrets.token_hex(16)
            return self._json(200, dict({k: result[k] for k in ("title", "text", "confirm", "seen")}, nonce=nonce,
                                        token=csrf(cookie, path + "\n" + result["seen"], nonce)), head_only)

        def _approval(self, parts, cookie, post, head_only):
            """GET says what an approval would allow now, POST stores the owner's decision. The token covers the
            request GET described; the nonce makes a repeated POST the same decision."""
            path = "/api/v1/" + "/".join(parts)
            if (manifest is None or len(parts) != 3 or self.path != path
                    or not re.fullmatch("employee-[0-9a-f]{32}", parts[1]) or not re.fullmatch(QID, parts[2])):
                raise Refused(404, "Unknown request.")
            employee, qid = parts[1:]
            request = dict(employee=employee, question=qid, step="prepare")
            if post:
                fields = self._small_json(("nonce", "token", "request", "decision"))
                nonce, shown = fields["nonce"], fields["request"]
                if (not NONCE.fullmatch(nonce) or not fields["token"].isascii()
                        or not re.fullmatch("[0-9a-f]{64}", shown)
                        or not hmac.compare_digest(csrf(cookie, path + "\n" + shown, nonce), fields["token"])):
                    raise Refused(403, "Bad token.")
                request.update(step="run", nonce=nonce, request=shown, decision=fields["decision"])
            binding = self.scope.write_binding(employee)
            self._recheck_chat(cookie)
            result = binding.call(key_file, "approval", request)
            error = result.get("error")
            if error:
                if not error.get("text"):
                    raise Refused({"bad_line": 400, "not_routed": 403, "unknown_message": 404,
                                   "conflict": 409}.get(error.get("code"), 503), "Not confirmed.")
                return self._json(409, dict(error="changed", message=error["text"]), head_only)
            if post:
                return self._json(200, {k: result[k] for k in ("receipt", "text")})
            nonce = secrets.token_hex(16)
            return self._json(200, dict(request=result["request"], prompt=result["prompt"], nonce=nonce,
                                        token=csrf(cookie, path + "\n" + result["request"], nonce)), head_only)

        def _upload_info(self, path, cookie):
            self._origin()
            if ("Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers
                    or any(len(self.headers.get_all(k)) != 1 for k in self.headers)):
                raise Refused(400, "Invalid framing.")
            nonce = self.headers.get("X-Desk-Nonce", "")
            token = self.headers.get("X-Desk-Token", "")
            if (not NONCE.fullmatch(nonce) or not token.isascii()
                    or not hmac.compare_digest(csrf(cookie, path, nonce), token)):
                raise Refused(403, "Bad token.")
            raw = self.headers.get("Content-Length", "")
            if not re.fullmatch("[1-9][0-9]*", raw):
                raise Refused(400, "Invalid size.")
            if len(raw) > 8 or int(raw) > desk_blob.MAX_BYTES:
                raise Refused(413, UPLOAD_SIZE)
            mime = self.headers.get("Content-Type")
            if mime not in desk_content.SUFFIX:
                raise Refused(415, UPLOAD_TYPE)
            upload = self.headers.get("X-Desk-Upload-ID", "")
            if not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", upload):
                raise Refused(400, "Invalid ID.")
            name = "attachment." + desk_content.SUFFIX[mime]
            encoded = self.headers.get("X-Desk-Name")
            if encoded is not None:
                try:
                    if not re.fullmatch("[a-zA-Z0-9_-]{1,214}", encoded):
                        raise ValueError
                    name = base64.urlsafe_b64decode(encoded + "===").decode()
                    if (not desk_content.safe_name(name)
                            or base64.urlsafe_b64encode(name.encode()).rstrip(b"=").decode() != encoded):
                        raise ValueError
                except ValueError:
                    raise Refused(400, "Invalid name.") from None
            return int(raw), dict(upload=upload, name=name, mime=mime)

        def _read_upload(self, size):
            deadline = time.monotonic() + 15
            body = bytearray()
            try:
                while len(body) < size:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise ValueError
                    self.connection.settimeout(left)
                    chunk = self.rfile.read1(size - len(body))
                    if not chunk:
                        raise ValueError
                    body.extend(chunk)
                return bytes(body)
            except (OSError, ValueError):
                raise Refused(400, "Incomplete upload.") from None
            finally:
                self.connection.settimeout(self.timeout)

        def _transfer(self, path, parts, cookie, post, head_only):
            if not transfers.acquire(blocking=False):
                raise Refused(503, "Busy.")
            try:
                if post:
                    size, request = self._upload_info(path, cookie)
                    binding = self.scope.compose_binding(parts[1])
                    self._recheck_chat(cookie)
                    payload = self._read_upload(size)
                else:
                    matches = list(self.scope.histories(parts[1]))
                    if not matches:
                        raise Refused(404, "Unavailable.")
                    binding, _ = matches[0]
                    request = dict(handle=parts[3])
                    payload = b""
                self._recheck_chat(cookie)
                result, body = binding.call(key_file, "stage" if post else "download", request,
                                            session=self.scope.session, payload=payload)
                self._recheck_chat(cookie)
                if result.get("error"):
                    code = result["error"].get("code")
                    status = {"unsupported": 415, "upload_conflict": 409, "quota": 413,
                              "unknown_message": 404, "not_routed": 404}.get(code, 503)
                    raise Refused(status, {"unsupported": UPLOAD_TYPE, "quota": UPLOAD_CAP}.get(code, "Unavailable."))
                if post:
                    return self._json(200, result)
                if not body or result.get("mime") not in desk_content.SUFFIX:
                    raise Refused(503, "Unavailable.")
                return self._send(200, body, [("Content-Disposition", "attachment")], head_only, result["mime"])
            finally:
                transfers.release()

        def _groups(self, path, query, cookie, post, head_only):
            write = path.endswith(("/create", "/send"))
            if (write and query) or (post and not write):
                raise Refused(404, "Unknown route.")
            fields = self._check_post(native=True, chat="groups") if post else None
            self._recheck_chat(cookie)
            request = dict(root=root, pin=manifest, path=path, cookie=cookie, fields=fields)
            env = dict(os.environ)
            env["PYTHONPATH"] = PACKAGE_ROOT + os.pathsep + env.get("PYTHONPATH", "")
            try:
                out = subprocess.run([sys.executable, "-m", "synthetics.group_contract"],
                                     input=json.dumps(request), capture_output=True, text=True,
                                     env=env, timeout=CONTRACT_TIMEOUT, check=True)
                status, data = json.loads(out.stdout)
            except (OSError, ValueError, subprocess.SubprocessError):
                raise Refused(503, "Not confirmed.")
            if status != 200:
                raise Refused(status, "Not confirmed.")
            self._recheck_chat(cookie)
            if not write:
                scope = [self.scope.session, self.scope.human, manifest, data["epoch"]]
                try:
                    data = pages.page(scope, path, data["rows"], query[6:] or None)
                except chat_pages.NotFound:
                    raise Refused(404, "Unknown cursor.")
                except chat_pages.Restart:
                    raise Refused(409, "Refresh history.")
            return self._json(200, data, head_only)

        def _native(self, parts, head_only=False):
            self._check_host()
            cookie = self._authed()
            post = self.command == "POST"
            if post and parts == ["disconnect"]:
                self._origin()
                if self.headers.get("Content-Length") != "0":
                    raise Refused(400, "No body expected.")
                revoke(root, cookie)
                return self._json(200, {"receipt": "disconnected"})
            if parts[:1] == ["fix"]:
                return self._fix(parts, cookie, post, head_only)
            if parts[:1] == ["approval"]:
                return self._approval(parts, cookie, post, head_only)
            if parts[:1] == ["settings"]:
                return desk_settings.handle(self, settings, cookie, parts, post, head_only, csrf,
                                            lambda: self._recheck_chat(cookie))
            if parts[:1] == ["chat"]:
                split = urlsplit(self.path)
                path = "/api/v1/" + "/".join(parts)
                if (split.path != path or not all(re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", p) for p in parts)
                        or split.query and not re.fullmatch(r"older=[a-zA-Z0-9_-]{1,256}", split.query)):
                    raise Refused(404, "Unknown collection.")
                if manifest and parts[1:2] == ["groups"]:
                    return self._groups(path, split.query, cookie, post, head_only)
                if manifest and not split.query and parts[2:3] == ["attachments"]:
                    if len(parts) == 3 and not post:
                        return self._compose(path, parts[1], cookie, False, head_only)
                    if ((len(parts) == 3 and post) or
                            (len(parts) == 4 and not post and re.fullmatch("[a-f0-9]{64}", parts[3]))):
                        return self._transfer(path, parts, cookie, post, head_only)
                    raise Refused(404, "Unknown attachment.")
                if (manifest is not None and len(parts) == 4 and parts[1] == "employees"
                        and parts[3] == "typing" and not split.query):
                    return self._compose(path, parts[2], cookie, post, head_only)
                if manifest and len(parts) == 3 and parts[2] in ("remove", "answer") and not split.query:
                    return self._compose(path, parts[1], cookie, post, head_only)
                if len(parts) == 3 and parts[2] in ("send", "display") and not split.query:
                    return self._compose(path, parts[1], cookie, post, head_only)
                if post:
                    raise Refused(404, "Unknown route.")
                older = split.query[6:] or None
                rows = self.scope.chat_rows(parts[1:])
                self._recheck_chat(cookie)
                try:
                    data = pages.page([_sha(cookie), self.scope.human], path, rows, older)
                except chat_pages.NotFound:
                    raise Refused(404, "Unknown cursor.")
                except chat_pages.Restart:
                    raise Refused(409, "Refresh history.")
                return self._json(200, data, head_only)
            if not post and parts == ["inbox"]:
                if self.scope.read_only_questions:
                    data = desk_feed.owner_inbox(self.scope)
                    self._recheck_chat(cookie)
                    return self._json(200, data, head_only)
                data = desk_feed.inbox(self.scope, sources)
                # Shared status can lag the receipt. Context submissions do not close asks.
                closed = {(e["home"], e["question_id"]) for e in journal(root)
                          if self.scope.owns(e) and e.get("state") == "accepted" and e.get("kind") in ("answer", *APPROVAL_KINDS)}
                for group in ("needs_you", "you_could"):
                    data[group] = [r for r in data[group] if (r["home"], r["ref"]["id"]) not in closed]
                if data["needs_you"]:
                    self.scope.link_pins(data["needs_you"])
                if self.scope.members is not None:
                    data["team"] = desk_feed.team(self.scope, data["as_of"], closed)
                if data["needs_you"] or self.scope.members is not None:
                    self._recheck_chat(cookie)
                return self._json(200, data, head_only)
            if not (len(parts) == 3 and parts[0] == "q" and SLUG.fullmatch(parts[1])
                    and QID.fullmatch(parts[2])):
                raise Refused(404, "Unknown route.")
            slug, qid = parts[1:]
            if post and self.scope.read_only_questions:
                raise Refused(403, "Read only.")
            scope = "v1/" + slug + "/" + qid
            if post:
                fields = self._check_post(native=True)
                nonce, token = fields["nonce"], fields["token"]
                if (not NONCE.fullmatch(nonce) or not token.isascii()
                        or not hmac.compare_digest(csrf(cookie, scope, nonce), token)):
                    raise Refused(403, "Bad token.")
                return self._submit(cookie, slug, qid, nonce, "answer", fields["answer"], native=True)
            home = self.scope.home(slug)
            row = self.scope.question(home, qid) if home else None
            if row and (row.get("error") or {}).get("code") == "no_response":
                raise Refused(503, "Not confirmed.")
            if not row or row.get("error"):
                raise Refused(404, "Not open.")
            if isinstance(row.get("approval"), dict):
                return self._json(409, {"error": "approval_required"}, head_only)
            nonce = secrets.token_hex(16)
            return self._json(200, dict(question_id=qid, body=row["body"], nonce=nonce,
                                        token=csrf(cookie, scope, nonce)), head_only)

        def _get(self, parts, _query, head_only=False):
            self._check_host()
            if parts == ["pair"]:
                return self._send(200, pair_page(), head_only=head_only)
            cookie = self._authed(redirect=True)
            if not cookie:
                return self._redirect("/pair")
            if self.scope.read_only_questions:
                raise Refused(403, "Use the read-only Desk inbox.")
            if not parts:
                return self._send(200, index_page(self.scope), head_only=head_only)
            if len(parts) == 3 and parts[0] == "q" and QID.match(parts[2]):
                home = self.scope.home(parts[1])
                row = self.scope.question(home, parts[2]) if home else None
                if not row or row.get("error"):
                    raise Refused(404, "No open question for you with that ID.")
                return self._send(200, question_page(root, parts[1], row, cookie), head_only=head_only)
            if len(parts) == 3 and parts[0] == "s" and EID.match(parts[2]):
                home = self.scope.home(parts[1])
                if not home:
                    raise Refused(404, "No such page.")
                # The question comes from the event record (D2(a)); a ?q= from older links is ignored (P1 L1).
                if not any(e.get("event_id") == parts[2] and e.get("home") == parts[1]
                           and self.scope.owns(e) for e in journal(root)):
                    return self._send(200, status_page(root, parts[1], parts[2], {}), head_only=head_only)
                row = contract(home, key_file, "event-status", "--event", parts[2])
                def number(name):
                    value = _query.get(name, ["0"])[0]
                    return value if re.fullmatch(r"[0-9]{1,9}", value) else "999999999"
                cursor = _query.get("cursor", [""])[0]
                args = ["--cursor", cursor] if cursor else []
                replies = contract(home, key_file, "event-reply", "--event", parts[2],
                                   "--index", number("reply"), "--offset", number("offset"), *args)
                return self._send(200, status_page(root, parts[1], parts[2], row, replies), head_only=head_only)
            raise Refused(404, "No such page.")

        def _post(self, parts, _query):
            fields = self._check_post()
            if parts == ["pair"]:
                keep = fields.get("keep") == "1"
                cookie = redeem(root, fields.get("code"), manifest=manifest, keep=keep)
                if cookie is None:
                    return self._send(401, pair_page("That code was not accepted. After 5 wrong tries, or 5 "
                                                     "minutes, run pair again."))
                return self._redirect("/", extra=[("Set-Cookie", "%s=%s; HttpOnly; SameSite=Strict; Path=/; "
                                                   "Max-Age=%d" % (COOKIE, cookie,
                                                                   KEEP_SECONDS if keep else SESSION_SECONDS))])
            cookie = self._authed()
            if self.scope.read_only_questions:
                raise Refused(403, "Read only.")
            if not (len(parts) == 3 and parts[0] == "a" and QID.match(parts[2])):
                raise Refused(404, "No such page.")
            slug, qid = parts[1], parts[2]
            nonce = fields.get("nonce") or ""
            if not NONCE.match(nonce) or not hmac.compare_digest(csrf(cookie, qid, nonce), fields.get("csrf") or ""):
                raise Refused(403, "Bad form token.")
            kind = fields.get("kind") or "answer"
            if kind in APPROVAL_KINDS:
                return self._post_approval(cookie, slug, qid, nonce, kind)
            if kind not in KINDS:
                raise Refused(400, "Unknown button.")
            return self._submit(cookie, slug, qid, nonce, kind, fields.get("answer") or "")

        def _submit(self, cookie, slug, qid, nonce, kind, text, native=False):
            answer = text.strip()
            if not answer or len(answer.encode("utf-8")) > MAX_BODY:
                raise Refused(400, "The answer must be 1 to %d bytes." % MAX_BODY)
            home = self.scope.home(slug)
            if not home:
                raise Refused(409, "That question is not open for you any more.")
            entry = journal_find(root, slug, qid, nonce)
            if entry is not None and not self.scope.owns(entry):
                raise Refused(409, "Not open.")
            if entry is not None and entry.get("kind") != kind:
                raise Refused(409, "This form was already sent as %s; open the question again for a new form."
                              % entry.get("kind"))
            if entry is not None and not entry.get("event_id"):
                # Vesper's P2 review F1: resend without the open check only when the store has this form's
                # event (D2(b) lookup). Otherwise the earlier send never arrived and this is a first send.
                found = lookup(home, key_file, qid, nonce)
                if found == "no_response":
                    if native:
                        raise Refused(503, "Not confirmed.")
                    return self._send(503, page("Not confirmed", (
                        "<p>The desk could not check whether this form arrived (no response). Your text is "
                        "kept below.</p>%s") % answer_form(slug, qid, cookie, nonce=nonce, text=answer,
                                                          kinds=(kind,))))
                if found in (None, "unknown"):
                    # not_routed: never arrived. Any other refusal: the open check below asks the same contract
                    # and fails closed (409), so nothing is sent on a guess.
                    entry = None
            if entry is None:
                # First send of this form: the question must be open for the human now (D1(b)).
                question = self.scope.question(home, qid)
                if ((question or {}).get("error") or {}).get("code") == "no_response":
                    if native:
                        raise Refused(503, "Not confirmed.")
                    return self._send(503, page("Not confirmed", (
                        "<p>The desk could not check the question (no response). Nothing was sent. Your text is "
                        "kept below.</p>%s") % answer_form(slug, qid, cookie, nonce=nonce, text=answer,
                                                          kinds=(kind,))))
                if not question or question.get("error"):
                    # A concurrent send of this same form (a double click) may have closed the question between
                    # our journal/lookup read and this check: its journal entry and stored event say so. Then
                    # this is that send again (the inbound below answers `duplicate`), not a refusal. Only a
                    # found event counts (Vesper's P2 F1); anything else stays a 409.
                    entry = journal_find(root, slug, qid, nonce)
                    found = None
                    if entry is not None and self.scope.owns(entry) and entry.get("kind") == kind:
                        found = entry.get("event_id") or lookup(home, key_file, qid, nonce)
                    if found == "no_response":
                        if native:
                            raise Refused(503, "Not confirmed.")
                        return self._send(503, page("Not confirmed", (
                            "<p>The desk could not check whether this form arrived (no response). Your text is "
                            "kept below.</p>%s") % answer_form(slug, qid, cookie, nonce=nonce, text=answer,
                                                              kinds=(kind,))))
                    if not (isinstance(found, str) and EID.match(found)):
                        raise Refused(409, "That question is not open for you any more.")
                elif kind == "answer" and isinstance(question.get("approval"), dict):
                    raise Refused(409, "This is an approval request: use Approve or Decline, or send your text as "
                                  "context.")
                else:
                    # C1: the sender is the question's recipient as the contract returned it (the home's
                    # default_human). The journal keeps it so the same form sent again is the same line (P2 §3).
                    entry = journal_claim(root, slug, qid, nonce, kind, question["to"], question.get("thread"),
                                          question.get("work_ids"))
            if not self.scope.owns(entry):
                raise Refused(409, "Not open.")
            line = dict(v=1, kind="message", external_id=external_id(qid, nonce), sender=entry["sender"],
                        body=answer, source=SOURCE, thread=entry.get("thread"))
            if kind == "answer":
                line["question_id"] = qid
            else:  # D1/D3: context never answers; it names the question only as generic reply metadata
                line["in_reply_to"] = qid
            self._recheck_chat(cookie)  # after the claim, which waits for a logout-all in progress
            row = contract(home, key_file, "inbound", lines=[line])
            if row.get("result") in ("accepted", "duplicate") and EID.match(str(row.get("event_id") or "")):
                journal_settle(root, slug, qid, nonce, "accepted", event_id=row["event_id"])
                if native:
                    return self._json(200, dict(status="accepted", event_id=row["event_id"]))
                return self._redirect("/s/%s/%s" % (quote(slug), quote(row["event_id"])))
            code = (row.get("error") or {}).get("code") or "rejected"
            if code in FINAL_CODES:
                if code == "invalid_state" and entry.get("state") == "pending":
                    journal_settle(root, slug, qid, nonce, "refused", error_code=code)
                if native:
                    return self._json(409, {"error": "conflict" if code == "conflict" else "not_open"})
                text = ("This form was already sent with different text; the first text is the one on record."
                        if code == "conflict" else
                        "The question was answered elsewhere first (for example on Telegram), so this was not "
                        "recorded.")
                return self._send(409, page("Not recorded", "<p>%s</p><p class='muted'>Your text, for your own "
                                            "copy:</p><pre>%s</pre><p><a href='/'>All questions</a></p>"
                                            % (E(text), E(answer))))
            # Not confirmed (timeout, no response, a transient refusal): the same form again is safe, since the
            # store counts one external_id once. Re-render it with the human's own text (P2 §3 step 4).
            if native:
                raise Refused(503, "Not confirmed.")
            return self._send(503, page("Not confirmed", (
                "<p>Not confirmed (%s). Your text is kept below. Send again: the same form can't be counted "
                "twice.</p>%s") % (E(code), answer_form(slug, qid, cookie, nonce=nonce, text=answer,
                                                         kinds=(kind,)))))

        def _post_approval(self, cookie, slug, qid, nonce, kind):
            """#181 s2: Approve / Decline. The reply text is the record's approve_text (from `channel question`
            now) or "no", sent as the correlated answer. A form already on record is never sent again: it goes to
            its status page, so it can't switch (approve then decline) or carry a text the record no longer has."""
            def again(code_text, status=503):
                return self._send(status, page("Not confirmed", "<p>%s</p>%s" % (
                    E(code_text), approval_form(slug, qid, cookie, nonce=nonce))))
            home = self.scope.home(slug)
            if not home:
                raise Refused(409, "That question is not open for you any more.")
            entry = journal_find(root, slug, qid, nonce)
            if entry is not None and not self.scope.owns(entry):
                raise Refused(409, "Not open.")
            if entry is not None and entry.get("kind") != kind:
                raise Refused(409, "This form was already sent as %s; that answer stands." % entry.get("kind"))
            if entry is not None:
                found = entry.get("event_id") or lookup(home, key_file, qid, nonce)
                if found == "no_response":
                    return again("The desk could not check whether this was received (no response). Press "
                                 "again: it can't count twice.")
                if isinstance(found, str) and EID.match(found):
                    if not entry.get("event_id"):
                        journal_settle(root, slug, qid, nonce, "accepted", event_id=found)
                    return self._redirect("/s/%s/%s" % (quote(slug), quote(found)))
            question = self.scope.question(home, qid)
            if ((question or {}).get("error") or {}).get("code") == "no_response":
                return again("The desk could not check the request (no response). Nothing was sent.")
            if not question or question.get("error"):
                raise Refused(409, "That question is not open for you any more.")
            approval = question.get("approval")
            if not isinstance(approval, dict) or not approval.get("approve_text"):
                raise Refused(409, "This question is not an approval request waiting for an answer. Nothing was "
                              "sent.")
            if entry is None:
                entry = journal_claim(root, slug, qid, nonce, kind, question["to"], question.get("thread"),
                                      question.get("work_ids"))
            body = approval["approve_text"] if kind == "approve" else DECLINE_TEXT
            if not self.scope.owns(entry):
                raise Refused(409, "Not open.")
            line = dict(v=1, kind="message", external_id=external_id(qid, nonce), sender=entry["sender"],
                        body=body, source=SOURCE, thread=entry.get("thread"), question_id=qid)
            self._recheck_chat(cookie)  # after the claim, which waits for a logout-all in progress
            row = contract(home, key_file, "inbound", lines=[line])
            if row.get("result") in ("accepted", "duplicate") and EID.match(str(row.get("event_id") or "")):
                journal_settle(root, slug, qid, nonce, "accepted", event_id=row["event_id"])
                return self._redirect("/s/%s/%s" % (quote(slug), quote(row["event_id"])))
            code = (row.get("error") or {}).get("code") or "rejected"
            if code in FINAL_CODES:
                if entry.get("state") == "pending":
                    journal_settle(root, slug, qid, nonce, "refused", error_code=code)
                return self._send(409, page("Not recorded", "<p>The request was answered elsewhere first, so "
                                            "this was not recorded.</p><p><a href='/'>All questions</a></p>"))
            return again("Not confirmed (%s). Press again: it can't count twice." % code)

        def _guard(self, fn, *args):
            native = False
            try:
                parts, query = self._parts()
                native = parts[:2] == ["api", "v1"]
                if not desk_policy.legacy():
                    if native:
                        return self._json(403, {"error": "forbidden", "message": desk_policy.REFUSAL}, *args)
                    return self._send(403, page("Refused", desk_policy.REFUSAL), head_only=self.command == "HEAD")
                if native:
                    return self._native(parts[2:], *args)
                fn(parts, query, *args)
            except Refused as exc:
                if native:
                    code = {400: "invalid", 401: "not_paired", 403: "forbidden", 404: "not_open",
                            409: "not_open", 503: "not_confirmed"}.get(exc.status, "error")
                    error = {"error": code}
                    if exc.status in (401, 413, 415):
                        error["message"] = str(exc)
                    return self._json(exc.status, error, *args)
                self._send(exc.status, page("Refused", "<p>%s</p>" % E(str(exc))))
            except Exception as exc:  # noqa: BLE001 - never a traceback page
                if native:
                    return self._json(500, {"error": "error"}, *args)
                self._send(500, page("Error", "<p>%s</p>" % E(type(exc).__name__)))

        def do_GET(self):
            with gate.request():
                self._guard(self._get)

        def do_HEAD(self):
            with gate.request():
                self._guard(self._get, True)

        def do_POST(self):
            with gate.request():
                self._guard(self._post)

        def _refuse(self):
            self._send(405, page("Method not allowed", "<p>GET and form POST only.</p>"))

        do_PUT = do_DELETE = do_PATCH = _refuse

        def log_message(self, fmt, *args):  # never log paths, forms or headers
            pass
    Handler.change_list = staticmethod(change_list)
    return Handler


def _drain_groups(root, manifest, stop):
    """One bounded contract at a time. Restart from durable progress, even
    without an open client. The marker is a hint, never authorization.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = PACKAGE_ROOT + os.pathsep + env.get("PYTHONPATH", "")
    while not stop.is_set():
        try:
            if not (root / "answer-desk" / "groups.json").is_file():
                return
            subprocess.run([sys.executable, "-m", "synthetics.group_contract", "dispatch"],
                           input=json.dumps(dict(root=str(root), pin=manifest)),
                           capture_output=True, text=True, env=env, timeout=CONTRACT_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            pass  # queued rows remain visible; lost acks are safe to replay
        stop.wait(2)


def serve(root, key_file, port=DEFAULT_PORT, ready=None, *, manifest=None, sources=(desk_feed.local,), report=None,
          follow=None):
    """`follow(change_list, stop)` runs beside the requests and may replace the pinned list (desk_follow.py)."""
    desk_policy.require_legacy()
    key_file = Path(key_file).expanduser().resolve()
    mode = key_file.stat().st_mode
    if mode & 0o077:
        raise ValueError("Key file %s must not be readable by group or others (chmod 600)." % key_file)
    root = Path(root).resolve()
    state_dir(root)
    desk_enrollment.load(root, manifest)  # never announce readiness during recovery
    server = ThreadingHTTPServer((BIND, port), make_handler(root, key_file, manifest=manifest, sources=sources,
                                                              report=report))
    # shutdown() stops admission. The launcher must wait for serve() to
    # return: server_close() joins non-daemon workers, including keyed calls.
    server.daemon_threads = False
    stop = threading.Event()
    drain = follower = None
    try:
        if manifest and (root / "answer-desk" / "groups.json").is_file():
            thread = threading.Thread(target=_drain_groups, args=(root, manifest, stop))
            thread.start()
            drain = thread
        if follow is not None:
            thread = threading.Thread(target=follow, args=(server.RequestHandlerClass.change_list, stop))
            thread.start()
            follower = thread
        if ready is not None:
            ready(server)
        server.serve_forever()
    finally:
        stop.set()
        if drain is not None:
            drain.join()
        if follower is not None:
            follower.join()
        server.server_close()
