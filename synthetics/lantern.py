"""Lantern (#177 (2)): the optional telemetry exporter. docs/lantern.md.

One process per company, off unless the owner writes ``<company root>/lantern/config.json``. Each pass opens every
listed home's state.sqlite3 read-only (sqlro.connect_ro), reads ``audit`` rows after that home's cursor, maps them
through a closed allowlist to ingest-contract v1 envelopes (noteling/synthetics-telemetry docs/contract.md) and POSTs
them with that home's token. The audit log is the queue: the cursor moves only after a 200, so a server outage loses
nothing and Lantern keeps no second copy. Lantern's own state (cursor per home, last result) is a 0600 file next to
the config; it never writes to a home. The worker is untouched.

Design: reviews/i177-2/P0.md r0 (Vesper), Codex GO with F1-F3 (event-f1253958): F1 local paths never leave as host
paths; F2 a ``start: now`` cursor and its open-work snapshot come from one read transaction; F3 inside an employee
session only ``status``, ``check`` and runs on temp homes (tests) are allowed. F4 (Codex event-68fd914a): the start
snapshot also carries every open question, and a home started before that gets one catch-up snapshot of them.

Now v2 (telemetry S6b; reviews/telemetry/nowv2/P0.md, Codex GO event-5c1f82b1): with ``"contract": 2`` in the config
every line is a contract v2 envelope, run.ended carries a closed ``failure`` class, and each pass may add one
``employee.health`` observation per home: worker liveness from the pid in ``worker.lock`` (read as text, then
``kill(pid, 0)`` and a ``ps`` command check; Lantern never locks), the pause reason/kind/next_try_at from
``shared/status.json``, and the count and oldest time of pending waking inputs. Counts, enums and times only.
The default is contract 1 (nothing new is sent): a v1 server rejects v2 lines and the cursor moves past them.

Privacy rule: every SELECT below names only allowlisted columns or JSON paths, so descriptions, notes, run summaries,
event, message and question bodies, memories and evidence ``check`` blobs never reach this process. Output keys are
checked against OUTPUT_ALLOWLIST before a line is sent.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import roster, sqlro
from .store import BACKGROUND_MAX_DELAY_SECONDS

VERSION = 1                     # the config and state file format
CONTRACTS = (1, 2)              # ingest contract versions Lantern can send; config "contract", default 1
SESSION_ENV = "SYNTHETICS_SESSION_RUN"
DIR = "lantern"
CONFIG = "config.json"
STATE = "state.json"

ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|\+00:00)$")
STATUSES = ("ready", "waiting", "done", "cancelled")
RUN_OUTCOMES = ("finished", "failed", "interrupted")
NAME_MAX, TITLE_MAX, WAITING_FOR_MAX, REF_MAX, NOTE_MAX, LIST_MAX = 120, 200, 300, 300, 200, 50

MAX_LINES = 500                 # contract: at most 500 lines ...
MAX_BYTES = 512 * 1024          # ... and 512 KiB per batch
READ_ROWS = 2000                # audit rows read per query
DEFAULT_INTERVAL = 30
SEEN_EVERY = timedelta(minutes=15)
HEALTH_EVERY = timedelta(minutes=2)  # contract 2: employee.health on change, and at least this often
PS_TIMEOUT = 5
HTTP_TIMEOUT = 20
BACKOFF_FIRST, BACKOFF_MAX = 30, 900
RETRY_AFTER_DEFAULT, RETRY_AFTER_MAX = 30, 300
PAUSE_CODES = (401, 403, 411, 413, 415)
LAG_PROBLEM = timedelta(minutes=10)
REJECTS_KEPT = 20

CONFIG_KEYS = {"v", "url", "interval_s", "homes", "contract"}
HOME_KEYS = {"home", "token_file", "start"}

WORK_ACTIONS = "work.%"
RUN_STARTED = ("run.started",)
RUN_ENDED = ("run.finished", "run.failed", "run.interrupted", "run.cost_backfilled")
QUESTION_OPENED = ("question.asked",)
QUESTION_CLOSED = {"question.answered": "answered", "question.resolved": "answered", "question.closed": "closed",
                   "question.withdrawn": "withdrawn"}
EXPORTED_ACTIONS = RUN_STARTED + RUN_ENDED + QUESTION_OPENED + tuple(QUESTION_CLOSED)

# Every value Lantern reads from a home. Nothing else is selected.
QUERIES = {
    "identity": "SELECT id, json_extract(data, '$.name'), json_extract(data, '$.role') FROM identity LIMIT 1",
    "max_seq": "SELECT COALESCE(MAX(seq), 0) FROM audit",
    "rows": (
        "SELECT seq, at, action, "
        "json_extract(data, '$.id'), json_extract(data, '$.title'), json_extract(data, '$.status'), "
        "json_extract(data, '$.priority'), json_extract(data, '$.waiting_for'), json_extract(data, '$.wake_at'), "
        "json_extract(data, '$.waiting_question_ids'), json_extract(data, '$.waiting_question_id'), "
        "json_extract(data, '$.updated_at'), json_type(data, '$.routine'), json_array_length(data, '$.evidence'), "
        "json_extract(data, '$.started_at'), json_extract(data, '$.finished_at'), json_extract(data, '$.cost'), "
        "json_extract(data, '$.work_ids'), json_extract(data, '$.attribution.recorded'), "
        "json_extract(data, '$.event_ids'), json_extract(data, '$.to_id'), json_extract(data, '$.to'), "
        "json_extract(data, '$.work_id'), json_extract(data, '$.created_at'), json_extract(data, '$.answered_at'), "
        "json_extract(data, '$.withdrawn_at'), json_extract(data, '$.provider.kind'), "
        "json_extract(data, '$.failure_kind') "
        "FROM audit WHERE seq > ? AND seq <= ? AND (action LIKE 'work.%%' OR action IN (%s)) ORDER BY seq LIMIT ?"
        % ",".join("'%s'" % a for a in EXPORTED_ACTIONS)),
    "open_works": (
        "SELECT json_extract(data, '$.id'), json_extract(data, '$.title'), json_extract(data, '$.status'), "
        "json_extract(data, '$.priority'), json_extract(data, '$.waiting_for'), json_extract(data, '$.wake_at'), "
        "json_extract(data, '$.waiting_question_ids'), json_extract(data, '$.waiting_question_id'), "
        "json_extract(data, '$.updated_at'), json_type(data, '$.routine') "
        "FROM works WHERE json_extract(data, '$.status') IN ('ready', 'waiting') ORDER BY id"),
    # F4: questions still open at a snapshot (never the body)
    "open_questions": (
        "SELECT json_extract(data, '$.id'), json_extract(data, '$.to_id'), json_extract(data, '$.to'), "
        "json_extract(data, '$.work_id'), json_extract(data, '$.created_at') "
        "FROM questions WHERE json_extract(data, '$.status') = 'open' ORDER BY id"),
    "prev_evidence": (
        "SELECT json_array_length(data, '$.evidence') FROM audit WHERE record_id = ? AND action LIKE 'work.%' "
        "AND seq < ? ORDER BY seq DESC LIMIT 1"),
    "evidence": (
        "SELECT CAST(j.key AS INTEGER), json_extract(j.value, '$.level'), json_extract(j.value, '$.ref'), "
        "json_extract(j.value, '$.ref_kind'), json_extract(j.value, '$.note') "
        "FROM audit, json_each(audit.data, '$.evidence') AS j WHERE audit.seq = ? AND CAST(j.key AS INTEGER) >= ? "
        "ORDER BY CAST(j.key AS INTEGER)"),
    "run_woke": "SELECT work_id FROM run_works WHERE run_id = ? AND how = 'woke' ORDER BY rowid",
    "event_works": (
        "SELECT json_extract(data, '$.work_id'), json_extract(data, '$.work_ref.id'), "
        "json_extract(data, '$.work_ref.found'), json_extract(data, '$.work_ref.valid') FROM events WHERE id = ?"),
    "sent_works": (
        "SELECT json_extract(data, '$.work_id') FROM messages WHERE json_extract(data, '$.sender') IS NOT NULL "
        "AND json_extract(data, '$.work_id') IS NOT NULL AND json_extract(data, '$.created_at') >= ? "
        "AND json_extract(data, '$.created_at') <= ?"),
    "company": "SELECT seq, id, batch, kind, author, run, at, body FROM entries ORDER BY seq",
    # contract 2: pending inputs that would wake a session (store.event_waking): not a held routine work_due
    # (store.admission_held: the routine is quarantined or not ready), and not a background input younger than
    # BACKGROUND_MAX_DELAY_SECONDS (store.event_wakes; the parameter is the cutoff stamp, now minus that delay,
    # in store.timestamp's format; a background input without a stamp wakes, as there). Count and oldest only.
    "inbox": (
        "SELECT COUNT(*), MIN(json_extract(e.data, '$.created_at')) FROM events AS e "
        "WHERE e.processed_run IS NULL AND (json_extract(e.data, '$.level') IS NOT 'background' "
        "OR json_extract(e.data, '$.created_at') IS NULL OR json_extract(e.data, '$.created_at') <= ?) "
        "AND NOT (json_extract(e.data, '$.kind') = 'work_due' AND EXISTS (SELECT 1 FROM works AS w "
        "WHERE w.id = json_extract(e.data, '$.work_id') AND json_type(w.data, '$.routine') = 'object' "
        "AND (COALESCE(json_type(w.data, '$.routine.quarantine'), 'null') NOT IN ('null', 'false') "
        "OR json_extract(w.data, '$.status') IS NOT 'ready')))"),
}

ENVELOPE_KEYS = {"v", "id", "type", "occurred_at", "source", "seq", "employee", "data"}
EVIDENCE_KEYS = {"level", "kind", "ref", "note"}
OUTPUT_ALLOWLIST = {
    "employee.seen": {"name", "role", "kind"},
    "work.upsert": {"work_id", "title", "status", "kind", "priority", "waiting_for", "wake_at", "waiting_on",
                    "updated_at"},
    "work.evidence": {"work_id", "items"},
    "run.started": {"run_id", "started_at", "work_ids"},
    "run.ended": {"run_id", "started_at", "ended_at", "outcome", "cost_usd", "work_ids", "attribution"},
    "question.opened": {"question_id", "to", "to_kind", "work_id", "asked_at"},
    "question.closed": {"question_id", "outcome", "closed_at"},
}
# contract 2 = contract 1 + run.ended "failure" + the type employee.health (telemetry docs/contract.md v2)
OUTPUT_ALLOWLIST_V2 = dict(OUTPUT_ALLOWLIST)
OUTPUT_ALLOWLIST_V2["run.ended"] = OUTPUT_ALLOWLIST["run.ended"] | {"failure"}
OUTPUT_ALLOWLIST_V2["employee.health"] = {"alive", "alive_how", "paused", "inbox_pending", "inbox_oldest_at",
                                          "observed_at"}
ALLOWLISTS = {1: OUTPUT_ALLOWLIST, 2: OUTPUT_ALLOWLIST_V2}
PAUSED_KEYS = {"reason", "kind", "until"}
# run.provider.kind (#98/#138/#142) -> failure class; run.failure_kind (store.RUN_FAILURE_KINDS) -> failure class
PROVIDER_FAILURES = {"quota": "provider_quota", "outage": "provider_outage", "auth": "provider_auth",
                     "slept": "host_slept"}
# #325: only local status distinguishes cuts; contract 2 continues to see a timeout.
RUN_FAILURES = {"timeout": "timeout", "slept": "host_slept", "cut": "timeout"}
# shared/status.json session.paused.reason (engine) -> contract reason; anything else -> "other"
PAUSE_REASONS = {"daily_limit": "daily_limit", "provider_unavailable": "provider",
                 "recent_failures": "recent_failures", "host_slept": "host_slept"}
PAUSE_KINDS = ("quota", "outage", "auth", "slept")
EVIDENCE_LEVELS = {"attempted": "attempted", "observed": "observed", "verified": "verified",
                   "operator-override": "override"}
_PR_URL = re.compile(r"\Ahttps://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+(?:[/?#]\S*)?\Z")
_COMMIT = re.compile(r"\A[0-9a-f]{40}\Z")
_HOME_DIR = re.compile(r"/(?:Users|home)/[^/\s]+")


def background_cutoff(now):
    """contract 2 inbox: a background input created at or before this stamp wakes a session
    (store.event_wakes: age >= BACKGROUND_MAX_DELAY_SECONDS), so it counts as pending."""
    cut = now.astimezone(timezone.utc) - timedelta(seconds=BACKGROUND_MAX_DELAY_SECONDS)
    return cut.isoformat(timespec="microseconds").replace("+00:00", "Z")


class LanternError(ValueError):
    """A named refusal; ``code`` is stable, the message never contains a token."""

    def __init__(self, code, message):
        ValueError.__init__(self, message)
        self.code = code


# ---------------------------------------------------------------------------------------------------------
# Paths, config, tokens, state

def lantern_dir(root):
    return Path(root) / DIR


def default_root(home):
    return roster.root_of_home(Path(home).expanduser().resolve())


def load_config(root, insecure_dev=False):
    """The owner-written config, validated; None when there is none (Lantern is off)."""
    path = lantern_dir(root) / CONFIG
    if not path.is_file():
        return None
    raw = path.read_bytes()
    try:
        cfg = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise LanternError("config_invalid", "%s is not JSON" % path)
    if not isinstance(cfg, dict) or cfg.get("v") != VERSION:
        raise LanternError("config_invalid", '%s must be a JSON object with "v": 1' % path)
    unknown = sorted(set(cfg) - CONFIG_KEYS)
    if unknown:
        raise LanternError("config_invalid", "%s has unknown keys %s" % (path, ", ".join(unknown)))
    url = cfg.get("url")
    parts = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    if parts is None or not parts.netloc or parts.scheme not in ("https", "http"):
        raise LanternError("config_invalid", "%s: url must be an https:// ingest URL" % path)
    if parts.scheme == "http" and not insecure_dev:
        raise LanternError("insecure_url", "%s: url is http://; tokens would travel in clear. Use https://, or "
                                           "--insecure-dev for a local test server" % path)
    interval = cfg.get("interval_s", DEFAULT_INTERVAL)
    if isinstance(interval, bool) or not isinstance(interval, int) or not 5 <= interval <= 3600:
        raise LanternError("config_invalid", "%s: interval_s must be an integer 5-3600" % path)
    homes = cfg.get("homes")
    if not isinstance(homes, dict) or not homes:
        raise LanternError("config_invalid", "%s: homes must name at least one employee" % path)
    out = {}
    for emp, item in homes.items():
        if not ID_RE.match(emp) or not isinstance(item, dict):
            raise LanternError("config_invalid", "%s: bad home entry %r" % (path, emp))
        extra = sorted(set(item) - HOME_KEYS)
        if extra:
            raise LanternError("config_invalid", "%s: home %s has unknown keys %s" % (path, emp, ", ".join(extra)))
        home, token_file = item.get("home"), item.get("token_file")
        for name, value in (("home", home), ("token_file", token_file)):
            if not isinstance(value, str) or not os.path.isabs(value):
                raise LanternError("config_invalid", "%s: home %s: %s must be an absolute path" % (path, emp, name))
        start = item.get("start", "now")
        if start not in ("now", "all"):
            raise LanternError("config_invalid", '%s: home %s: start must be "now" or "all"' % (path, emp))
        out[emp] = {"home": os.path.normpath(home), "token_file": token_file, "start": start}
    contract = cfg.get("contract", 1)
    if isinstance(contract, bool) or contract not in CONTRACTS:
        raise LanternError("config_invalid", '%s: contract must be 1 or 2 (send 2 only once the server accepts v2)'
                           % path)
    return {"url": url, "interval_s": interval, "homes": out, "contract": contract,
            "sig": hashlib.sha256(raw).hexdigest()}


def read_token(path):
    """The ingest token. Refused unless a regular file owned by this user with no group/other bits."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as error:
        raise LanternError("token_unreadable", "token file %s: %s" % (path, error.strerror or error))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise LanternError("token_unreadable", "token file %s is not a regular file" % path)
        if st.st_uid != os.geteuid():
            raise LanternError("token_owner", "token file %s is not owned by this user" % path)
        if st.st_mode & 0o077:
            raise LanternError("token_mode", "token file %s is readable by others (mode %o); run chmod 600 on it"
                               % (path, stat.S_IMODE(st.st_mode)))
        data = os.read(fd, 4096)
    finally:
        os.close(fd)
    token = data.decode("utf-8", "replace").strip()
    if not token or any(c.isspace() for c in token):
        raise LanternError("token_empty", "token file %s holds no single-line token" % path)
    return token


