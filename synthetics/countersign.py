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
WINDOWS = {"click": (CLICK_ANSWER_WINDOW, CLICK_USE_WINDOW)}
KINDS = ("click",)                           # a new kind is its own reviewed change
CLEAR_NO = ("no", "decline", "deny")         # #181 ruling d: trimmed, case-insensitive
STATES_OPEN = ("asked", "approved")
STATES_FINAL = ("declined", "expired", "used", "lapsed")
EVENT_KIND = "countersign"
REFUSED_NO_HUMAN = ("Nobody can approve this: the home has no default_human (humans.json), or that ID is not "
                    "configured as a human sender. Nothing was asked.")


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


def ask(store, kind, subject_id, action, args, body, key, work_id=None, marks=None):
    """Send the engine-made question and return (approval, question). The approval record is NOT saved: the caller
    saves it with ``save`` inside the transaction that commits its own record (so a lost race leaves none)."""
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
    return record, question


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


def approve_text(store, record):
    """The exact reply that approves this record (s2 desk button), or None when the kind has none."""
    if record.get("kind") == "click":
        name = (store._find("clicks", record.get("subject_id") or "") or {}).get("name")
        return "yes " + name if name else None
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
