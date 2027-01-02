"""M25 channel contract v1: the CLI + JSON-lines surface adapters use (docs/channel-contract.md).

Adapters never import Store or SQLite; they run `synthetics --home H channel …`. Every request
and response line carries "v": 1. Every command except `version` takes --key-file; the key hash
selects the channel record in home H. Errors use the closed set in store.ChannelError.CODES.
Exit status: 0 when every line was processed (per-line rejections included), 2 on usage,
version or auth failure, or when refused inside an employee session.
"""
from __future__ import annotations

import json
import os
import re
import sys

from . import __version__
from .capture import humans
from .chat_history import chat_display, chat_history, chat_send
from .store import EMPLOYEE_ID, SESSION_ENV, ChannelError, Store, read_credential_file, timestamp

VERSION = 1
SUPPORTED = (1,)
INBOUND_FIELDS = ("external_id", "occurred_at", "sender", "body", "source", "thread", "reply_to", "in_reply_to",
                  "question_id", "recipient_work_id", "project", "kind", "routed", "provider", "level", "team_ask",
                  "direct_chat")
# v1 additive features (#100 P1). An adapter sends `provider` or calls `identity` only when `channel version` lists
# the feature, so it keeps working unchanged against an older Synthetics.
# Relay R3 (synthetics-relay P0-r3.1 G1/G2/G4): `level` on inbound lines, `channel hop`, `routed_to` on a delivered
# ack. The pending view's `level` key is additive and needs no feature check.
# #188: `--routed-to` on `channel reconcile`, so an alias question reconciled delivered is routed too.
# S5 (synthetics-relay #12): `--final` on `channel reconcile failed`: never resent, one delivery_failed notice.
# image-send S1: `kind: image` rows carry `image` {sha256, size, type, width, height, name, path} in the pending view.
# Team ask T2 (Codex t1 R-a, 12-10): `asks-out`, `ask-leg`, `ask-in` for the asker's relay client; `team_ask` on an
# inbound line, `team_pass` rows in the pending view and `leg-handled` for a member's.
FEATURES = ("inbound.provider", "identity", "inbound.level", "hop", "ack.routed_to", "reconcile.routed_to", "image",
            "reconcile.final", "team_ask", "request_claim", "ask_leg_claim", "inbound.direct_chat", "chat-history", "chat-send", "chat-display",
            "pending.filter")
LEVELS = ("urgent", "normal", "background")
PROVIDER_MAX_BYTES = 256
PROVIDER_MAX_KEYS = 8
PROVIDER_TEXT_MAX = 64
_PROVIDER_KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")  # fullmatch: $ would accept a trailing newline
PROVIDER_INT_MIN, PROVIDER_INT_MAX = -2 ** 63, 2 ** 63 - 1  # signed 64-bit