def _token_sig(path):
    try:
        st = os.stat(path)
    except OSError:
        return "missing"
    return "%d:%d:%d:%o" % (st.st_ino, st.st_mtime_ns, st.st_size, stat.S_IMODE(st.st_mode))


def _pause_sig(cfg, home_cfg):
    """A pause lasts until the config or that home's token file changes (D6)."""
    return hashlib.sha256(("%s|%s" % (cfg["sig"], _token_sig(home_cfg["token_file"]))).encode()).hexdigest()


def _new_home_state():
    return {"cursor": None, "started_seq": None, "started_at": None, "last_ok_at": None, "last_error_code": None,
            "last_error_at": None, "last_batch": None, "sent_total": 0, "rejected_total": 0, "last_rejects": [],
            "paused": None, "paused_sig": None, "retry_at": None, "backoff_s": 0, "last_seen_at": None,
            "clipped": {}, "masked": 0, "last_health": None, "questions_snapshot_seq": None}


def load_state(root):
    path = lantern_dir(root) / STATE
    if not path.is_file():
        return {"v": VERSION, "homes": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        raise LanternError("state_invalid", "%s is not JSON; move it aside to restart from the config" % path)
    if not isinstance(state, dict) or not isinstance(state.get("homes"), dict):
        raise LanternError("state_invalid", "%s has no homes object" % path)
    for item in state["homes"].values():
        for key, value in _new_home_state().items():
            item.setdefault(key, value)
    return state


def save_state(root, state):
    """Atomic 0600 write (temp name in the same directory, fsync, rename)."""
    directory = lantern_dir(root)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / STATE
    temp = directory / (".%s.%d.tmp" % (STATE, os.getpid()))
    fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, sort_keys=True, indent=1)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise
    os.replace(str(temp), str(target))


