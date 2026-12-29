"""The owner approves or declines an employee's request in Desk (docs/answer-desk.md, "Approving on a card").

A request is a Countersign record (countersign.py). Desk only carries the owner's decision: the same rules as for a
typed reply then decide. Desk asks for Touch ID or the Mac password before it sends an approval; this service can't
check that it did.

``request`` names exactly what the card showed: a hash over the record, its arguments and the question's text. It is
compared again in the transaction that stores the decision, so an approval never lands on anything else.
"""
import hashlib
import json
import re
import unicodedata

from . import chat_history, countersign
from .store import ChannelError

DECISIONS = ("approve", "decline")
DECLINE_TEXT = "no"
PROMPT_MAX = 300   # characters of the action in the Touch ID prompt
NAME_MAX = 100     # of a control's name, when the whole action is longer than that
SAFE = "Nothing is pressed or submitted."   # the end of a form request's last line, worth keeping on the card
# Unicode's quotation marks, and signs that look like them. A page can put any of them in a button's name.
QUOTES = re.compile("[\"'`\u00ab\u00bb\u00b4\u02b9-\u02bd\u02ca\u02cb\u02dd\u02ee\u02f5\u02f6\u05f3\u05f4\u2018-\u201f\u2032-\u2037"
                    "\u2039\u203a\u2057\u275b-\u2760\u276e\u276f\u2e42\u3003\u300c-\u300f\u301d-\u301f\ufe41-\ufe44\uff02\uff07"
                    "\uff40\uff62\uff63\U0001f676-\U0001f678]+")
HOW_TO_REPLY = ("To allow it, tap Reply on this message and send: ", "Anything else declines. ")


class Refusal(Exception):
    """Nothing was stored. The text is for the owner."""


def enabled(policy, reader):
    """Its own permission, on top of reading the owner's questions and writing in chat."""
    return (policy.get("owner_approvals") is True and policy.get("owner_questions") is True
            and policy.get("compose") is True and reader in policy["connectors"])


def grant(store, credential, human, employee, binding):
    if binding is None or employee != store.identity()["id"]:
        raise ChannelError("not_routed", "Approving needs enrollment.")
    policy, channel = chat_history._grant(store, credential, human, employee, binding)
    if binding[1].owner_questions is not True or not enabled(policy, channel["id"]):
        raise ChannelError("not_routed", "Approving not enabled.")
    return channel


def event_id(employee, human, nonce):
    scope = hashlib.sha256(json.dumps([employee, human]).encode()).hexdigest()
    return "desk-approval:" + scope + ":" + nonce


def _name(store):
    return store.identity()["name"]


def _waiting(store, question, human):
    """(record, approving text) of a request that still waits for this owner, or a Refusal that says why not."""
    name = _name(store)
    record = countersign.get(store, question.get("approval_id"))
    text = countersign.approve_text(store, record) if record else None
    if not text or record.get("approver") != human or record.get("question_id") != question["id"]:
        raise Refusal("This request can’t be approved here, so nothing was approved.")
    expired = Refusal("This request has expired, so nothing was approved. %s can ask again." % name)
    if record["state"] == "expired":
        raise expired
    if question["status"] == "withdrawn":
        raise Refusal("%s took this request back, so nothing was approved." % name)
    if record["state"] != "asked" or question["status"] != "open":
        raise Refusal("This request was already answered. Nothing was changed.")
    if countersign._now() > countersign._parse(record["answer_by"]):
        raise expired
    return record, text


def _request(record, question, text):
    shown = [record["id"], record["kind"], record["subject_id"], record["args_digest"], record["action"],
             record["answer_by"], question["id"], question["body"], text]
    return hashlib.sha256(json.dumps(shown).encode()).hexdigest()


def card(store, question, human):
    """What an inbox card needs to offer Approve and Decline, or None. No arguments or digests (F4)."""
    try:
        record, text = _waiting(store, question, human)
    except Refusal:
        return None
    return dict(id=_request(record, question, text), action=record["action"], answer_by=record["answer_by"])


def card_body(body):
    """The question without the two lines on how to answer it in a message."""
    lines = [SAFE if line.startswith(HOW_TO_REPLY[1]) and line.endswith(SAFE) else line for line in body.split("\n")]
    return "\n".join(line for line in lines if not line.startswith(HOW_TO_REPLY))


def _plain(text):
    """One line without invisible characters: page and app names end up in a system prompt."""
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c for c in text
                   if unicodedata.category(c) not in ("Cf", "Cs"))
    return " ".join(text.split())


