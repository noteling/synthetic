"""Countersign (#181 s1): one guarded action waits for its human's approval, decided once, and every outcome wakes
the work. See docs/countersign.md.

A guarded kind (v1: ``click`` only) asks through ``ask``. Countersign writes one ``approvals`` record and the
engine-made question (mark ``approval_id``; never from question_ask). The decision is written once, when it can
first be made:

- a correlated answer is recorded (``on_answer``, called from Store._answer): ``verdict`` applies the approval
  rules (C1 correlated reply, C2 authenticated default human with role human) and the kind's approval text;
- the question leaves ``open`` some other way (withdrawn, or a record that says answered without a correlated
  answer): ``decide`` applies the same rules from records only, so it never approves;
- nobody answers by ``answer_by``, or an approval is not used by ``use_by``: ``settle`` (from Store.due_events)
  records ``expired`` (withdrawing the question, which with #182 cancels its undelivered outbox message) or
  ``lapsed``.

Each decision writes one private ``countersign`` event (sender ``runtime``, fixed-template body, no human text) that
wakes the linked work like ``job_exit``, even while it waits on other questions; the prior wait is kept in
``woken_by_countersign``. The act (``use``) needs state ``approved``, ``now <= use_by`` and the same args digest,
and moves the record to ``used`` inside the caller's transaction.

No model tool writes ``approvals``. Authority is unchanged from click (docs/click.md): only the home's
default_human, through a correlated, authenticated reply.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

from . import capture

TABLE = "approvals"
CLICK_ANSWER_WINDOW = timedelta(hours=4)     # #181 ruling b: an afk human can answer on return
CLICK_USE_WINDOW = timedelta(minutes=10)     # unchanged: approve -> fire (the fire re-checks page + front app)
DEFAULT_ANSWER_WINDOW = timedelta(hours=24)  # future kinds (#181 ruling b)
DEFAULT_USE_WINDOW = timedelta(minutes=30)
WINDOWS = {"click": (CLICK_ANSWER_WINDOW, CLICK_USE_WINDOW),
           "app": (CLICK_ANSWER_WINDOW, CLICK_USE_WINDOW)}   # slice B: same clock as a click
KINDS = ("click", "app")                     # a new kind is its own reviewed change (app: slice B, Deskhand)
CLEAR_NO = ("no", "decline", "deny")         # #181 ruling d: trimmed, case-insensitive
STATES_OPEN = ("asked", "approved")
STATES_FINAL = ("declined", "expired", "used", "lapsed")
EVENT_KIND = "countersign"
REFUSED_NO_HUMAN = ("Nobody can approve this: the home has no default_human (humans.json), or that ID is not "
                    "configured as a human sender. Nothing was asked.")


GRANTS_FILE = "countersign.json"            # s3 (ruling e): owner-written standing grants, owner-only CLI
GRANT_KINDS = ("click", "app_press", "app_type")
APP_GRANT_KINDS = {"press": "app_press", "type": "app_type"}   # slice B: plan action -> the grant it needs
LOOPBACK = ("127.0.0.1", "localhost", "[::1]")   # a page on this Mac (the test fixture)
# The only hosts a grant may name: this Mac, plus the public test site the owner cleared for test clicks (12-07).
# Reviewed code, not the owner's file: a third host takes a change here, never a file edit.
GRANT_HOSTS = LOOPBACK + ("the-internet.herokuapp.com",)
GRANT_MAX_USES = 100
GRANT_MAX_SPAN = timedelta(days=7)           # a grant is written per sitting; `until` at most a week ahead
GRANT_KEYS = ("id", "kind", "host", "names", "until", "max_uses")
APP_GRANT_KEYS = ("id", "kind", "app", "until", "max_uses")   # slice B (ruling B1)
# The only apps a grant may name (reviewed code, like GRANT_HOSTS): a second app takes a change here.
GRANT_APPS = ("calculator",)


class GrantError(ValueError):
    """countersign.json is not a valid grants file. At ask time an invalid file grants nothing (fails closed)."""


class NoApprover(ValueError):
    """F1: no default_human, or that ID's role isn't human. No record and no question are made."""


def _now():
    return datetime.now(timezone.utc)


def _parse(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def windows(kind):
    return WINDOWS.get(kind, (DEFAULT_ANSWER_WINDOW, DEFAULT_USE_WINDOW))


def digest(args):
    """sha256 of the canonical JSON of the exact arguments the act will run."""
    return hashlib.sha256(json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                          .encode("utf-8")).hexdigest()


def approver(store):
    """The home's default_human when it is a configured human sender (not an operator); else NoApprover (F1)."""
    cfg = capture.humans(store)
    human = cfg.get("default_human")
    if not human or human not in cfg["senders"] or human in ((cfg.get("operators") or {}).get("senders") or ()):
        raise NoApprover(REFUSED_NO_HUMAN)
    return human