# ---------------------------------------------------------------------------------------------------------
# F3: inside an employee session, only temp homes

def _temp_base():
    return os.path.realpath(tempfile.gettempdir())


def is_temp_path(path):
    real, base = os.path.realpath(str(path)), _temp_base()
    return real != base and real.startswith(base + os.sep)


def guard_session(root, cfg, what):
    """F3: ``once``/``run`` read real homes and send them to a server; a model session may do that only for temp
    homes (tests). Outside a session (the owner's LaunchAgent, the operator) there is no restriction."""
    if not os.environ.get(SESSION_ENV):
        return
    real = [str(root)] if not is_temp_path(root) else []
    real += [h["home"] for _, h in sorted((cfg or {}).get("homes", {}).items()) if not is_temp_path(h["home"])]
    if real:
        raise LanternError("session_refused",
                           "lantern %s reads employee homes and sends them to the telemetry server, so inside an "
                           "employee session (%s is set) it runs only on temp homes. Run it outside a session: the "
                           "owner's LaunchAgent or the operator's shell. Not temp: %s"
                           % (what, SESSION_ENV, ", ".join(real)))


# ---------------------------------------------------------------------------------------------------------
# Text safety (D5) and refs (Q4 + F1)

def _clip(text, cap, counts, name):
    if len(text) > cap:
        counts[name] = counts.get(name, 0) + 1
        return text[:cap - 1] + "…"
    return text


def _local_ref(ref, root):
    """F1: a local path leaves only relative to the company root, else as its basename."""
    path = ref
    if path.startswith("file://"):
        path = urllib.parse.unquote(urllib.parse.urlsplit(path).path)
    elif path.startswith("file:"):
        path = path[len("file:"):]
    path = os.path.normpath(os.path.expanduser(path))
    base = os.path.normpath(str(root))
    if path.startswith(base + os.sep):
        return os.path.relpath(path, base)
    return os.path.basename(path) or "file"


def _is_local_path(ref):
    return ref.startswith(("/", "~", "file:"))