class UsageFailure(Exception):
    """A whole-command failure: printed as one error line, exit 2."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _err(code, message):
    error = {"code": code, "message": str(message)}
    # relay-answer slice 2: "late_reply": true when an inbound line's question is closed and the sender is its
    # recipient (the adapter may tell the human once). Added only when true, so older readers see no change.
    error.update({k: v for k, v in (getattr(message, "detail", None) or {}).items() if v})
    return error


def _emit(out, obj):
    out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    out.flush()


def _lines(stream):
    """Yield (parsed_or_None, error_or_None) for each nonblank input line."""
    for raw in stream:
        if not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except ValueError as exc:
            yield None, _err("bad_line", "not JSON: %s" % exc)
            continue
        if not isinstance(item, dict):
            yield None, _err("bad_line", "each line must be a JSON object")
            continue
        if item.get("v") not in SUPPORTED:
            yield item, _err("bad_version", "unsupported v %r; supported %s" % (item.get("v"), list(SUPPORTED)))
            continue
        yield item, None


def _opt_text(item, field):
    value = item.get(field)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ChannelError("bad_line", "%s must be nonempty text or null" % field)
    return value


def _provider(item):
    """#100 P1: optional provider references for the message (e.g. Telegram message_id, reply_to_message_id,
    chat_id). Transport-neutral: a small flat object of short keys whose values are integers, short text or null.
    Stored on the event as `provider`: not interpreted by the engine and never echoed by event-status, but
    visible to the employee on the event (e.g. in pending_events)."""
    value = item.get("provider")
    if value is None:
        return None
    if not isinstance(value, dict) or not value or len(value) > PROVIDER_MAX_KEYS:
        raise ChannelError("bad_line", "provider must be a nonempty object of at most %d keys" % PROVIDER_MAX_KEYS)
    for key, ref in value.items():
        if not isinstance(key, str) or not _PROVIDER_KEY.fullmatch(key):
            raise ChannelError("bad_line", "provider key %r must match [a-z][a-z0-9_]{0,31}" % key)
        if ref is None or (isinstance(ref, int) and not isinstance(ref, bool)
                           and PROVIDER_INT_MIN <= ref <= PROVIDER_INT_MAX):
            continue
        if isinstance(ref, str) and ref.strip() and len(ref) <= PROVIDER_TEXT_MAX:
            continue
        raise ChannelError("bad_line", "provider.%s must be a signed 64-bit integer, nonempty text of at most %d characters, "
                           "or null" % (key, PROVIDER_TEXT_MAX))
    if len(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")) > PROVIDER_MAX_BYTES:
        raise ChannelError("bad_line", "provider is over %d bytes" % PROVIDER_MAX_BYTES)
    return value


def _team_leg(item):
    """Team ask T2 (feature team_ask): {project, ask, asker} when this line is a leg of a remote team ask. The asker
    is the sender (the relay envelope's from); the home then offers team_pass with event=<this event>."""
    value = item.get("team_ask")
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"project", "ask", "asker"}:
        raise ChannelError("bad_line", "team_ask must be {project, ask, asker}")
    for key, text in value.items():
        if not isinstance(text, str) or not text.strip() or len(text) > PROVIDER_TEXT_MAX * 2:
            raise ChannelError("bad_line", "team_ask.%s must be nonempty text of at most %d characters"
                               % (key, PROVIDER_TEXT_MAX * 2))
    if value["asker"] != item.get("sender"):
        raise ChannelError("bad_line", "team_ask.asker must be the sender")
    if item.get("question_id"):
        raise ChannelError("bad_line", "a team ask leg is not an answer (no question_id)")
    return dict(value)


def _inbound_one(store, channel, credential, item):
    for field in ("external_id", "sender", "body", "source"):
        if not isinstance(item.get(field), str) or not item[field].strip():
            raise ChannelError("bad_line", "%s is required nonempty text" % field)
    for field in ("occurred_at", "thread", "reply_to", "in_reply_to", "question_id", "recipient_work_id", "project"):
        _opt_text(item, field)
    provider = _provider(item)
    team_leg = _team_leg(item)
    direct_chat = item.get("direct_chat", False)
    if "direct_chat" in item and direct_chat is not True:
        raise ChannelError("bad_line", "direct_chat must be true or absent")
    level = item.get("level")
    if level is not None and level not in LEVELS:
        # Relay R3 G1: the sender's level (#170). Unknown values are refused, never read as normal.
        raise ChannelError("bad_line", "level must be one of %s or null" % ", ".join(LEVELS))
    kind = item.get("kind") or "message"
    if kind != "message":
        raise ChannelError("bad_line", "kind must be \"message\" in contract v1")
    if not any(item["source"].startswith(prefix) for prefix in channel["source_prefixes"]):
        raise ChannelError("source_not_allowed", "Channel %s may not write source %s."
                           % (channel["id"], item["source"]))
    question_id = item.get("question_id")
    if item.get("routed") is not None and item.get("routed") is not True:
        raise ChannelError("bad_line", "routed must be true or absent")
    if item.get("routed") and not question_id:
        raise ChannelError("bad_line", "routed:true needs question_id")
    if item.get("routed") and item["sender"] not in humans(store)["operators"]["senders"]:
        # R2: only a configured operator may relay a human's answer; any other keyed channel would
        # otherwise be able to stamp to_id on a human-addressed question.
        raise ChannelError("invalid_state", "routed:true is accepted only from a sender in humans.json "
                           "operators.senders; %s is not one." % item["sender"])
    # Generic reply metadata never answers a question; only question_id does (M06/M18).
    in_reply_to = item.get("in_reply_to") or item.get("reply_to")
    before = store.db.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
    route = None
    if question_id and item.get("routed"):
        # C1: an operator relays a human's answer. Record who routed it to whom (audited
        # question.routed) so the answer is accepted from this sender; never silently.
        question = store._find("questions", question_id)
        if question is None:
            raise ChannelError("unknown_message", "No question %s in this home." % question_id)
        if question["status"] == "open" and item["sender"] not in (question["to"], question.get("to_id")):
            # Issue #9: the stamp is made inside the feed's transaction, so a rejected feed leaves none.
            if question.get("to_id"):
                raise ChannelError("conflict", "Question %s is already routed to %s; refusing to re-stamp it as %s."
                                   % (question_id, question["to_id"], item["sender"]))
            route = "channel:%s" % channel["id"]
    try:
        event = store.feed(item["sender"], item["body"], thread=item.get("thread"), reply_to=question_id,
                           source=item["source"], external_id=item["external_id"],
                           occurred_at=item.get("occurred_at"), in_reply_to=in_reply_to, credential=credential,
                           recipient_work_id=item.get("recipient_work_id"), project=item.get("project"),
                           route=route, provider=provider, level=level, team_leg=team_leg,
                           direct_chat=direct_chat)
    except ChannelError:
        raise
    except ValueError as exc:
        text = str(exc)
        if "Reply must come from" in text:
            late = bool(question_id) and store.late_reply_target(question_id, item["sender"]) is not None
            raise ChannelError("invalid_state", text + " (an operator relaying a human's answer sets \"routed\": true)",
                               late_reply=late)
        if "different" in text or "idempotency" in text.lower() or "already routed" in text:
            raise ChannelError("conflict", text)
        raise ChannelError("bad_line", text)
    result = "duplicate" if event.get("seq", before + 1) <= before else "accepted"
    return dict(v=VERSION, external_id=item["external_id"], result=result, event_id=event["id"], error=None)


