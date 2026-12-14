"""Installed decisions, not a CLI. Only the installed service may consume START."""
from contextlib import contextmanager
from dataclasses import dataclass
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
import sys
from typing import Callable

from . import authority, remoteproject, steward_review as review
from .steward_review import Refusal, _check, _identity, _json

_SCHEMA = review._SCHEMA + (
    "CREATE TABLE control (generation TEXT PRIMARY KEY, state TEXT NOT NULL)",
    "CREATE TABLE queue (id TEXT PRIMARY KEY)",
    "CREATE TABLE spends (id TEXT PRIMARY KEY, status TEXT NOT NULL)",
    "CREATE TABLE reconciled (id TEXT PRIMARY KEY)",
    "CREATE TABLE handoffs (id TEXT PRIMARY KEY)",
    "CREATE TABLE receipts (id TEXT, recipient TEXT, sent INTEGER NOT NULL, PRIMARY KEY(id, recipient))",
)
_OUTCOMES = {"created", "unchanged", "failed", "uncertain"}
_OWNER = {"pick", "retry", "status", "notify", "rotate", "preflight", "install", "enable", "stop", "start", "handoff", "finish", "recover", "reconcile"}
_SESSION = {"submit", "approve", "queue", "revoke"}


@dataclass(frozen=True)
class Install:
    """Trusted installer inputs, never selected by a request.

    verify_release revalidates the complete installed distribution and returns
    its SHA256. The manager and employee homes come from local owner policy.
    """
    manager: Path
    homes: dict
    scope: list
    generation: str
    verify_release: Callable[[], str]
    config_digest: str = ""


def _digest(pins):
    return hashlib.sha256(b"steward-live-v1\0" + _json(pins).encode("ascii")).hexdigest()


def _root():
    uid = os.geteuid()
    root = Path(pwd.getpwuid(uid).pw_dir)
    s = root.lstat()
    _check(uid and root.is_absolute() and s.st_uid == uid and stat.S_ISDIR(s.st_mode),
           "unsafe_account")
    return root


def _target(root):
    try:
        s = (root / "Synthetics-meetings").lstat()
    except FileNotFoundError:
        return None
    return _target_info(s)