def is_clear_no(body):
    return (body or "").strip().casefold() in CLEAR_NO


def get(store, approval_id):
    return store._find(TABLE, approval_id or "")


def ask(store, kind, subject_id, action, args, body, key, work_id=None, marks=None, policy=None):
    """Send the engine-made question and return (approval, question). The approval record is NOT saved: the caller
    saves it with ``save`` inside the transaction that commits its own record (so a lost race leaves none).
    policy: the act policy's {mode, stop} that made this act ask (docs/act-policy.md), kept on the record."""
    if kind not in KINDS:
        raise ValueError("Unknown guarded kind %r." % kind)
    human = approver(store)
    approval_id = "approval-" + uuid.uuid4().hex
    question = store._with_route(store._send(human, body, work_id, key, True,
                                             marks=dict(marks or {}, approval_id=approval_id)))
    answer_window, _ = windows(kind)
    asked = _parse(question["created_at"])
    record = dict(id=approval_id, kind=kind, subject_id=subject_id, action=action, args_digest=digest(args),
                  approver=human, work_id=question.get("work_id") or work_id, question_id=question["id"],
                  asked_at=question["created_at"], answer_by=_stamp(asked + answer_window), use_by=None,
                  state="asked", reason=None, decided_at=None, decided_by_event=None, event_id=None,
                  run_id=store.run_id)
    if policy is not None:
        record["policy"] = dict(policy)
    return record, question


# --- s3 standing grants (ruling e) ---------------------------------------------------------------------------

def validate_grants(data, now=None):
    """The grant list from a parsed countersign.json, or GrantError. Every rule is checked; nothing is coerced."""
    now = now or _now()
    if not isinstance(data, dict) or set(data) != {"grants"} or not isinstance(data["grants"], list):
        raise GrantError('countersign.json must be {"grants": [...]}.')
    seen, out = set(), []
    for entry in data["grants"]:
        if not isinstance(entry, dict):
            raise GrantError("each grant is an object.")
        keys = APP_GRANT_KEYS if entry.get("kind") in APP_GRANT_KINDS.values() else GRANT_KEYS
        if set(entry) != set(keys):
            raise GrantError("each %s grant has exactly the keys %s." % (entry.get("kind") or "click",
                                                                         ", ".join(keys)))
        gid = entry["id"]
        if not isinstance(gid, str) or not gid or len(gid) > 64 or not all(c.isalnum() or c in "-_." for c in gid):
            raise GrantError("grant id must be 1-64 letters, digits, '-', '_' or '.'.")
        if gid in seen:
            raise GrantError("grant id %s appears twice." % gid)
        seen.add(gid)
        if entry["kind"] not in GRANT_KINDS:
            raise GrantError("grant %s: kind must be one of %s." % (gid, ", ".join(GRANT_KINDS)))
        if keys is APP_GRANT_KEYS:
            if entry["app"] not in GRANT_APPS:
                raise GrantError("grant %s: app must be one of %s." % (gid, ", ".join(GRANT_APPS)))
        else:
            if entry["host"] not in GRANT_HOSTS:
                raise GrantError("grant %s: host must be one of %s (loopback, or the cleared test site)."
                                 % (gid, ", ".join(GRANT_HOSTS)))
            names = entry["names"]
            if (not isinstance(names, list) or not names
                    or not all(isinstance(n, str) and n.strip() and len(n) <= 200 for n in names)):
                raise GrantError("grant %s: names is a non-empty list of control names." % gid)
        uses = entry["max_uses"]
        if isinstance(uses, bool) or not isinstance(uses, int) or not 1 <= uses <= GRANT_MAX_USES:
            raise GrantError("grant %s: max_uses is a whole number from 1 to %d." % (gid, GRANT_MAX_USES))
        until = entry["until"]
        try:
            moment = _parse(until) if isinstance(until, str) else None
        except ValueError:
            moment = None
        if moment is None or moment.tzinfo is None:
            raise GrantError("grant %s: until is an ISO time with a timezone." % gid)
        if moment > now + GRANT_MAX_SPAN:
            raise GrantError("grant %s: until is at most %d days ahead." % (gid, GRANT_MAX_SPAN.days))
        out.append(dict(entry, until_at=moment))
    return out