class Text:
    """Scrub host paths, mask secrets, clip to the contract cap. Deterministic, so re-sent ids keep one payload."""

    def __init__(self, root):
        self.root = os.path.normpath(str(root))
        self.counts = {}
        self.masked = 0

    def __call__(self, value, cap, name, empty=None):
        if value is None:
            return empty
        text = str(value)
        if not text:
            return empty
        text = text.replace(self.root + os.sep, "").replace(self.root, ".")
        text = _HOME_DIR.sub("~", text)  # F1: no /Users/<name> or /home/<name> leaves
        from .satchel import detect
        hits = detect(text)
        if hits:
            self.masked += 1
            text = "[masked: %s]" % ",".join(sorted({kind for _, _, kind in hits}))
        return _clip(text, cap, self.counts, name)


def evidence_kind(ref, ref_kind):
    """Q4 table: (contract kind, needs local-path handling)."""
    if ref_kind == "override" or ref is None:
        return "other", False
    if _PR_URL.match(ref):
        return "pr", False
    if _COMMIT.match(ref):
        return "commit", False
    if ref.startswith(("message-", "event-", "question-")):
        return "answer", False
    if ref.startswith(("memory-", "run-", "work-")):
        return "other", False
    if ref_kind == "file" or _is_local_path(ref):
        return "file", _is_local_path(ref)
    if ref.startswith(("https://", "http://")):
        return "url", False
    return "other", False


# ---------------------------------------------------------------------------------------------------------
# Mapping

def _ts(value):
    return value if isinstance(value, str) and TS_RE.match(value) else None


def _id(value):
    return value if isinstance(value, str) and ID_RE.match(value) else None


def _ids(values, keep_order=False):
    good = [v for v in values if _id(v)]
    if keep_order:
        seen, out = set(), []
        for v in good:
            if v not in seen:
                seen.add(v)
                out.append(v)
        return out[:LIST_MAX]
    return sorted(set(good))[:LIST_MAX]


def _json_list(text):
    if text is None:
        return []
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def company_people(root):
    """The company roster fold (people + aliases), read-only; empty when there is no company log."""
    path = roster.company_path(root)
    if not path.is_file():
        return roster.company_fold([])
    conn = sqlro.connect_ro(path)
    try:
        rows = conn.execute(QUERIES["company"]).fetchall()
    finally:
        conn.close()
    return roster.company_fold([{"seq": r[0], "id": r[1], "batch": r[2], "kind": r[3], "author": r[4], "run": r[5],
                                 "at": r[6], "body": json.loads(r[7])} for r in rows])


def check_keys(event):
    if set(event) - ENVELOPE_KEYS:
        raise AssertionError("envelope keys outside the allowlist: %s" % sorted(set(event) - ENVELOPE_KEYS))
    allowed = ALLOWLISTS[event["v"]][event["type"]]
    if set(event["data"]) != allowed:
        raise AssertionError("%s data keys %s != allowlist %s" % (event["type"], sorted(event["data"]),
                                                                   sorted(allowed)))
    if event["type"] == "work.evidence":
        for item in event["data"]["items"]:
            if set(item) != EVIDENCE_KEYS:
                raise AssertionError("evidence item keys %s != %s" % (sorted(item), sorted(EVIDENCE_KEYS)))
    if event["type"] == "employee.health" and event["data"]["paused"] is not None:
        if set(event["data"]["paused"]) != PAUSED_KEYS:
            raise AssertionError("paused keys %s != %s" % (sorted(event["data"]["paused"]), sorted(PAUSED_KEYS)))


# ---------------------------------------------------------------------------------------------------------
# contract 2: health observations (read-only; never a lock, never a write)

def _ps_command(pid):
    import subprocess
    result = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=PS_TIMEOUT, check=False)
    return result.stdout.decode("utf-8", "replace").strip() if result.returncode == 0 else ""


def _is_worker_command(command, home):
    """The ps command line of `synthetics --home HOME serve` (guards against a reused pid after a crash)."""
    padded = " %s " % command
    homes = {os.path.normpath(str(home)), os.path.realpath(str(home))}
    return (" -m synthetics " in padded and " serve " in padded
            and any(" --home %s " % h in padded for h in homes))


def liveness(home, kill=os.kill, ps=_ps_command):
    """(alive, alive_how) of HOME's worker. worker.lock is read as plain text, never locked (a flock probe can make
    a starting worker fail with WorkerBusy). No lock file, a dead pid or another program -> False; an empty or
    non-numeric pid (a worker between open and write), EPERM or a failed ps -> None (could not tell)."""
    try:
        with open(os.path.join(str(home), "worker.lock"), "rb") as handle:
            text = handle.read(64).decode("ascii", "replace").strip()
    except FileNotFoundError:
        return False, "none"
    except OSError:
        return None, "none"
    if not text.isdigit() or not 0 < int(text) < 1 << 31:
        return None, "none"
    pid = int(text)
    try:
        kill(pid, 0)
    except ProcessLookupError:
        return False, "pid"
    except PermissionError:
        return None, "pid"
    except OSError:
        return None, "pid"
    try:
        command = ps(pid)
    except Exception:  # noqa: BLE001 - ps missing or timed out: could not tell
        return None, "pid"
    if not command:
        return False, "pid"  # the pid ended between kill and ps
    return _is_worker_command(command, home), "pid"


def _session_status(home):
    try:
        with open(os.path.join(str(home), "shared", "status.json"), "rb") as handle:
            value = json.loads(handle.read(1 << 20).decode("utf-8"))
    except (OSError, ValueError):
        return None
    session = value.get("session") if isinstance(value, dict) else None
    return session if isinstance(session, dict) else None


def paused_of(home):
    """session.paused of HOME's shared/status.json as {reason, kind, until}; None without a pause or a file."""
    paused = (_session_status(home) or {}).get("paused")
    if not isinstance(paused, dict) or not paused.get("reason"):
        return None
    kind = paused.get("kind")
    return {"reason": PAUSE_REASONS.get(paused.get("reason"), "other"),
            "kind": kind if kind in PAUSE_KINDS else None, "until": _ts(paused.get("next_try_at"))}


def failure_class(outcome, provider_kind, failure_kind):
    """run.ended data.failure (contract 2): None unless the run failed; provider refusals first, then the engine's
    failure_kind; a failed run with neither (older rows included) is "error"."""
    if outcome != "failed":
        return None
    if provider_kind is not None:
        return PROVIDER_FAILURES.get(provider_kind, "error")
    return RUN_FAILURES.get(failure_kind, "error")