def _ack_one(store, credential, item, instance):
    message_id = item.get("message_id")
    if not isinstance(message_id, str) or not message_id.strip():
        raise ChannelError("bad_line", "message_id is required")
    retryable = item.get("retryable", False)
    if not isinstance(retryable, bool):
        raise ChannelError("bad_line", "retryable must be true or false")
    routed_to = item.get("routed_to")
    if routed_to is not None and (not isinstance(routed_to, str) or not EMPLOYEE_ID.fullmatch(routed_to)):
        raise ChannelError("bad_line", "routed_to must be an employee ID (employee-<32 hex>) or absent")
    result, state = store.channel_ack(credential, message_id, item.get("outcome"), receipt=item.get("receipt"),
                                      retryable=retryable, detail=item.get("detail"), instance=instance,
                                      routed_to=routed_to)
    return dict(v=VERSION, message_id=message_id, result=result, state=state, error=None)


HOP_FIELDS = ("question_id", "hop", "since", "via", "sender")


def _hop_one(store, channel, item):
    """Relay R3 G2: one hop notice for a question this home asked (contract §4.1), into Store.question_hop.
    Never an event, never wakes work, never answers. Result recorded | duplicate | stale."""
    for field in HOP_FIELDS:
        if not isinstance(item.get(field), str) or not item[field].strip():
            raise ChannelError("bad_line", "%s is required nonempty text" % field)
    if item["hop"] not in Store.HOPS:
        raise ChannelError("bad_line", "hop must be one of %s" % ", ".join(Store.HOPS))
    person = _opt_text(item, "person")
    if (item["hop"] == "with-person") != bool(person):
        raise ChannelError("bad_line", "person is required for with-person and only for it")
    try:
        since = timestamp(item["since"])
    except ValueError as exc:
        raise ChannelError("bad_line", "since: %s" % exc)
    if store._find("questions", item["question_id"]) is None:
        raise ChannelError("unknown_message", "No question %s in this home." % item["question_id"])
    try:
        question = store.question_hop(item["question_id"], item["hop"], since, item["via"], item["sender"],
                                      person=person, channel_id=channel["id"])
    except ValueError as exc:
        raise ChannelError("invalid_state", str(exc))
    result = "duplicate" if question.get("already") else "stale" if question.get("stale") else "recorded"
    return dict(v=VERSION, question_id=item["question_id"], result=result, error=None)


def _ask_one(store, item, fn):
    """Team ask T2: one ask-leg / ask-in line. A ledger refusal is invalid_state with the ledger's reason."""
    from .projects import ProjectError
    try:
        result = fn(store, item)
    except ProjectError as exc:
        if exc.code == "unknown_ask":
            raise ChannelError("unknown_message", str(exc))
        raise ChannelError("invalid_state", str(exc), reason=exc.code)
    except LookupError as exc:
        raise ChannelError("unknown_message", str(exc))
    except ValueError as exc:
        raise ChannelError("bad_line", str(exc))
    out = dict(v=VERSION, project=item.get("project"), ask=item.get("ask"), member=item.get("member"), error=None)
    out.update(result if isinstance(result, dict) else {"result": result})   # ask-claim-in returns a dict (C2b)
    return out