def read_grants(home, now=None):
    """(grants, error). No file: ([], None). An unreadable or invalid file: ([], reason), so nothing is granted."""
    import os
    path = os.path.join(str(home), GRANTS_FILE)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return [], None
    except (OSError, ValueError) as exc:
        return [], "unreadable: %s" % type(exc).__name__
    try:
        return validate_grants(data, now), None
    except GrantError as exc:
        return [], str(exc)


def grant_uses(store, grant_id):
    """Approvals this grant has given (any later state): the count that max_uses bounds."""
    return store.db.execute("SELECT COUNT(*) FROM %s WHERE json_extract(data,'$.granted')=? OR EXISTS "
                            "(SELECT 1 FROM json_each(data,'$.grants') WHERE value=?)" % TABLE,
                            (grant_id, grant_id)).fetchone()[0]


def grant_for(store, kind, host, name, now=None):
    """The first grant covering this request (kind, exact GRANT_HOSTS host, normalized name, until, uses left), or None.
    Call it inside the transaction that saves the approval so two asks can't both take the last use."""
    from .click import norm
    now = now or _now()
    if host not in GRANT_HOSTS:
        return None
    grants, _ = read_grants(store.home, now)
    for entry in grants:
        if (entry["kind"] == kind and entry["host"] == host and now < entry["until_at"]
                and norm(name) in [norm(n) for n in entry["names"]]
                and grant_uses(store, entry["id"]) < entry["max_uses"]):
            return entry
    return None


def app_grants_for(store, app, actions, now=None):
    """Slice B: the grants that together cover a plan (one per guarded action kind it contains: press ->
    app_press, type -> app_type), each for this app, unexpired and with uses left; None when any is missing. A plan
    with no press and no type is never granted (it asks). Call inside the transaction that saves the approval."""
    now = now or _now()
    needed = sorted(APP_GRANT_KINDS[a] for a in set(actions) if a in APP_GRANT_KINDS)
    if not needed or app not in GRANT_APPS:
        return None
    grants, _ = read_grants(store.home, now)
    found = []
    for kind in needed:
        match = next((g for g in grants if g["kind"] == kind and g["app"] == app and now < g["until_at"]
                      and grant_uses(store, g["id"]) < g["max_uses"]), None)
        if match is None:
            return None
        found.append(match)
    return found


def granted(store, kind, subject_id, action, args, grant, work_id=None):
    """An approval decided at ask time by a standing grant: no question, no message, no event (the asker is told
    in the tool result). Saved and audited inside the caller's transaction; it counts as one of the grant's uses
    whether or not it is then used. It is used or lapses exactly like an answered approval."""
    from .store import timestamp
    if kind not in KINDS:
        raise ValueError("Unknown guarded kind %r." % kind)
    human = approver(store)
    now = timestamp()
    group = list(grant) if isinstance(grant, list) else [grant]   # slice B: a plan may take one grant per kind
    record = dict(id="approval-" + uuid.uuid4().hex, kind=kind, subject_id=subject_id, action=action,
                  args_digest=digest(args), approver=human, work_id=work_id, question_id=None, asked_at=now,
                  answer_by=now, use_by=_stamp(_parse(now) + windows(kind)[1]), state="approved", reason=None,
                  decided_at=now, decided_by_event="grant:" + "+".join(g["id"] for g in group),
                  granted=group[0]["id"], event_id=None, run_id=store.run_id)
    if len(group) > 1:
        record["grants"] = [g["id"] for g in group]
    save(store, record, "approval.granted")
    return record


def by_policy(store, kind, subject_id, action, args, stop=None, work_id=None, mode="auto"):
    """Act policy (docs/act-policy.md): an approval decided at ask time by the home's act-policy.json, with no
    question, message or event. stop None: ``approved`` (decided_by_event "policy:auto"), used or lapsing exactly like
    an answered approval. stop set: ``declined`` with reason "stop_<stop>" (decided_by_event "policy:stop:<stop>"),
    a refusal on record. Saved and audited (approval.granted / approval.refused) inside the caller's transaction."""
    from .store import timestamp
    if kind not in KINDS:
        raise ValueError("Unknown guarded kind %r." % kind)
    human = approver(store)
    now = timestamp()
    refused = stop is not None
    record = dict(id="approval-" + uuid.uuid4().hex, kind=kind, subject_id=subject_id, action=action,
                  args_digest=digest(args), approver=human, work_id=work_id, question_id=None, asked_at=now,
                  answer_by=now, use_by=None if refused else _stamp(_parse(now) + windows(kind)[1]),
                  state="declined" if refused else "approved", reason="stop_" + stop if refused else None,
                  decided_at=now, decided_by_event="policy:stop:" + stop if refused else "policy:auto",
                  policy={"mode": mode, "stop": stop}, event_id=None, run_id=store.run_id)
    save(store, record, "approval.refused" if refused else "approval.granted")
    return record


