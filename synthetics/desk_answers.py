"""Enrolled ordinary questions only. The paired session is bearer authority."""
import hashlib
import hmac
import json
import re
import secrets

from . import chat_history, desk_feed
from .store import ChannelError


# Ordinary Store._send question fields and routing metadata only. Engine
# marks (even null) and future kinds require a separate authority review.
_ORDINARY = frozenset("""
    id message_id created_at status answer_event_id to body work_id work_ids
    project project_by recipient_work_id thread in_reply_to relays to_id routed_by routed_at
""".split())


def _answer_grant(member, policy):
    return (member.owner_questions is True and member.owner_answers is True
            and policy.get("owner_questions") is True and policy.get("owner_answers") is True)


def _ordinary(store, row, qid, human):
    # _answer cancels the linked outbox message. Require a matching
    # question in both directions before offering or committing an answer.
    if not (row.keys() <= _ORDINARY and row.get("id") == qid and row.get("status") == "open"
            and "answer_event_id" in row and row["answer_event_id"] is None
            and row.get("to") == human and row.get("to_id") in (None, human)
            and isinstance(row.get("message_id"), str)
            and re.fullmatch("message-[0-9a-f]{32}", row["message_id"]) is not None
            and isinstance(row.get("body"), str) and bool(row["body"].strip())
            and desk_feed.question_title(row["body"], False)[0] == "needs_you"):
        return False
    message = store._find("messages", row["message_id"])
    return (message is not None and message.get("kind") == "question"
            and message.get("id") == row["message_id"] and message.get("question_id") == qid
            and message.get("sender") == store.identity()["id"]
            and isinstance(row.get("created_at"), str)
            and (row.get("thread") is None or isinstance(row["thread"], str))
            and all(message.get(k) == row.get(k) for k in ("to", "body", "thread", "created_at")))


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _check(store, key, human, binding, session, request, submit=False):
    generation, member = binding
    policy, channel = chat_history._grant(store, key, human, store.identity()["id"], binding)
    if not session or not _answer_grant(member, policy):
        raise ChannelError("not_routed", "Owner answers not enabled.")
    fields = {"employee", "question_id"}
    if submit:
        fields.update(("nonce", "token", "answer"))
    if (request.keys() != fields or not all(isinstance(v, str) for v in request.values())
            or request["employee"] != member.employee
            or not store.QUESTION_FULL_ID.fullmatch(request["question_id"])):
        raise ChannelError("bad_line", "Invalid request.")
    scope = ["desk-answer-v3", generation, member.employee, str(member.home), member.slot,
             human, request["question_id"]]
    # This synthetic enrollment channel is not a generic feeder. Only
    # the explicit two-sided answer grant permits this distinct source.
    return dict(channel, source_prefixes=["lookout:answer"]), scope


def _token(key, scope, session, nonce, revision):
    payload = _digest([scope, session, nonce, revision])
    return revision + hmac.digest(key, payload.encode(), "sha256").hex()


def _audit(store, channel, human, qid, result, event=None):
    store._audit("desk.owner_answer", qid, dict(channel=channel["id"], owner=human,
                 employee=store.identity()["id"], result=result, event_id=event))


def review(store, key, human, request, *, binding, session):
    with store._tx():
        channel, scope = _check(store, key, human, binding, session, request)
        qid = request["question_id"]
        row = store._find("questions", qid)
        if not row or not _ordinary(store, row, qid, human):
            raise ChannelError("unknown_message", "Unavailable question.")
        nonce = secrets.token_hex(16)
        token = _token(key, scope, session, nonce, _digest(row))
        _audit(store, channel, human, qid, "review")
        return dict(question_id=qid, body=row["body"], nonce=nonce, token=token)


def answer(store, key, human, request, *, binding, session):
    event = store.feed(human, request["answer"], source="lookout:answer", credential=key,
                       reply_to=request["question_id"], desk_answer=(binding, session, request))
    return dict(status="accepted", event_id=event["id"])


def prepare(store, key, human, form, payload):
    """Inside feed's transaction, before checking for a duplicate or applying any effects."""
    binding, session, request = form
    channel, scope = _check(store, key, human, binding, session, request, submit=True)
    nonce, token = request["nonce"], request["token"]
    if (not re.fullmatch("[a-f0-9]{32}", nonce) or not re.fullmatch("[a-f0-9]{128}", token)
            or not hmac.compare_digest(token, _token(key, scope, session, nonce, token[:64]))):
        raise ChannelError("auth_failed", "Invalid review.")
    if len(request["answer"].encode()) > 8192:
        raise ChannelError("bad_line", "Invalid answer.")
    qid = request["question_id"]
    row = store._find("questions", qid)
    if not row:
        raise ChannelError("conflict", "Unavailable question.")
    payload.update(body=request["answer"], thread=row.get("thread"), external_id=_digest([scope, nonce]))
    # Do not duplicate the answer text or store the form in idempotency.
    comparison = dict(digest=_digest([payload, token]))
    return channel, comparison, row, token[:64]


def verify(store, channel, payload, row, revision, event=None):
    qid, human = payload["reply_to"], payload["sender"]
    if event is None:
        if not _ordinary(store, row, qid, human) or _digest(row) != revision:
            raise ChannelError("conflict", "Review changed.")
    else:
        if (row["status"] != "answered" or row["answer_event_id"] != event["id"]
                or (event.get("auth") or {}).get("channel") != channel["id"]
                or any(event.get(k) != payload[k] for k in
                       ("reply_to", "body", "sender", "thread", "source", "external_id", "kind"))):
            raise ChannelError("conflict", "Cannot confirm original answer.")
        _audit(store, channel, human, qid, "replay", event["id"])