def _target_info(s):
    _check(stat.S_ISDIR(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o700
           and s.st_uid == os.geteuid(), "unsafe_target")
    return [s.st_dev, s.st_ino, s.st_ctime_ns]


@contextmanager
def _reading(code):
    """Keep existing refusals; never put external exception text in audit."""
    try:
        yield
    except Refusal:
        raise
    except Exception:
        raise Refusal(code) from None


def _policy(layout, root):
    with _reading("company_unavailable"):
        manager = layout.manager.resolve(strict=True)
        _check(not remoteproject.is_company(manager), "remote_company")
    scope = sorted(layout.scope)
    _check(2 <= len(scope) <= 16 and len(set(scope)) == len(scope), "invalid_scope")
    _check(re.fullmatch("[a-f0-9]{32}", layout.generation), "invalid_generation")
    with _reading("home_unavailable"):
        manager_id = authority.home_identity(manager)
        _check(manager_id in layout.homes and layout.homes[manager_id] == manager, "invalid_manager")
    with _reading("roster_unavailable"):
        review._active(manager, list(layout.homes))
    with _reading("home_unavailable"):
        homes = {}
        for person, home in layout.homes.items():
            _check(home == home.resolve(strict=True) and authority.member_home(home, manager)
                   and authority.home_identity(home) == person, "home_changed")
            homes[person] = _identity(home)
    _check(set(scope) <= homes.keys(), "invalid_scope")
    with _reading("release_unavailable"):
        release = layout.verify_release()
        _check(re.fullmatch("[a-f0-9]{64}", release), "invalid_release")
    with _reading("runtime_unavailable"):
        runtime = hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
    return dict(generation=layout.generation, scope=scope, company=_identity(manager.parent),
                homes=homes, manager=manager_id, release=release, uid=os.geteuid(),
                account=_identity(root), operation="meetings.mkdir",
                python=runtime, config=layout.config_digest)


def _current(layout, root, policy):
    current = _policy(layout, root)
    _check(current["release"] == policy["release"], "release_changed")
    _check(current["python"] == policy["python"], "runtime_changed")
    _check(current["homes"] == policy["homes"], "home_changed")
    _check(current == policy, "policy_changed")


def _pins(root, policy, who, run, key, report):
    people = report["claimed_contributors"]
    _check(who in people, "submitter_missing")
    return dict(v=1, policy=policy, id=key, manager=policy["manager"], consent=True,
                submitter=who, run=run, contributors=people, report=report,
                target=_target(root), timeout_seconds=30)


def _history(db):
    """Cross-check even unrelated spends: losing an orphan must not clear a hold."""
    states = {}
    cleared = set()
    handed = set()
    owed = set()
    notified = set()
    requests = {key: json.loads(raw) for key, raw in db.execute("SELECT id, pins FROM requests")}
    events = db.execute("SELECT request, action, actor, run, digest FROM audit "
                        "WHERE request IS NOT NULL AND action IN ('start','handoff','finish','recover','reconcile','notify') AND reason='ok' ORDER BY rowid")
    spends = dict(db.execute("SELECT id, status FROM spends"))
    for key, action, actor, run, digest in events:
        _check(key in requests and actor == "owner" and run is None, "invalid_history")
        pins = requests[key]
        expected = _digest(pins)
        if action == "notify":
            _check(states.get(key) in _OUTCOMES, "invalid_history")
            notified.add(key)
        elif action == "reconcile":
            _check(states.get(key) == "uncertain" and key not in cleared, "invalid_history")
            cleared.add(key)
        elif action == "start":
            _check(key not in states, "invalid_history")
            states[key] = "started"
        else:
            _check(states.get(key) == "started", "invalid_history")
            if action == "handoff":
                _check(key not in handed, "invalid_history")
                handed.add(key)
            else:
                outcome = spends.get(key)
                _check(action != "recover" or outcome == "uncertain", "invalid_history")
                _check(outcome in _OUTCOMES, "invalid_history")
                _check(key in handed or outcome in {"failed", "uncertain"}, "invalid_history")
                expected = _digest([expected, outcome])
                states[key] = outcome
                owed.update((key, who) for who in (pins["submitter"], pins["manager"]))
        _check(digest == expected, "invalid_history")
    _check(cleared == {r[0] for r in db.execute("SELECT id FROM reconciled")}, "invalid_history")
    _check(states == spends and handed == {r[0] for r in db.execute("SELECT id FROM handoffs")}
           and {(key, who, int(key in notified)) for key, who in owed}
           == set(db.execute("SELECT id, recipient, sent FROM receipts")), "invalid_history")


def _execution(db, key, pins, spend, action, args, audit):
    _check(spend, "not_started")
    _check(spend == ("started",), "spent")
    handed = db.execute("SELECT 1 FROM handoffs WHERE id=?", (key,)).fetchone()
    if action == "handoff":
        _check(not handed, "already_handed_off")
        db.execute("INSERT INTO handoffs VALUES (?)", (key,))
        return dict(status="handed_off", pins=pins)
    outcome = args["outcome"]
    _check(outcome in _OUTCOMES, "invalid_outcome")
    _check(handed or outcome in {"failed", "uncertain"}, "handoff_required")
    db.execute("UPDATE spends SET status=? WHERE id=?", (outcome, key))
    for recipient in sorted({pins["manager"], pins["submitter"]}):
        db.execute("INSERT INTO receipts VALUES (?,?,0)", (key, recipient))
    audit["digest"] = _digest([audit["digest"], outcome])
    return dict(status=outcome)


def _notify(db, layout, root, policy, pins, spend):
    """Transfer obligations to the durable outbox; this is not proof of delivery.

    The two databases cannot commit together. A lost outbox ack or a rolled
    back ledger transaction reuses exactly the same message key and payload.
    """
    from .store import Store

    _check(spend and spend[0] in _OUTCOMES, "outcome_required")
    _check(pins["consent"] is True, "notice_consent_required")
    key, sender = pins["id"], pins["submitter"]
    _current(layout, root, policy)
    _check(policy["manager"] == pins["manager"], "manager_changed")
    recipients = {sender, pins["manager"]}
    for who in recipients:
        _check(who in policy["homes"] and
               policy["homes"][who] == pins["policy"]["homes"][who], "home_changed")
    pending = list(db.execute("SELECT recipient FROM receipts WHERE id=? AND sent=0 "
                              "ORDER BY recipient", (key,)))
    body = ("Steward automated notice — not a session reply/approval. "
            f"meetings.mkdir {key}: {spend[0]}. Check local Steward status.")
    for (who,) in pending:
        _check(who in recipients, "invalid_history")
        try:
            with Store(layout.homes[sender]) as store:
                _check(store.identity()["id"] == sender, "home_changed")
                store.message_send(who, body, key=f"steward-live-v1:{key}:{who}", project="")
        except Refusal:
            raise
        except Exception:
            raise Refusal("outbox_unavailable") from None
        db.execute("UPDATE receipts SET sent=1 WHERE id=? AND recipient=?", (key, who))
    return dict(status="enqueued", enqueued=len(pending))


def _pending(db):
    return [r[0] for r in db.execute("SELECT id FROM spends WHERE status IN ('started','uncertain') AND id NOT IN (SELECT id FROM reconciled)")]


def _record(db, key, audit):
    _check(re.fullmatch("[0-9a-f]{32}", key), "invalid_id")
    audit["request"] = key
    row = db.execute("SELECT pins, revoked FROM requests WHERE id=?", (key,)).fetchone()
    _check(row, "unknown_id")
    pins, revoked = json.loads(row[0]), row[1]
    _check(pins["id"] == key, "invalid_record")
    digest = audit["digest"] = _digest(pins)
    votes = list(db.execute("SELECT reviewer, home, run FROM votes WHERE id=? ORDER BY reviewer", (key,)))
    queued = bool(db.execute("SELECT 1 FROM queue WHERE id=?", (key,)).fetchone())
    spend = db.execute("SELECT status FROM spends WHERE id=?", (key,)).fetchone()

    def events(action):
        return list(db.execute("SELECT actor, run, digest FROM audit WHERE request=? AND action=? "
                               "AND reason='ok' ORDER BY actor", (key, action)))

    _check(events("submit") == [(pins["submitter"], pins["run"], digest)], "invalid_record")
    _check(events("approve") == [(who, run, digest) for who, _, run in votes], "invalid_record")
    _check(bool(events("revoke")) == bool(revoked), "invalid_record")
    queue = events("queue")
    _check(len(queue) == int(queued) and all(a == pins["submitter"] and d == digest
                                            for a, _, d in queue), "invalid_record")
    _check(events("start") == ([("owner", None, digest)] if spend else []), "invalid_record")
    return pins, revoked, {who: home for who, home, _ in votes}, queued, spend


def _select(db, action, state, policy, audit):
    """Rotate after each selection, not just successes. Never authorize here."""
    idle = dict(status="idle")
    if action == "pick" and (state != "enabled" or _pending(db)):
        return idle
    last = db.execute("SELECT q.rowid FROM audit a JOIN queue q ON a.request=q.id "
                      "WHERE a.action=? AND a.reason='ok' ORDER BY a.rowid DESC LIMIT 1",
                      (action,)).fetchone()
    where = ("r.revoked=0 AND q.id NOT IN (SELECT id FROM spends)" if action == "pick"
             else "q.id IN (SELECT id FROM receipts WHERE sent=0)")
    rows = db.execute("SELECT q.id, r.pins FROM queue q JOIN requests r USING(id) "
                      "WHERE " + where + " ORDER BY q.rowid <= ?, q.rowid",
                      (last[0] if last else 0,))
    now = review._now()
    for key, raw in rows:
        if action == "pick":
            pins = json.loads(raw)
            if (pins["policy"] != policy or
                    now >= dt.datetime.fromisoformat(pins["report"]["expires"][:-1] + "+00:00")):
                continue
        _record(db, key, audit)
        return dict(status="selected", request=dict(id=key, review_digest=audit["digest"]))
    return idle


def _canary(db, policy):
    # The installer generates a fresh 128-bit nonce for every generation.
    # Bind the service receipt to the entire verified policy, not just a path.
    digest = _digest(["disabled-canary", policy])
    seen = db.execute("SELECT 1 FROM audit WHERE action='recover' AND actor='owner' "
                      "AND request IS NULL AND run IS NULL AND reason='ok' AND digest=?",
                      (digest,)).fetchone()
    return digest, policy["generation"] if seen else None


def _decide(db, layout, root, fresh, actor, action, args, audit):
    who = actor["id"]
    owner = actor["owner"]
    _check(action in _OWNER | _SESSION | {"show"}, "unknown_action")
    if action != "show":
        _check(owner == (action in _OWNER), "owner_required" if action in _OWNER else "session_required")
    if action == "install":
        _check(fresh, "already_installed")
        policy = _policy(layout, root)
        db.execute("INSERT INTO policy VALUES (?,?)", (layout.generation, _json(policy)))
        db.execute("INSERT INTO control VALUES (?, 'disabled')", (layout.generation,))
        audit["digest"] = _digest(policy)
        return dict(status="disabled")

    controls = list(db.execute("SELECT generation, state FROM control"))
    _check(len(controls) == 1, "invalid_policy")
    generation, state = controls[0]
    policies = list(db.execute("SELECT generation, body FROM policy ORDER BY rowid"))
    _check(policies and generation == policies[-1][0], "invalid_policy")
    expected = []
    for index, (gen, body) in enumerate(policies):
        policy = json.loads(body)
        _check(gen == policy["generation"], "invalid_policy")
        expected.append(("rotate" if index else "install", "owner", _digest(policy)))
    _check(list(db.execute("SELECT action, actor, digest FROM audit WHERE action IN "
                           "('install','rotate') AND reason='ok' ORDER BY rowid"))
           == expected, "invalid_policy")
    _check(generation == (args.get("previous") if action == "rotate" else layout.generation),
           "generation_changed")
    if action in {"pick", "retry", "status", "notify", "rotate", "stop", "start", "handoff", "finish", "show", "recover", "reconcile"}:
        _history(db)
    if action == "stop":
        db.execute("UPDATE control SET state='stopped'")
        return dict(status="stopped", in_flight=_pending(db))
    last = db.execute("SELECT action FROM audit WHERE action IN ('install','rotate','enable','stop') "
                      "AND reason='ok' ORDER BY rowid DESC LIMIT 1").fetchone()
    _check(state == {"install": "disabled", "rotate": "disabled", "enable": "enabled", "stop": "stopped"}[last[0]],
           "invalid_control")
    if action in {"pick", "retry"}:
        return _select(db, action, state, policy, audit)
    if action == "status":
        notices = []
        for key, who, sent, raw in db.execute(
                "SELECT r.id, recipient, sent, pins FROM receipts r JOIN requests USING(id) ORDER BY r.rowid"):
            pins = json.loads(raw)
            sender = pins["submitter"]
            notices.append(dict(id=key, recipient=who, sender=sender,
                                home_pin=pins["policy"]["homes"][sender],
                                delivery="unknown" if sent else "not_enqueued"))
        return dict(status=state, in_flight=_pending(db), notices=notices,
                    canary=_canary(db, policy)[1])
    if action == "rotate":
        _check(state == "stopped", "stop_required")
        _check(not _pending(db), "reconciliation_required")
        _check(layout.generation not in {gen for gen, _ in policies}, "generation_reused")
        updated = _policy(layout, root)
        _check(all(updated[k] == policy[k] for k in ("account", "uid", "company")),
               "installation_changed")
        db.execute("INSERT INTO policy VALUES (?,?)", (layout.generation, _json(updated)))
        db.execute("UPDATE control SET generation=?, state='disabled'", (layout.generation,))
        audit["digest"] = _digest(updated)
        return dict(status="disabled")
    if action == "enable":
        _check(state == "disabled", "stopped" if state == "stopped" else "already_enabled")
        _current(layout, root, policy)
        if policy["config"]:
            _check(_canary(db, policy)[1] == generation, "canary_required")
        db.execute("UPDATE control SET state='enabled'")
        return dict(status="enabled")

    if not owner:
        _check(policy["homes"].get(who) == _identity(Path(actor["home"])), "home_changed")
    if action == "recover":
        starts = list(db.execute("SELECT id FROM spends WHERE status='started'"))
        if state == "disabled" and policy["config"]:
            _check(not _pending(db), "reconciliation_required")
            _current(layout, root, policy)
            digest, seen = _canary(db, policy)
            if not seen:
                audit["digest"] = digest
            return dict(status="canary")
        if not starts:
            return dict(status="idle")
        _check(len(starts) == 1, "invalid_history")
        key = starts[0][0]
        pins, _, _, _, spend = _record(db, key, audit)
        return _execution(db, key, pins, spend, action, dict(outcome="uncertain"), audit)
    if action not in {"notify", "show", "revoke", "finish", "handoff", "reconcile"}:
        _check(state == "enabled", "disabled")
    if action == "submit":
        _check(args.get("listed") is True, "contributors_not_attested")
        _check(args.get("consent") is True, "notice_consent_required")
        _current(layout, root, policy)
        report = review._inspect(args["artifact"])
        _check(report["digest"] == args["digest"], "bundle_digest_mismatch")
        review._active(layout.manager, report["claimed_contributors"])
        key = review._new_id()
        _check(not db.execute("SELECT 1 FROM requests WHERE id=?", (key,)).fetchone(), "id_collision")
        pins = _pins(root, policy, who, actor["run"], key, report)
        db.execute("INSERT INTO requests VALUES (?,?,0)", (key, _json(pins)))
        audit.update(request=key, digest=_digest(pins))
        return dict(status="awaiting_reviews", pins=pins, review_digest=audit["digest"])

    key = args["id"]
    pins, revoked, votes, queued, spend = _record(db, key, audit)
    if action == "preflight":
        # This audit-only action cannot advance a request or store free text.
        reason = args.get("reason")
        allowed = ("service_busy", "unsafe_bundle", "directory_changed",
                   "review_digest_mismatch", "spent", "not_queued", "invalid_id")
        raise Refusal(reason if reason in allowed else "unsafe_stage")
    if action == "show":
        status = (spend[0] if spend else "revoked" if revoked
                  else "superseded" if pins["policy"] != policy else "disabled" if state != "enabled"
                  else "queued" if queued else "quorum" if len(votes) == 2 else "awaiting_reviews")
        return dict(status=status, pins=pins, review_digest=audit["digest"], reviewers=sorted(votes))
    _check(args["review_digest"] == audit["digest"], "review_digest_mismatch")
    if action == "notify":
        return _notify(db, layout, root, policy, pins, spend)
    if action == "reconcile":
        _check(args.get("checked") is True, "inspection_required")
        _check(spend == ("uncertain",), "not_uncertain")
        _check(key in _pending(db), "already_reconciled")
        db.execute("INSERT INTO reconciled VALUES (?)", (key,))
        return dict(status="reconciled")
    if action in {"handoff", "finish"}:
        if action == "handoff" and spend == ("started",):
            _current(layout, root, policy)
            with _reading("target_unavailable"):
                _check(_target(root) == pins["target"], "target_changed")
        return _execution(db, key, pins, spend, action, args, audit)
    _check(not spend, "in_flight" if action == "revoke" and spend and spend[0] == "started" else "spent")
    _check(not revoked, "revoked")
    if action == "revoke":
        _check(who in votes and votes[who] == policy["homes"][who], "original_reviewer_required")
        db.execute("UPDATE requests SET revoked=1 WHERE id=?", (key,))
        return dict(status="revoked")

    _current(layout, root, policy)
    _check(policy == pins["policy"], "policy_changed")
    with _reading("target_unavailable"):
        _check(_target(root) == pins["target"], "target_changed")
    with _reading("bundle_unavailable"):
        report = review._inspect(pins["report"]["artifact"])
    _check(report == pins["report"], "bundle_changed")
    with _reading("roster_unavailable"):
        review._active(layout.manager, report["claimed_contributors"])
    with _reading("target_unavailable"):
        _check(_pins(root, policy, pins["submitter"], pins["run"], key, report) == pins, "pins_changed")
    for person, home in votes.items():
        review._eligible(pins, person)
        _check(policy["homes"].get(person) == home, "reviewer_changed")
    if action == "approve":
        _check(args.get("reviewed") is True, "review_not_attested")
        review._eligible(pins, who)
        _check(who not in votes, "already_reviewed")
        _check(len(votes) < 2, "quorum_already_met")
        db.execute("INSERT INTO votes VALUES (?,?,?,?)", (key, who, policy["homes"][who], actor["run"]))
        return dict(status="quorum" if votes else "awaiting_reviews", pins=pins)
    _check(len(votes) == 2, "two_reviews_required")
    if action == "queue":
        _check(who == pins["submitter"], "submitter_required")
        _check(not queued, "already_queued")
        db.execute("INSERT INTO queue VALUES (?)", (key,))
        return dict(status="queued", pins=pins)
    _check(action == "start" and queued, "queue_required")
    _check(not _pending(db), "reconciliation_required")
    db.execute("INSERT INTO spends VALUES (?, 'started')", (key,))
    return dict(status="started", pins=pins)


def _transaction(db, layout, root, fresh, stable, action, args):
    last = db.execute("SELECT utc FROM audit ORDER BY rowid DESC LIMIT 1").fetchone()
    start = review._now()
    _check(fresh or (last and start.isoformat() >= last[0]), "clock_rollback")
    audit = dict(actor=None, run=None, request=None, digest=None)
    db.execute("SAVEPOINT decision")
    try:
        actor = review._actor()
        audit.update(actor=actor["id"], run=actor.get("run"))
        result = _decide(db, layout, root, fresh, actor, action, args, audit)
        _check(review._actor() == actor, "session_changed")
        end = review._now()
        if "pins" in result and action != "show":
            expiry = result["pins"]["report"]["expires"]
            _check(end < dt.datetime.fromisoformat(expiry[:-1] + "+00:00"), "expired")
    except Refusal as exc:
        if fresh:
            raise
        db.execute("ROLLBACK TO decision")
        result = {"error": str(exc)}
        end = review._now()
    _check(end >= start, "clock_rollback")
    # No decision or mutation on an empty timer poll. Closing rolls back
    # the read transaction; don't grow the ledger three rows every 30s.
    if action == "recover" and result == {"status": "canary"} and not audit["digest"]:
        return dict(result, audited=False)
    if action in {"recover", "pick", "retry"} and result == {"status": "idle"}:
        return dict(result, audited=False)
    db.execute("INSERT INTO audit VALUES (?,?,?,?,?,?,?)",
               (end.isoformat(), action, audit["actor"], audit["run"], audit["request"],
                audit["digest"], result.get("error", "ok")))
    stable()
    review._commit(db)
    return dict(result, audited=True)


def decide(layout, action, **args):
    try:
        _check(action in _OWNER | _SESSION | {"show"}, "unknown_action")
        root = _root()
        create = action == "install"
        if create:
            _check(review._actor()["owner"], "owner_required")
        with review._ledger(root, create, name="live.sqlite3", schema=_SCHEMA) as (db, fresh, stable):
            result = _transaction(db, layout, root, fresh, stable, action, args)
        return result
    except Refusal as exc:
        return dict(error=str(exc), audited=False)
    except Exception:
        return dict(error="ledger_or_input_unavailable", audited=False)


def status(layout):
    """Snapshot obligations under the ledger lock, then observe adapter receipts.

    Never resend or create a missing store. An unavailable sender cannot
    obscure an unresolved effect or turn a warning into a drain blocker.
    """
    from contextlib import closing
    from .sqlro import connect_ro
    from .store import Store

    result = decide(layout, "status")
    groups = {}
    for notice in result.get("notices", []):
        pin = notice.pop("home_pin")
        if notice["delivery"] == "unknown":
            groups.setdefault((notice["sender"], pin), []).append(notice)
    for (sender, pin), notices in groups.items():
        try:
            home = layout.homes[sender]
            if home != home.resolve(strict=True) or _identity(home) != pin:
                continue
            path = home / "state.sqlite3"
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            with closing(connect_ro(path, timeout=0.2)) as db:
                if json.loads(db.execute("SELECT data FROM identity LIMIT 1").fetchone()[0])["id"] != sender:
                    continue
                for item in notices:
                    key = "steward-live-v1:{id}:{recipient}".format(**item)
                    row = db.execute("SELECT m.data FROM idempotency i JOIN messages m ON i.record_id=m.id "
                                     "WHERE i.namespace='message' AND i.key=?", (key,)).fetchone()
                    if row:
                        msg = json.loads(row[0])
                        if msg["to"] == item["recipient"] and item["id"] in msg["body"]:
                            item["delivery"] = Store.delivery_summary(msg)
        except Exception:
            continue  # Missing, locked or malformed: leave unverified rows unknown.
    return result