def grants_view(store):
    """`countersign grants show`: the file's validity, and each grant with its uses so far (no secrets)."""
    import os
    path = os.path.join(str(store.home), GRANTS_FILE)
    grants, error = read_grants(store.home)
    return dict(file=path, configured=os.path.exists(path), valid=error is None, error=error,
                grants=[dict({k: v for k, v in g.items() if k != "until_at"}, used=grant_uses(store, g["id"]))
                        for g in grants])


def set_grants(home, data):
    """Owner-only (the CLI calls authority.owner_only first). Validates, then writes 0600 atomically."""
    import os
    from pathlib import Path
    from .byline import _atomic_write
    validate_grants(data)
    target = Path(os.path.join(str(home), GRANTS_FILE))
    _atomic_write(target, json.dumps(data, indent=2, sort_keys=True) + "\n", 0o600)
    return dict(written=str(target), grants=len(data["grants"]))


def clear_grants(home):
    import os
    path = os.path.join(str(home), GRANTS_FILE)
    existed = os.path.exists(path)
    if existed:
        os.unlink(path)
    return dict(removed=path if existed else None)


def save(store, record, action):
    from .store import timestamp
    record["updated_at"] = timestamp()
    store._save(TABLE, record, action)
    return record


def verdict(store, record, question, event, text_ok):
    """(state, reason) from records only: the moved click.approval() rules, decided at answer time.
    approved | declined (not_approved | declined | not_an_answer) | expired."""
    if question is None or question.get("approval_id") != record["id"]:
        return "declined", "not_approved"
    if question.get("status") != "answered" or question.get("resolved_by_run") or question.get("secondhand"):
        return "declined", "not_approved"
    if event is None or event.get("reply_to") != question["id"] or event.get("kind") != "message":
        return "declined", "not_approved"      # C1: only a correlated reply decides
    cfg = capture.humans(store)
    if (not event.get("auth") or event.get("sender") != record.get("approver")
            or event.get("sender") != cfg.get("default_human")
            or capture.role_of(event, "in", cfg) != "human"):
        return "declined", "not_approved"      # C2: relays/operators/unauthenticated never count
    if _parse(event["created_at"]) > _parse(record["answer_by"]):
        return "expired", "expired"
    if text_ok(event.get("body")):
        return "approved", None
    if is_clear_no(event.get("body")):
        return "declined", "declined"
    return "declined", "not_an_answer"


def _approval_text(store, record):
    """The kind's rule for an approving reply."""
    if record["kind"] == "click":
        from . import click
        subject = store._find("clicks", record["subject_id"]) or {}
        name = subject.get("name")
        return lambda body: bool(name) and click.names_control(body, name)
    if record["kind"] == "app":
        from . import click, deskhand
        subject = store._find(deskhand.TABLE, record["subject_id"]) or {}
        text = deskhand.approve_text(subject) if subject.get("app") in deskhand.APPS else None
        return lambda body: bool(text) and click.norm(body) == click.norm(text)
    return lambda body: False


def _decide(store, record, state, reason, by, now):
    """Write the one decision and its event inside the caller's transaction. A record already decided is left."""
    allowed = ("approved", "declined", "expired") if record.get("state") == "asked" else \
        ("used", "lapsed") if record.get("state") == "approved" else ()
    if state not in allowed:
        return record                     # decided once: a later answer or tick never changes it
    record.update(state=state, reason=reason, decided_by_event=by)
    if state in ("approved", "declined", "expired"):
        record["decided_at"] = now
    if state == "approved":
        record["use_by"] = _stamp(_parse(now) + windows(record["kind"])[1])
    if state == "used":
        record["used_at"] = now
        save(store, record, "approval.used")
        return record
    if state == "lapsed":
        record["lapsed_at"] = now
    body = "%s for %s: %s%s" % (record["id"], record["subject_id"], state,
                                " (%s)" % reason if reason and reason != state else "")
    event = store._event(dict(sender="runtime", body=body, kind=EVENT_KIND, source="runtime",
                              external_id=record["id"] + ":" + state, work_id=record.get("work_id"),
                              thread=None, reply_to=None))
    record["event_id"] = event["id"]
    save(store, record, "approval." + state)
    _wake(store, record, event, now)
    return record