def encode(event):
    check_keys(event)
    return (json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


class Exporter:
    """Maps one home's audit rows to envelopes. Holds a read-only connection; never writes."""

    def __init__(self, conn, employee, root, company=None, contract=1):
        self.conn = conn
        self.contract = contract
        self.employee = employee
        self.root = root
        self.company = company if company is not None else roster.company_fold([])
        self.text = Text(root)
        # work id -> (audit seq, evidence length) of the last row mapped. Used only for a later row (seq above it), so a
        # row mapped again after an unsent batch reads its predecessor from the audit log, never from this cache.
        self.evidence_len = {}
        self.skipped = {}

    def _skip(self, why):
        self.skipped[why] = self.skipped.get(why, 0) + 1

    def _env(self, eid, etype, at, data, seq=None):
        e = {"v": self.contract, "id": eid, "type": etype, "occurred_at": at, "source": self.employee,
             "employee": self.employee, "data": data}
        if seq is not None:
            e["seq"] = seq
        return e

    def identity(self):
        row = self.conn.execute(QUERIES["identity"]).fetchone()
        if row is None:
            raise LanternError("home_empty", "home of %s has no identity" % self.employee)
        if row[0] != self.employee:
            raise LanternError("home_mismatch", "configured as %s but the home's identity is %s"
                               % (self.employee, row[0]))
        return row

    def official(self, name, role):
        """S6c: the company roster's name and role (the official profile) win over the home's identity row, which
        can be stale; each field falls back on its own, and a retired roster entry is ignored."""
        person = (self.company.get("people") or {}).get(self.employee)
        if not isinstance(person, dict) or person.get("retired"):
            return name, role
        return (person.get("name") or name), (person.get("role") or role)

    def seen(self, now):
        _, name, role = self.identity()
        name, role = self.official(name, role)
        minute = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
        return self._env("%s:seen:%sZ" % (self.employee, minute), "employee.seen", minute + ":00Z", {
            "name": self.text(name or self.employee, NAME_MAX, "name") or self.employee,
            "role": self.text(role, NAME_MAX, "role"), "kind": "employee"})

    def health(self, home, now, live=None):
        """contract 2: one employee.health observation; its id is per minute, so a resend is a duplicate."""
        alive, how = (live or liveness)(home)
        count, oldest = self.conn.execute(QUERIES["inbox"], (background_cutoff(now),)).fetchone()
        minute = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
        at = minute + ":00Z"
        return self._env("%s:health:%sZ" % (self.employee, minute), "employee.health", at, {
            "alive": alive, "alive_how": how, "paused": paused_of(home),
            "inbox_pending": count if _is_int(count) and count >= 0 else 0,
            "inbox_oldest_at": _ts(oldest) if count else None, "observed_at": at})

    # -- works ---------------------------------------------------------------------------------------
    def _work_data(self, wid, title, status, prio, waiting_for, wake_at, wq_ids, wq_id, updated_at, routine, at):
        waiting_on = _ids(_json_list(wq_ids) or ([wq_id] if wq_id else []))
        return {"work_id": wid, "title": self.text(title, TITLE_MAX, "title") or wid, "status": status,
                "kind": "routine" if routine == "object" else "assignment",
                "priority": prio if _is_int(prio) else None,
                "waiting_for": self.text(waiting_for, WAITING_FOR_MAX, "waiting_for"),
                "wake_at": _ts(wake_at), "waiting_on": waiting_on, "updated_at": _ts(updated_at) or at}

    def _prev_evidence(self, wid, seq):
        cached = self.evidence_len.get(wid)
        if cached is not None and cached[0] < seq:
            return cached[1]
        row = self.conn.execute(QUERIES["prev_evidence"], (wid, seq)).fetchone()
        return row[0] if row and _is_int(row[0]) else 0

    def _evidence(self, seq, wid, at, start):
        items = []
        for _, level, ref, ref_kind, note in self.conn.execute(QUERIES["evidence"], (seq, start)):
            level = EVIDENCE_LEVELS.get(level)
            if level is None:
                self._skip("evidence_level")
                continue
            kind, local = evidence_kind(ref if isinstance(ref, str) else None, ref_kind)
            if ref is None or ref_kind == "override":
                ref = "operator-override" if ref_kind == "override" else "none"
            ref = str(ref)
            if local:
                ref = _local_ref(ref, self.root)
            items.append({"level": level, "kind": kind, "ref": self.text(ref, REF_MAX, "ref") or "none",
                          "note": self.text(note, NOTE_MAX, "note")})
        out = []
        for n in range(0, len(items), LIST_MAX):
            eid = "%s:%d:ev" % (self.employee, seq) + ("" if n == 0 else str(n // LIST_MAX))
            out.append(self._env(eid, "work.evidence", at, {"work_id": wid, "items": items[n:n + LIST_MAX]}, seq))
        return out

    # -- rows ----------------------------------------------------------------------------------------
    def row_events(self, row):
        """Envelopes for one audit row."""
        (seq, at, action, rid, title, status, prio, waiting_for, wake_at, wq_ids, wq_id, updated_at, routine,
         ev_len, started, finished, cost, work_ids, recorded, event_ids, to_id, to_alias, work_id, created,
         answered_at, withdrawn_at, provider_kind, failure_kind) = row
        at = _ts(at)
        if at is None:
            self._skip("bad_at")
            return []
        if action.startswith("work."):
            if not (_id(rid) and status in STATUSES and title):
                self._skip("work_row")
                return []
            out = [self._env("%s:%d" % (self.employee, seq), "work.upsert", at, self._work_data(
                rid, title, status, prio, waiting_for, wake_at, wq_ids, wq_id, updated_at, routine, at), seq)]
            if _is_int(ev_len):
                prev = self._prev_evidence(rid, seq)
                if ev_len > prev:
                    out += self._evidence(seq, rid, at, prev)
                self.evidence_len[rid] = (seq, ev_len)
            return out
        if action in RUN_STARTED:
            if not (_id(rid) and _ts(started)):
                self._skip("run_row")
                return []
            woke = _ids([r[0] for r in self.conn.execute(QUERIES["run_woke"], (rid,))], keep_order=True)
            return [self._env("%s:%d" % (self.employee, seq), "run.started", at, {
                "run_id": rid, "started_at": started, "work_ids": woke or None}, seq)]
        if action in RUN_ENDED:
            if not (_id(rid) and _ts(started) and _ts(finished) and status in RUN_OUTCOMES):
                self._skip("run_row")
                return []
            if recorded in (1, True):
                works, how = _ids(_json_list(work_ids)), "recorded"
            else:
                found = []
                for event_id in _json_list(event_ids):
                    hit = self.conn.execute(QUERIES["event_works"], (event_id,)).fetchone() if _id(event_id) else None
                    if hit:
                        found.append(hit[0] or (hit[1] if hit[2] and hit[3] else None))
                found += [r[0] for r in self.conn.execute(QUERIES["sent_works"], (started, finished))]
                works, how = _ids(found), "inferred"
            if not works:
                how = "none"
            if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
                cost = None
            data = {"run_id": rid, "started_at": started, "ended_at": finished, "outcome": status,
                    "cost_usd": cost, "work_ids": works, "attribution": how}
            if self.contract >= 2:
                data["failure"] = failure_class(status, provider_kind, failure_kind)
            return [self._env("%s:%d" % (self.employee, seq), "run.ended", finished, data, seq)]
        if action in QUESTION_OPENED:
            return self._question_opened("%s:%d" % (self.employee, seq), rid, to_id, to_alias, work_id, created, seq)
        if action in QUESTION_CLOSED:
            outcome = QUESTION_CLOSED[action]
            closed = _ts(withdrawn_at if outcome == "withdrawn" else answered_at) or at
            if not _id(rid):
                self._skip("question_row")
                return []
            return [self._env("%s:%d" % (self.employee, seq), "question.closed", closed, {
                "question_id": rid, "outcome": outcome, "closed_at": closed}, seq)]
        return []

    def _question_opened(self, eid, rid, to_id, to_alias, work_id, created, seq=None):
        target = _id(to_id) or _id(to_alias)
        if not (_id(rid) and target and _ts(created)):
            self._skip("question_row")
            return []
        hit = roster.resolve(self.company, target)
        person = self.company.get("people", {}).get(hit["id"]) if hit["id"] else None
        if person and person.get("kind") in ("human", "employee", "system"):
            target, kind = _id(hit["id"]) or target, person["kind"]
        else:
            kind = "employee" if target.startswith("employee-") else "system"
        return [self._env(eid, "question.opened", created, {
            "question_id": rid, "to": target, "to_kind": kind, "work_id": _id(work_id), "asked_at": created}, seq)]

    def open_questions(self, cursor):
        """F4: question.opened for every question open now, ids ``<emp>:snap:<cursor>:<question id>``. The caller
        holds the read transaction (the start snapshot) or passes the max audit seq read in this one (catch-up)."""
        out = []
        for rid, to_id, to_alias, work_id, created in self.conn.execute(QUERIES["open_questions"]).fetchall():
            out += self._question_opened("%s:snap:%d:%s" % (self.employee, cursor, rid), rid, to_id, to_alias,
                                         work_id, created)
        return out

    def question_snapshot(self):
        """F4 catch-up for a home that started before open questions were snapshotted: (max audit seq, envelopes),
        read in one transaction. A question opened after the home's cursor may also come again from its audit row;
        the server keeps one row per question id, so that repeat changes nothing."""
        self.conn.execute("BEGIN")
        try:
            cursor = self.conn.execute(QUERIES["max_seq"]).fetchone()[0]
            out = self.open_questions(cursor)
        finally:
            self.conn.execute("COMMIT")
        return cursor, out

    def rows(self, cursor, limit=READ_ROWS):
        """(max audit seq, exported-action rows after cursor up to it), read in one transaction."""
        self.conn.execute("BEGIN")
        try:
            high = self.conn.execute(QUERIES["max_seq"]).fetchone()[0]
            rows = self.conn.execute(QUERIES["rows"], (cursor, high, limit)).fetchall()
        finally:
            self.conn.execute("COMMIT")
        return high, rows

    def batch(self, cursor, max_lines=MAX_LINES, max_bytes=MAX_BYTES):
        """One batch after cursor: (lines, new cursor, more). A row's envelopes stay together."""
        high, rows = self.rows(cursor)
        lines, size, new_cursor = [], 0, cursor
        for row in rows:
            encoded = [encode(e) for e in self.row_events(row)]
            extra = sum(len(b) for b in encoded)
            if lines and (len(lines) + len(encoded) > max_lines or size + extra > max_bytes):
                return lines, new_cursor, True
            lines += encoded
            size += extra
            new_cursor = row[0]
        if len(rows) >= READ_ROWS:
            return lines, new_cursor, True
        return lines, max(new_cursor, high), False

    def snapshot(self, between=None):
        """F2: start "now": the cursor (max audit seq) and every open work, read in ONE read transaction, so no
        update can fall between them. Returns (cursor, envelopes)."""
        self.conn.execute("BEGIN")
        try:
            cursor = self.conn.execute(QUERIES["max_seq"]).fetchone()[0]
            if between is not None:
                between()  # tests: another connection writes here
            works = self.conn.execute(QUERIES["open_works"]).fetchall()
            questions = self.open_questions(cursor)
        finally:
            self.conn.execute("COMMIT")
        out = []
        for wid, title, status, prio, waiting_for, wake_at, wq_ids, wq_id, updated_at, routine in works:
            at = _ts(updated_at)
            if not (_id(wid) and status in STATUSES and title and at):
                self._skip("work_row")
                continue
            out.append(self._env("%s:snap:%d:%s" % (self.employee, cursor, wid), "work.upsert", at, self._work_data(
                wid, title, status, prio, waiting_for, wake_at, wq_ids, wq_id, updated_at, routine, at)))
        return cursor, out + questions


# ---------------------------------------------------------------------------------------------------------
# Sending (D6)

def post(url, token, body, opener=None, timeout=HTTP_TIMEOUT):
    """(status or None, headers or {}, response bytes). Never raises for HTTP or network errors."""
    import urllib.error  # Lazy: every command builds the parser, and these load http.client and ssl.
    import urllib.request
    opener = opener or urllib.request.urlopen
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/x-ndjson", "Authorization": "Bearer " + token,
        "Content-Length": str(len(body))})
    try:
        with opener(request, timeout=timeout) as response:
            return response.status, response.headers, response.read(1 << 20)
    except urllib.error.HTTPError as error:
        return error.code, error.headers or {}, b""
    except Exception as error:  # URLError, timeouts, TLS and connection errors
        return None, {}, type(error).__name__.encode()


def _iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(text):
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _retry_after(headers):
    try:
        value = int(str(headers.get("Retry-After", "")).strip())
    except (TypeError, ValueError, AttributeError):
        value = RETRY_AFTER_DEFAULT
    return max(1, min(value, RETRY_AFTER_MAX))


def _send(hs, url, token, lines, now, sig, opener):
    """POST one batch and record the outcome in the home state. True only on a 200 with a per-line result."""
    status, headers, data = post(url, token, b"".join(lines), opener)
    if status == 200:
        try:
            result = json.loads(data.decode("utf-8"))
            accepted, duplicate = int(result["accepted"]), int(result["duplicate"])
            rejected = result.get("rejected") or []
            if not isinstance(rejected, list):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            status = "bad_response"
        else:
            rejects = [{"id": str(r.get("id"))[:128], "error": str(r.get("error"))[:200]}
                       for r in rejected if isinstance(r, dict)]
            hs.update(last_ok_at=_iso(now), last_error_code=None, last_error_at=None, retry_at=None, backoff_s=0,
                      last_batch={"lines": len(lines), "accepted": accepted, "duplicate": duplicate,
                                  "rejected": len(rejects)})
            hs["sent_total"] += len(lines)
            hs["rejected_total"] += len(rejects)
            hs["last_rejects"] = (hs["last_rejects"] + rejects)[-REJECTS_KEPT:]
            return True
    code = str(status) if status is not None else "network:" + data.decode("ascii", "replace")[:60]
    hs.update(last_error_code=code, last_error_at=_iso(now))
    if status == 429:
        hs["retry_at"] = _iso(now + timedelta(seconds=_retry_after(headers)))
    elif isinstance(status, int) and (status in PAUSE_CODES or 400 <= status < 500):
        hs.update(paused=code, paused_sig=sig, retry_at=None)
    else:  # 5xx, network, unreadable 200: resend the same batch later (ingest is idempotent)
        hs["backoff_s"] = BACKOFF_FIRST if not hs["backoff_s"] else min(hs["backoff_s"] * 2, BACKOFF_MAX)
        hs["retry_at"] = _iso(now + timedelta(seconds=hs["backoff_s"]))
    return False


def _chunks(lines):
    batch, size = [], 0
    for line in lines:
        if batch and (len(batch) + 1 > MAX_LINES or size + len(line) > MAX_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(line)
        size += len(line)
    if batch:
        yield batch


def _health_due(hs, event, now):
    """contract 2 cadence: a new minute, and either a changed observation or HEALTH_EVERY since the last one sent."""
    last = hs.get("last_health") or {}
    minute = event["id"].rsplit(":health:", 1)[1]
    if last.get("minute") == minute:
        return False
    sig = hashlib.sha256(json.dumps(dict(event["data"], observed_at=None), sort_keys=True).encode()).hexdigest()
    sent_at = _parse(last.get("at"))
    return last.get("sig") != sig or sent_at is None or sent_at + HEALTH_EVERY <= now


def _health_sent(hs, event, now):
    sig = hashlib.sha256(json.dumps(dict(event["data"], observed_at=None), sort_keys=True).encode()).hexdigest()
    hs["last_health"] = {"minute": event["id"].rsplit(":health:", 1)[1], "sig": sig, "at": _iso(now)}


def export_home(root, cfg, emp, hs, now, opener=None, between=None, live=None):
    """One pass for one home. Updates hs in place; returns a short report."""
    home_cfg = cfg["homes"][emp]
    sig = _pause_sig(cfg, home_cfg)
    if hs["paused"]:
        if hs["paused_sig"] == sig:
            return {"paused": hs["paused"]}
        hs.update(paused=None, paused_sig=None, last_error_code=None)
    retry = _parse(hs["retry_at"])
    if retry is not None and now < retry:
        return {"waiting_until": hs["retry_at"]}
    token = read_token(home_cfg["token_file"])  # before any home is opened
    db = Path(home_cfg["home"]) / "state.sqlite3"
    if not db.is_file():
        raise LanternError("home_missing", "no state.sqlite3 in %s" % home_cfg["home"])
    conn = sqlro.connect_ro(db)
    conn.isolation_level = None
    sent = 0
    try:
        exporter = Exporter(conn, emp, root, company_people(root), cfg.get("contract", 1))
        exporter.identity()
        seen_due = hs["last_seen_at"] is None or (_parse(hs["last_seen_at"]) or now) + SEEN_EVERY <= now
        head = [encode(exporter.seen(now))] if seen_due else []
        health = exporter.health(home_cfg["home"], now, live) if exporter.contract >= 2 else None
        if health is not None and _health_due(hs, health, now):
            head.append(encode(health))
        else:
            health = None

        def head_sent():
            if seen_due:
                hs["last_seen_at"] = _iso(now)
            if health is not None:
                _health_sent(hs, health, now)
        if hs["cursor"] is None:
            if home_cfg["start"] == "all":
                cursor = 0  # every question comes from its own audit rows
            else:
                cursor, snap = exporter.snapshot(between)
                head += [encode(e) for e in snap]
                for chunk in _chunks(head):
                    if not _send(hs, cfg["url"], token, chunk, now, sig, opener):
                        return {"sent": sent, "error": hs["last_error_code"]}
                    sent += len(chunk)
                if head:
                    head_sent()
                head = []
            hs.update(cursor=cursor, started_seq=cursor, started_at=_iso(now), questions_snapshot_seq=cursor)
        elif hs["questions_snapshot_seq"] is None:
            # F4: this home started before the start snapshot carried open questions; send them once.
            qseq, qsnap = exporter.question_snapshot()
            head += [encode(e) for e in qsnap]
            for chunk in _chunks(head):
                if not _send(hs, cfg["url"], token, chunk, now, sig, opener):
                    return {"sent": sent, "error": hs["last_error_code"]}
                sent += len(chunk)
            if head:
                head_sent()
            head = []
            hs["questions_snapshot_seq"] = qseq
        while True:
            lines, new_cursor, more = exporter.batch(
                hs["cursor"], MAX_LINES - len(head), MAX_BYTES - sum(len(b) for b in head))
            lines = head + lines
            if lines:
                if not _send(hs, cfg["url"], token, lines, now, sig, opener):
                    return {"sent": sent, "error": hs["last_error_code"]}
                sent += len(lines)
                if head:
                    head_sent()
                head = []
            hs["cursor"] = new_cursor
            if not more:
                break
        for key, value in exporter.text.counts.items():
            hs["clipped"][key] = hs["clipped"].get(key, 0) + value
        hs["masked"] += exporter.text.masked
        return {"sent": sent, "cursor": hs["cursor"], "skipped": exporter.skipped}
    finally:
        conn.close()


def once(root, insecure_dev=False, now=None, opener=None, between=None):
    """One pass over every configured home. Lantern is off (nothing opened, nothing sent) without a config."""
    cfg = load_config(root, insecure_dev)
    if cfg is None:
        return {"enabled": False, "homes": {}}
    guard_session(root, cfg, "once")
    state = load_state(root)
    now = now or datetime.now(timezone.utc)
    report = {}
    for emp in sorted(cfg["homes"]):
        hs = state["homes"].setdefault(emp, _new_home_state())
        try:
            report[emp] = export_home(root, cfg, emp, hs, now, opener, between)
        except LanternError as error:
            hs.update(last_error_code=error.code, last_error_at=_iso(now))
            report[emp] = {"error": error.code, "detail": str(error)}
        except Exception as error:  # a broken home never stops the others
            hs.update(last_error_code="internal:" + type(error).__name__, last_error_at=_iso(now))
            report[emp] = {"error": hs["last_error_code"]}
        save_state(root, state)
    return {"enabled": True, "homes": report}


def run(root, insecure_dev=False, opener=None, sleep=time.sleep, passes=None):
    """Loop ``once`` every interval until stopped. The config is re-read each pass, so edits apply."""
    cfg = load_config(root, insecure_dev)
    guard_session(root, cfg, "run")
    done = 0
    while passes is None or done < passes:
        cfg = load_config(root, insecure_dev)
        if cfg is not None:
            guard_session(root, cfg, "run")
            result = once(root, insecure_dev, opener=opener)
            print(json.dumps({"at": _iso(datetime.now(timezone.utc)), "homes": result["homes"]}, sort_keys=True),
                  flush=True)
        done += 1
        if passes is not None and done >= passes:
            break
        sleep(cfg["interval_s"] if cfg else DEFAULT_INTERVAL)
    return 0


# ---------------------------------------------------------------------------------------------------------
# status / check (allowed in a session) and the owner's LaunchAgent

def check(root, insecure_dev=False):
    """Config and token files only; no home database is opened (F3)."""
    try:
        cfg = load_config(root, insecure_dev)
    except LanternError as error:
        return {"ok": False, "enabled": None, "error": error.code, "detail": str(error)}
    if cfg is None:
        return {"ok": True, "enabled": False, "detail": "no %s: Lantern is off" % (lantern_dir(root) / CONFIG)}
    homes, ok = {}, True
    for emp, item in sorted(cfg["homes"].items()):
        entry = {"home_db": (Path(item["home"]) / "state.sqlite3").is_file(), "start": item["start"]}
        try:
            read_token(item["token_file"])
            entry["token"] = "ok"
        except LanternError as error:
            entry["token"], entry["detail"] = error.code, str(error)
            ok = False
        ok = ok and entry["home_db"]
        homes[emp] = entry
    return {"ok": ok, "enabled": True, "url": cfg["url"], "interval_s": cfg["interval_s"], "homes": homes}


def status(root, insecure_dev=True, now=None):
    """Per home: cursor, lag, last ok, last error, pause. Lag needs the home's max audit seq, which a session reads
    only for temp homes (F3)."""
    now = now or datetime.now(timezone.utc)
    try:
        cfg = load_config(root, insecure_dev)
    except LanternError as error:
        return {"enabled": None, "error": error.code, "detail": str(error)}
    state = load_state(root)
    out = {"enabled": cfg is not None, "homes": {}}
    names = sorted(set(state["homes"]) | set((cfg or {}).get("homes", {})))
    for emp in names:
        hs = dict(_new_home_state(), **state["homes"].get(emp, {}))
        entry = {k: hs[k] for k in ("cursor", "started_seq", "last_ok_at", "last_error_code", "last_error_at",
                                    "paused", "retry_at", "sent_total", "rejected_total", "last_batch", "clipped",
                                    "masked")}
        entry["configured"] = bool(cfg and emp in cfg["homes"])
        home = cfg["homes"][emp]["home"] if entry["configured"] else None
        entry["lag"] = None
        restricted = home and os.environ.get(SESSION_ENV) and not is_temp_path(home)
        if restricted:
            entry["lag"] = "n/a in a session"
        elif home and hs["cursor"] is not None and (Path(home) / "state.sqlite3").is_file():
            conn = sqlro.connect_ro(Path(home) / "state.sqlite3")
            try:
                entry["lag"] = conn.execute(QUERIES["max_seq"]).fetchone()[0] - hs["cursor"]
            finally:
                conn.close()
        entry["cut_while_working"] = None
        if home and not restricted:
            cuts = (_session_status(home) or {}).get("cut_while_working")
            if type(cuts) is int and 0 <= cuts <= 20:
                entry["cut_while_working"] = cuts
        entry["problem"] = problem(hs, now)
        out["homes"][emp] = entry
    return out


def problem(hs, now):
    """One line for Doctor: a paused home, or one failing for over 10 min."""
    if hs.get("paused"):
        return "paused after HTTP %s; fix the config or token file to resume" % hs["paused"]
    if hs.get("last_error_code"):
        last_ok = _parse(hs.get("last_ok_at"))
        if last_ok is None or now - last_ok > LAG_PROBLEM:
            return "failing (%s) since %s; last ok %s" % (hs["last_error_code"], hs.get("last_error_at"),
                                                         hs.get("last_ok_at") or "never")
    return None


def home_problem(home, employee, now=None):
    """Doctor: this home's Lantern problem line, from the state file only (never opens a database)."""
    root = default_root(home)
    if not (lantern_dir(root) / CONFIG).is_file() or not (lantern_dir(root) / STATE).is_file():
        return None
    try:
        hs = load_state(root)["homes"].get(employee)
    except (LanternError, OSError):
        return "state file unreadable"
    return problem(hs, now or datetime.now(timezone.utc)) if hs else None


def launchd_label(root):
    return "com.synthetics.lantern.%s" % hashlib.sha256(str(Path(root).resolve()).encode()).hexdigest()[:16]


def plist(root):
    """The owner's LaunchAgent (Q6: owner-only install). Printed, never installed by Lantern itself."""
    from xml.sax.saxutils import escape
    root = Path(root).resolve()
    log = lantern_dir(root) / "lantern.log"
    args = [sys.executable, "-m", "synthetics", "lantern", "run", "--root", str(root)]
    items = "".join("\n    <string>%s</string>" % escape(a) for a in args)
    source = Path(__file__).resolve().parent.parent
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n<dict>\n  <key>Label</key><string>%s</string>\n'
            '  <key>ProgramArguments</key>\n  <array>%s\n  </array>\n'
            '  <key>WorkingDirectory</key><string>%s</string>\n'
            '  <key>EnvironmentVariables</key>\n  <dict><key>PYTHONPATH</key><string>%s</string></dict>\n'
            '  <key>RunAtLoad</key><true/>\n  <key>KeepAlive</key><true/>\n'
            '  <key>StandardOutPath</key><string>%s</string>\n  <key>StandardErrorPath</key><string>%s</string>\n'
            '</dict>\n</plist>\n' % (escape(launchd_label(root)), items, escape(str(source)), escape(str(source)),
                                    escape(str(log)), escape(str(log))))


def add_parser(sub):
    lan = sub.add_parser("lantern", help="#177 (2) Lantern: optional telemetry exporter, off unless "
                                         "<company root>/lantern/config.json exists (docs/lantern.md)")
    lan_sub = lan.add_subparsers(dest="lantern_command", required=True)
    for name, text in (("once", "one export pass over every configured home (not in a session, except temp homes)"),
                       ("run", "export every interval_s until stopped (the owner's LaunchAgent)"),
                       ("status", "cursor, lag, last result and pause per home"),
                       ("check", "validate the config and token files; opens no home"),
                       ("plist", "print the owner's LaunchAgent plist (install it yourself; Lantern never does)")):
        cmd = lan_sub.add_parser(name, help=text)
        cmd.add_argument("--root", help="company root (default: the parent of --home)")
        if name in ("once", "run", "check"):
            cmd.add_argument("--insecure-dev", action="store_true", help="allow an http:// URL (local test server)")


def cli(args, home):
    root = Path(args.root).expanduser().resolve() if args.root else default_root(home)
    command = args.lantern_command
    insecure = getattr(args, "insecure_dev", False)
    try:
        if command == "plist":
            sys.stdout.write(plist(root))
            return 0
        if command == "check":
            result = check(root, insecure)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0 if result["ok"] else 1
        if command == "status":
            print(json.dumps(status(root), indent=2, sort_keys=True))
            return 0
        if command == "once":
            print(json.dumps(once(root, insecure), indent=2, sort_keys=True))
            return 0
        return run(root, insecure)
    except LanternError as error:
        print("lantern: %s: %s" % (error.code, error), file=sys.stderr)
        return 2