def run(args, home, stdin=None, stdout=None):
    """Execute one `channel` contract command. Returns the exit status."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    command = args.channel_command
    if command == "version":
        _emit(stdout, dict(v=VERSION, supported=list(SUPPORTED), synthetics=__version__, features=list(FEATURES)))
        return 0
    try:
        if os.environ.get(SESSION_ENV):
            raise UsageFailure("in_session", "channel %s is an adapter/operator operation and is refused inside "
                               "an employee session (%s is set)." % (command, SESSION_ENV))
        if not args.key_file:
            raise UsageFailure("auth_failed", "--key-file is required")
        try:
            credential = read_credential_file(args.key_file)
        except (OSError, ValueError) as exc:
            raise UsageFailure("auth_failed", str(exc))
        with Store(home) as store:
            try:
                channel = store._channel_by_key(credential)
                store._refuse_sealed()  # Satchel P2 (#111 L2): a moved home refuses every keyed command
            except ChannelError as exc:
                raise UsageFailure(exc.code, str(exc))
            instance = getattr(args, "instance", None)
            if command == "inbound":
                for item, error in _lines(stdin):
                    external_id = item.get("external_id") if isinstance(item, dict) else None
                    if error is None:
                        try:
                            _emit(stdout, _inbound_one(store, channel, credential, item))
                            continue
                        except ChannelError as exc:
                            error = _err(exc.code, exc)
                    _emit(stdout, dict(v=VERSION, external_id=external_id, result="rejected", event_id=None,
                                       error=error))
                return 0
            if command == "hop":
                for item, error in _lines(stdin):
                    question_id = item.get("question_id") if isinstance(item, dict) else None
                    if error is None:
                        try:
                            _emit(stdout, _hop_one(store, channel, item))
                            continue
                        except ChannelError as exc:
                            error = _err(exc.code, exc)
                    _emit(stdout, dict(v=VERSION, question_id=question_id, result="rejected", error=error))
                return 0
            if command in ("claim-in", "claim-result"):
                # Claim C2 (feature request_claim): the coordinator takes a remote claim; a member home takes the answer.
                from . import requestclaims
                for item, error in _lines(stdin):
                    item_ = item if isinstance(item, dict) else {}
                    if error is None:
                        try:
                            if command == "claim-in":
                                try:
                                    _emit(stdout, requestclaims.claim_in(store, item))
                                except ChannelError:
                                    raise
                                except ValueError as exc:
                                    raise ChannelError("bad_line", str(exc))
                            else:
                                _emit(stdout, requestclaims.claim_result(store, item))
                            continue
                        except ChannelError as exc:
                            error = _err(exc.code, exc)
                    _emit(stdout, dict(v=VERSION, ref=item_.get("ref"), message_id=item_.get("message_id"),
                                       result="rejected", error=error))
                return 0
            if command in ("ask-leg", "ask-in", "ask-claim-in"):
                from . import asks
                fn = {"ask-leg": asks.leg_record, "ask-in": asks.leg_in, "ask-claim-in": asks.leg_claim}[command]
                for item, error in _lines(stdin):
                    item_ = item if isinstance(item, dict) else {}
                    if error is None:
                        try:
                            _emit(stdout, _ask_one(store, item, fn))
                            continue
                        except ChannelError as exc:
                            error = _err(exc.code, exc)
                    _emit(stdout, dict(v=VERSION, project=item_.get("project"), ask=item_.get("ask"),
                                       member=item_.get("member"), result="rejected", error=error))
                return 0
            if command == "ack":
                for item, error in _lines(stdin):
                    message_id = item.get("message_id") if isinstance(item, dict) else None
                    if error is None:
                        try:
                            _emit(stdout, _ack_one(store, credential, item, instance))
                            continue
                        except ChannelError as exc:
                            error = _err(exc.code, exc)
                    _emit(stdout, dict(v=VERSION, message_id=message_id, result="rejected", state=None, error=error))
                return 0
            try:
                if command == "pending":
                    for line in store.channel_pending(credential, limit=args.limit, instance=instance, to=args.to,
                                                      after=args.after, thread=args.thread):
                        _emit(stdout, line)
                elif command == "uncertain":
                    for line in store.channel_uncertain(credential, instance=instance):
                        _emit(stdout, line)
                elif command == "claim":
                    _emit(stdout, store.channel_claim(credential, args.message, instance=instance))
                elif command == "reconcile":
                    result, state = store.channel_reconcile(credential, args.message, args.outcome,
                                                            receipt=args.receipt, note=args.note, by=args.by,
                                                            routed_to=args.routed_to, final=args.final)
                    _emit(stdout, dict(v=VERSION, message_id=args.message, result=result, state=state, error=None))
                elif command == "event-status":
                    _emit(stdout, store.channel_event_status(credential, args.event, source=args.source,
                                                             external_id=args.external_id))
                elif command == "event-reply":
                    _emit(stdout, store.channel_event_reply(credential, args.event, args.index, args.offset, args.cursor))
                elif command in ("chat-send", "chat-display"):
                    lines = list(_lines(stdin))
                    if len(lines) != 1 or lines[0][1]:
                        raise ChannelError("bad_line", "Expected one request.")
                    lines[0][0].pop("v")
                    submit = chat_send if command == "chat-send" else chat_display
                    _emit(stdout, submit(store, credential, args.human, lines[0][0]))
                elif command == "chat-history":
                    _emit(stdout, chat_history(store, credential, args.human))
                elif command == "question":
                    _emit(stdout, store.channel_question(credential, args.id))
                elif command == "asks-out":
                    from . import asks
                    members = args.member or []
                    if not members or not all(EMPLOYEE_ID.fullmatch(m or "") for m in members):
                        # condition b: the client names the members it routes; never every member
                        raise ChannelError("bad_line", "--member EMPLOYEE_ID is required (each member the client "
                                           "routes); asks-out never lists every member")
                    for line in asks.legs_out(store, members):
                        _emit(stdout, dict(v=VERSION, **line))
                elif command == "claims-via":
                    from . import requestclaims
                    if bool(args.employee) == bool(args.none):
                        raise ChannelError("bad_line", "give --employee EMPLOYEE_ID or --none")
                    try:
                        _emit(stdout, dict(v=VERSION, error=None, **requestclaims.set_via(store, args.employee)))
                    except ValueError as exc:
                        raise ChannelError("bad_line", str(exc))
                elif command == "claims-out":
                    from . import requestclaims
                    for line in requestclaims.claims_out(store):
                        _emit(stdout, line)
                elif command == "leg-handled":
                    for field in ("source", "external_id"):
                        if not isinstance(getattr(args, field), str) or not getattr(args, field).strip():
                            raise ChannelError("bad_line", "--%s is required" % field.replace("_", "-"))
                    event_id, result = store.team_leg_handled(credential, args.source, args.external_id)
                    _emit(stdout, dict(v=VERSION, event_id=event_id, result=result, error=None))
                elif command == "identity":
                    # #100 P1 (Codex F11): the employee this home belongs to, from the home's own identity row,
                    # so an adapter can pin a configured home to its employee_id. Keyed, read-only.
                    try:
                        me = store.identity()
                    except ValueError as exc:
                        raise ChannelError("invalid_state", str(exc))
                    _emit(stdout, dict(v=VERSION, employee_id=me["id"], name=me.get("name"), error=None))
                else:
                    raise UsageFailure("bad_line", "unknown channel command %s" % command)
            except ChannelError as exc:
                # Single-object commands report the rejection as their one output line.
                _emit(stdout, dict(v=VERSION, result="rejected", error=_err(exc.code, exc)))
                return 0 if exc.code not in ("auth_failed", "in_session") else 2
            return 0
    except UsageFailure as exc:
        _emit(stdout, dict(v=VERSION, result="rejected", error=_err(exc.code, exc)))
        return 2


def add_parsers(channel_sub):
    """Contract v1 subcommands under `synthetics channel`."""
    channel_sub.add_parser("version", help="contract versions supported (no key needed)")

    def keyed(name, help_text):
        parser = channel_sub.add_parser(name, help=help_text)
        parser.add_argument("--key-file", help="channel key file (0600) from `channel provision`")
        parser.add_argument("--instance", help="adapter instance id; a new instance turns the old one's claims "
                            "uncertain (C4)")
        return parser

    keyed("inbound", "stdin JSONL messages → stdout JSONL results (accepted|duplicate|rejected)")
    status = keyed("event-status", "accepted vs processed for an event this channel delivered (IDs and state "
                   "only), by --event or by this channel's own --source and --external-id")
    status.add_argument("--event")
    status.add_argument("--source", help="with --external-id: find an event this channel fed (#25 P2, audited)")
    status.add_argument("--external-id", dest="external_id")
    reply = keyed("event-reply", "bounded explicitly correlated replies to an event sender")
    reply.add_argument("--event", required=True)
    reply.add_argument("--index", type=int, default=0)
    reply.add_argument("--offset", type=int, default=0)
    reply.add_argument("--cursor")
    keyed("chat-display", "confirm a displayed reply").add_argument("--human", required=True)
    keyed("chat-send", "submit one direct chat").add_argument("--human", required=True)
    history = keyed("chat-history", "opt-in direct history for this home's human")
    history.add_argument("--human", required=True)
    question = keyed("question", "full text of one open question addressed to this home's default_human "
                     "(read-only, audited; #25 answer desk)")
    question.add_argument("--id", required=True)
    keyed("identity", "employee_id and name of this home's employee (read-only; #100 adapter home pin)")
    pending = keyed("pending", "outbox messages routed to this channel and pending on it")
    pending.add_argument("--limit", type=int, default=50)
    pending.add_argument("--to", help="only messages to this address (this and the next two apply before --limit)")
    pending.add_argument("--after", help="only messages created after this ISO 8601 time")
    pending.add_argument("--thread", help="only messages in this thread or without one")
    claim = keyed("claim", "claim a pending message before any external side effect")
    claim.add_argument("--message", required=True)
    keyed("ack", "stdin JSONL outcomes for claimed messages (a delivered question may carry routed_to)")
    keyed("hop", "stdin JSONL hop notices for questions this home asked → Store.question_hop (relay R3 G2)")
    reconcile = keyed("reconcile", "the only exit from uncertain; failed returns the message to pending "
                      "(--final: ends it failed with one notice)")
    reconcile.add_argument("--message", required=True)
    reconcile.add_argument("--outcome", required=True, choices=("delivered", "failed"))
    reconcile.add_argument("--receipt")
    reconcile.add_argument("--note")
    reconcile.add_argument("--by")
    reconcile.add_argument("--routed-to", help="delivered question only: the canonical employee ID it went to (#188)")
    reconcile.add_argument("--final", action="store_true",
                           help="failed only: never deliverable (relay expired/rejected); ends final failed, no "
                           "resend, and the sending employee gets one notice (feature reconcile.final)")
    keyed("uncertain", "this channel's uncertain messages")
    out = keyed("asks-out", "team ask T2: legs to send to the remote members this client routes (--member, "
                "repeatable), and legs to stand down once their ask ended (keeps the --member list; feature team_ask)")
    out.add_argument("--member", action="append", help="employee ID this client routes to another host")
    keyed("ask-leg", "stdin JSONL {project, ask, member, envelope_id} legs sent (or handled: true) -> ask_leg")
    keyed("ask-claim-in", "claim C2b, asker: stdin JSONL {project, ask, member} a remote member's claim on its leg "
          "-> granted (lease_until) | held_by | final (feature ask_leg_claim)")
    keyed("ask-in", "stdin JSONL {project, ask, member, kind answer|pass|failed, body|reason} replies on a leg")
    handled = keyed("leg-handled", "team ask T2, member side: the asker's ask ended; consume this leg's event "
                    "(by --source and --external-id it was fed with) if no session took it yet")
    handled.add_argument("--source")
    handled.add_argument("--external-id", dest="external_id")
    via = keyed("claims-via", "claim C2: the claims coordinator this client names (--employee ID), or --none; kept "
                "in the home (feature request_claim)")
    via.add_argument("--employee")
    via.add_argument("--none", action="store_true")
    keyed("claims-out", "claim C2: held follow-ups waiting for the coordinator ({message_id, k1, k2, at}; no body)")
    keyed("claim-in", "claim C2, coordinator: stdin JSONL {claimant, ref, k1|k2, at} -> granted | held_by")
    keyed("claim-result", "claim C2, member: stdin JSONL {message_id, result granted|held_by|unconfirmed, "
          "held_by?} -> granted | cancelled | released | duplicate")
    # Distribution D2b (Codex B1): owner command, not a contract command; it never opens the home given by --home.
    selftest = channel_sub.add_parser("selftest", help="check a channel key file and this install's channel CLI on a "
                                      "scratch home (version, inbound, pending, claim, ack); no real message")
    selftest.add_argument("--key-file", help="channel key file (0600) from `channel provision`")
    selftest.add_argument("--json", action="store_true")