def _wake(store, record, event, now):
    work = store._find("works", record.get("work_id") or "")
    if work is None:
        return
    work = store._work_view(work)
    if work["status"] != "waiting" or store._is_routine(work):
        return
    work["woken_by_countersign"] = dict(approval=record["id"], state=record["state"], event=event["id"], at=now,
                                        prior_waiting_for=work.get("waiting_for"),
                                        prior_wake_at=work.get("wake_at"),
                                        prior_waiting_question_ids=list(work.get("waiting_question_ids") or []))
    work.update(status="ready", waiting_for="", waiting_question_id=None, waiting_question_ids=[], wake_at=None,
                updated_at=now)
    store._save("works", work, "work.awakened")


def on_answer(store, question, event):
    """From Store._answer, inside its transaction: a reply to an approval question decides the approval once."""
    record = get(store, question.get("approval_id"))
    if record is None or record.get("state") != "asked":
        return None
    state, reason = verdict(store, record, question, event, _approval_text(store, record))
    return _decide(store, record, state, reason, event["id"], event["created_at"])


def decide(store, record, now=None):
    """Settle an asked record whose decision can be made from records now (inside the caller's transaction): its
    question left ``open`` without a correlated answer (withdrawn, proxy, a direct write), or answer_by passed.
    Returns the record (still ``asked`` when nothing can be decided yet)."""
    from .store import timestamp
    now = now or _now()
    if record.get("state") == "approved" and now > _parse(record["use_by"]):
        return _decide(store, record, "lapsed", "lapsed", "clock", timestamp())
    if record.get("state") != "asked":
        return record
    question = store._find("questions", record.get("question_id") or "")
    if question is not None and question.get("status") == "open":
        if now > _parse(record["answer_by"]):
            return expire(store, record, question, now)
        return record
    if question is not None and question.get("status") == "withdrawn":
        return _decide(store, record, "declined", "withdrawn", "question", timestamp())
    event = store._find("events", (question or {}).get("answer_event_id") or "")
    state, reason = verdict(store, record, question, event, _approval_text(store, record))
    return _decide(store, record, state, reason, event["id"] if event else "records", timestamp())


def expire(store, record, question, now):
    """Nobody answered by answer_by: expired, the question withdrawn (its undelivered message cancelled, #182)."""
    from .store import timestamp
    stamp = timestamp()
    _decide(store, record, "expired", "expired", "clock", stamp)
    if question is not None and question.get("status") == "open":
        store._question_withdraw(question, "approval %s expired" % record["id"], stamp)
    return record


def use(store, record, args, now=None):
    """The act's check, inside the caller's transaction: (ok, reason). ok moves the record to ``used``."""
    from .store import timestamp
    now = now or _now()
    record = decide(store, record, now)
    state = record.get("state")
    if state == "asked":
        return False, "waiting"
    if state == "lapsed":
        return False, "expired"
    if state != "approved":
        return False, record.get("reason") or state
    if digest(args) != record.get("args_digest"):
        return False, "args_changed"
    _decide(store, record, "used", None, "act", timestamp())
    return True, None


def settle(store, now):
    """Inside due_events' transaction: expire unanswered asks, lapse unused approvals. Returns the count."""
    from .store import timestamp
    count = 0
    moment = _parse(now)
    for record in store._all(TABLE):
        try:
            if record.get("state") in STATES_OPEN:
                before = record["state"]
                record = decide(store, record, moment)
                count += record.get("state") != before
        except Exception:  # noqa: BLE001 - one unreadable row never stops the others
            store._audit("approval.settle_skipped", record.get("id") or TABLE, {})
    return count


# --- plain yes (kit-r2 A, Codex GO event-d8224a86, rulings A1-A3) ------------------------------------------------

BOUND_SOLE_OPEN = "sole_open_approval"       # the stored event's reply_bound when a plain yes was bound
AMBIGUOUS_NOTICE = ("%d approval requests are open, so a plain yes can't tell which one you mean. Tap Reply on the "
                    "request you want and send: yes <name>.\n%s")