def prompt(store, record):
    """What the owner's finger is for. macOS writes it after "Synthetics Desk is trying to"."""
    action = _plain(record["action"])
    if record["kind"] == "click":
        # The page chose this name. It must not end its own quotes and name another site.
        from . import click
        subject = store._find("clicks", record["subject_id"])
        name = QUOTES.sub("'", _plain(subject["name"]))
        if len(action) > PROMPT_MAX and len(name) > NAME_MAX:
            name = name[:NAME_MAX] + "…"
        action = _plain(click.action_line(dict(subject, name=name)))
    elif len(action) > PROMPT_MAX:
        # "fill in Safari on example.com: ...": the app and the site come first, and neither can hold ": ".
        from . import deskhand
        steps = len(store._find(deskhand.TABLE, record["subject_id"])["plan"])
        action = "%s: %d steps, all listed on the card" % (action.split(": ")[0], steps)
    return "let %s %s" % (_plain(_name(store)), action)


def approved_text(name, subject, minutes):
    """Pressing Approve put Desk in front, and a hand on the mouse: both keep the action from starting."""
    host, app = subject.get("host"), subject.get("browser") or subject.get("app")
    place = "Zoom" if app == "us.zoom.xos" else "the page on " + _plain(host) if host else None
    hands = "leave the mouse and keyboard alone for a minute."
    return "Approved. %s %s can do this once, within %d minutes." % (
        "Go back to %s, then %s" % (place, hands) if place else hands.capitalize(), name, minutes)


def check(store, question, human, request, body):
    """In Store.feed's transaction, right before the decision is stored."""
    record, text = _waiting(store, question, human)
    if request != _request(record, question, text):
        raise Refusal("This request has changed since you looked at it, so nothing was approved.")
    if body not in (text, DECLINE_TEXT):
        raise ChannelError("bad_line", "Expected a decision.")


def _question(store, qid, human):
    question = store._find("questions", qid)
    if (question is None or question["to"] != human or (question.get("to_id") or human) != human
            or question.get("approval_id") is None):
        raise ChannelError("unknown_message", "No such request.")
    return question


def _prepare(store, human, qid):
    with store._tx():
        question = _question(store, qid, human)
        record, text = _waiting(store, question, human)
        return dict(request=_request(record, question, text), prompt=prompt(store, record))


def _run(store, credential, human, request, binding):
    employee, qid, nonce = request["employee"], request["question"], request["nonce"]
    approve = request["decision"] == "approve"
    question = _question(store, qid, human)
    # The text of a settled request too: the same press again must find its own first result.
    text = countersign.approve_text(store, countersign.get(store, question["approval_id"]) or {})
    if not text:
        raise Refusal("This request can’t be approved here, so nothing was approved.")
    # A repeat of this press returns the event it stored; any other press on a settled request is refused.
    store.feed(human, text if approve else DECLINE_TEXT, source="lookout:desk", credential=credential,
               reply_to=qid, external_id=event_id(employee, human, nonce),
               desk_answer=(employee, nonce, binding, request["request"]))
    record, name = countersign.get(store, question["approval_id"]), _name(store)
    if approve and record["state"] in ("approved", "used", "lapsed"):
        minutes = int(countersign.windows(record["kind"])[1].total_seconds()) // 60
        from . import deskhand
        subject = store._find("clicks" if record["kind"] == "click" else deskhand.TABLE, record["subject_id"])
        return dict(receipt="approved", text=approved_text(name, subject or {}, minutes))
    if not approve and record["state"] == "declined":
        return dict(receipt="declined", text="Declined. %s won’t do this." % name)
    raise Refusal("Your decision was saved, but it didn’t count as an approval. %s won’t do this." % name)


def contract(store, credential, human, request, *, binding):
    """One step for the paired owner. "prepare" stores nothing; "run" stores the decision, once per nonce."""
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    fields = {"employee", "question", "step"}
    step = request.get("step")
    if step == "run":
        fields |= {"request", "decision", "nonce"}
    if (step not in ("prepare", "run") or set(request) != fields
            or not all(isinstance(v, str) for v in request.values())
            or not store.QUESTION_FULL_ID.fullmatch(request["question"])
            or step == "run" and (request["decision"] not in DECISIONS
                                  or not re.fullmatch("[0-9a-f]{64}", request["request"])
                                  or not re.fullmatch("[0-9a-f]{32}", request["nonce"]))):
        raise ChannelError("bad_line", "Expected one decision.")
    grant(store, credential, human, request["employee"], binding)
    try:
        if step == "prepare":
            return _prepare(store, human, request["question"])
        return _run(store, credential, human, request, binding)
    except Refusal as exc:
        return dict(error=dict(code="changed", text=str(exc)))