def _yes_word(body):
    from .click import norm
    words = norm(body).split()
    return bool(words) and words[0] == "yes"


def uncorrelated_target(store, sender, body, kind, source, channel, now=None):
    """A message that is not a correlated reply (reply_to None), read before Store.feed writes it. Read-only.

    Returns ("bind", record, question) when it approves the one open click approval of this human, ("ambiguous",
    [records]) when it says yes while two or more are open, else None. Every check verdict() makes about the
    sender is made here first (an authenticated channel; a source under one of humans.json's channel_prefixes, the
    human's own channels, as the engine names no provider (M25 C7); the home's default_human, configured as a human
    sender, not an operator or secretary), so a bound answer is never declined not_approved and never burns
    an approval. Open = kind click (A3: a future kind is its own reviewed change), state asked, this approver, its
    question open and addressed to this sender, and now <= answer_by. A late Reply to a closed approval question
    arrives here too (A2): it binds only as the sole open ask, with that ask's exact text."""
    if kind != "message" or channel is None:
        return None
    if not _yes_word(body):
        return None
    cfg = capture.humans(store)
    if not (source or "").startswith(tuple(cfg["channel_prefixes"])):
        return None
    # role_of is human only for a configured human sender on a source that is neither an operator's nor a
    # secretary's (humans.json can't make one ID both a human and an operator).
    if (not sender or sender != cfg.get("default_human")
            or capture.role_of(dict(sender=sender, source=source), "in", cfg) != "human"):
        return None
    now = now or _now()
    found = []
    for record in store._all(TABLE):
        if record.get("kind") != "click" or record.get("state") != "asked" or record.get("approver") != sender:
            continue
        if not record.get("answer_by") or now > _parse(record["answer_by"]):
            continue
        question = store._find("questions", record.get("question_id") or "")
        if (question is None or question.get("status") != "open" or question.get("approval_id") != record["id"]
                or sender not in (question.get("to"), question.get("to_id"))):
            continue
        found.append((record, question))
    if len(found) == 1:
        record, question = found[0]
        return ("bind", record, question) if _approval_text(store, record)(body) else None
    if len(found) > 1:
        return ("ambiguous", sorted((r for r, _ in found), key=lambda r: r.get("asked_at") or ""))
    return None


def ambiguous_notice(records):
    """The fixed message to the human when a plain yes can't be bound: the open requests' action lines only."""
    lines = "\n".join("%d) %s" % (n, r.get("action") or r["id"]) for n, r in enumerate(records, 1))
    return AMBIGUOUS_NOTICE % (len(records), lines)


def approve_text(store, record):
    """The exact reply that approves this record (s2 desk button), or None when the kind has none."""
    if record.get("kind") == "click":
        name = (store._find("clicks", record.get("subject_id") or "") or {}).get("name")
        return "yes " + name if name else None
    if record.get("kind") == "app":
        from . import deskhand
        subject = store._find(deskhand.TABLE, record.get("subject_id") or "") or {}
        return deskhand.approve_text(subject) if subject.get("app") in deskhand.APPS else None
    return None


def docket_view(store, question):
    """s2: what Lookout shows for an approval ask: kind, the action line and answer_by (F4: no args or digests).
    None unless the question is an approval question whose record still waits for an answer."""
    record = get(store, (question or {}).get("approval_id"))
    if not record or record.get("state") != "asked":
        return None
    return dict(kind=record["kind"], action=record["action"], answer_by=record["answer_by"])


def desk_view(store, question):
    """s2: docket_view plus the record ID and the exact approving reply, for the keyed answer desk only
    (``channel question``). The desk sends approve_text or ``no``, never the human's typing, so the C1/C2 checks
    and the kind's text rule decide exactly as for a typed reply. None when there is no approving text."""
    view = docket_view(store, question)
    text = approve_text(store, get(store, question.get("approval_id"))) if view else None
    if not text:
        return None
    return dict(id=question["approval_id"], kind=view["kind"], action=view["action"], answer_by=view["answer_by"],
                approve_text=text)


def line(store, limit=10):
    """Snapshot `approvals` (F4): open requests only, kind, action, state and answer_by. No args, tokens or digests."""
    rows = [r for r in store._all(TABLE) if r.get("state") in STATES_OPEN]
    rows.sort(key=lambda r: r.get("asked_at") or "")
    return [dict(id=r["id"], kind=r["kind"], action=r["action"], state=r["state"], answer_by=r["answer_by"])
            for r in rows[:limit]]
