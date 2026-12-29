"""Keyed Desk projection. Thread/import history is not an audience boundary."""
import hashlib
import hmac
import json
import re
import os
import stat

from . import desk_policy
from .desk_enrollment import _unique

from .capture import default_human
from .store import ChannelError, timestamp


def _policy(store):
    path = store.home / "desk-chat.json"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError
    policy = json.loads(path.read_text(encoding="utf8"), object_pairs_hook=_unique)
    if not isinstance(policy, dict):
        raise ValueError
    if "enrollment" in policy and (info.st_nlink != 1 or info.st_uid != os.getuid()
                                   or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError
    return policy


def check_registration(store, digest):
    """Only provisioning consults this file. Generic authentication never does."""
    try:
        policy = _policy(store)
    except FileNotFoundError:
        return
    if "enrollment" in policy:
        record = policy["enrollment"]
        if (not isinstance(record, dict) or not isinstance(record.get("digest"), str)
                or not re.fullmatch("[0-9a-f]{64}", record["digest"]) or record["digest"] == digest):
            raise ValueError("Cannot register key with current Desk enrollment.")


def _grant(store, credential, human, employee, binding):
    desk_policy.require_adapter()
    try:
        policy = _policy(store)
        if binding is None:
            if "enrollment" in policy:
                raise ValueError
            channel = store._channel_by_key(credential)
        else:
            generation, member = binding
            digest = store.credential_hash(credential)
            reader = "desk-owner-v1"
            if (member.home != store.home or member.employee != employee or member.digest != digest
                    or policy["enrollment"] != dict(generation=generation, slot=member.slot, digest=digest)
                    or any(c["id"] == reader or c["key_sha256"] == digest for c in store.channel_list())):
                raise ValueError
            channel = dict(id=reader, source_prefixes=["lookout:chat"])
        reader = channel["id"]
        labels = policy["connectors"]
        if (human and human == default_human(store) == policy["human"]
                and employee == policy["employee"] and reader == policy["reader"]
                and isinstance(labels, dict)
                and all(isinstance(label, str) and label.strip() for label in labels.values())):
            return policy, channel
    except ChannelError:
        raise
    except (OSError, KeyError, TypeError, ValueError):
        pass
    raise ChannelError("not_routed", "Direct history not enabled for this audience.")


def _card_answer(store, item, employee, human):
    """What a saved answer from a Desk card shows in the chat: his words and the request, or None if it isn't one.
    The caller has checked who sent it and through which channel."""
    prefix = _answer_id(employee, human, "")
    external, qid = item.get("external_id"), item.get("reply_to")
    if (item.get("source") != "lookout:desk" or item.get("kind") != "message" or not isinstance(qid, str)
            or not isinstance(external, str) or not external.startswith(prefix)):
        return None
    asked = store._find("questions", qid)
    if (asked is None or asked["to"] != human or (asked.get("to_id") or human) != human
            or asked.get("approval_id") is not None or asked.get("click_id") is not None
            or asked.get("answer_event_id") != item["id"]):
        return None
    from . import needs
    from .desk_feed import asks_to_do, question_title
    need = needs.of(store, asked.get("need_id"))  # title and Done as its card had them
    done, text = False, item["body"]
    pressed = _pressed(human)
    if asks_to_do(asked["body"], False, need):
        if text == pressed + NO_NOTE:
            done, text = True, "Done"  # never an empty row in an app that doesn't know `answered`
        elif text.startswith(pressed + NOTE):
            done, text = True, text[len(pressed + NOTE):]
    return dict(text=text, request_id=external[len(prefix):],
                answered=dict(title=question_title(asked["body"], False, need)[1], done=done))


def _visible(store, employee, human, labels, routed, answers=None):
    """answers: the enrolled reader whose card answers to show too, or None."""
    # Audit order establishes causality even for identical timestamps. Never import
    # historical transcripts or infer authorization from thread or provider fields.
    # The query only leaves out rows the checks below would refuse, so most of a
    # home's traffic is never decoded. The checks still decide on their own.
    records = store.db.execute("""
        SELECT a.seq, 1 AS inbound, e.data, e.processed_run FROM audit a JOIN events e ON e.id=a.record_id
          WHERE a.action='event.received' AND json_extract(e.data,'$.sender')=:human
            AND (json_extract(e.data,'$.direct_chat')=1
                 OR :answers IS NOT NULL AND json_extract(e.data,'$.source')='lookout:desk')
        UNION ALL
        SELECT a.seq, 0 AS inbound, m.data, NULL FROM audit a JOIN messages m ON m.id=a.record_id
          WHERE a.action='outbox.queued' AND json_extract(m.data,'$.to')=:human
        ORDER BY 1
    """, {"human": human, "answers": answers})
    for record in records:
        item = json.loads(record["data"])
        if record["inbound"]:
            origin = (item.get("auth") or {}).get("channel")
            if (answers is not None and origin == answers and origin in labels and item["sender"] == human
                    and "direct_chat" not in item):
                answer = _card_answer(store, item, employee, human)
                if answer:
                    yield dict(item, card=answer), origin, labels[origin], "human", "accepted", None
                continue
            if (item.get("direct_chat") is not True or item["sender"] != human
                    or origin not in labels):
                continue
            pending_seq = record["seq"] if record["processed_run"] is None else None
            yield item, origin, labels[origin], "human", "accepted", pending_seq
        else:
            if (item.get("sender") != employee or item.get("to") != human
                    or item.get("kind") not in ("message", "image")
                    or any(item.get(flag) for flag in ("awaiting_claim", "held", "dropped", "cancelled"))):
                continue
            status = store.delivery_summary(item)
            if status == "uncertain":
                status = "pending"
            if not routed:
                status = "unavailable"
            yield item, None, "Outbox", "employee", status, None


def _processing(store, pending):
    """Only unprocessed, visible inbound events, in audit order. No queued run row exists."""
    if not pending:
        return None
    # A failed run leaves its inputs unprocessed. Don't call those queued
    # indefinitely; a retry appears as a newer run. Only one run can be active.
    earliest = next(iter(pending.values()))[0]
    runs = store.db.execute("""
        SELECT r.data FROM audit a JOIN runs r ON r.id=a.record_id
        WHERE a.seq>? AND a.action='run.started' ORDER BY a.seq DESC
    """, (earliest,))
    for row in runs:
        run = json.loads(row["data"])
        captured = pending.keys() & run["event_ids"]
        if captured and run["status"] == "running":
            _, mid = max(pending[event] for event in captured)
            return dict(state="running", started_at=run["started_at"], message_id=mid)
        for event in captured:
            del pending[event]
        if not pending:
            return None
    _, mid = next(reversed(pending.values()))
    return dict(state="queued", started_at=None, message_id=mid)


def chat_history(store, credential, human, *, binding=None, session=None):
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    store._refuse_sealed()
    with store._tx():
        return project(store, credential, human, binding=binding, session=session)


def download(store, credential, human, *, binding, session, handle):
    """Resolve only through the currently authorized timeline, never by digest."""
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    store._refuse_sealed()
    if not isinstance(handle, str) or not re.fullmatch("[0-9a-f]{64}", handle):
        raise ChannelError("unknown_message", "Unavailable attachment.")
    with store._tx():
        return project(store, credential, human, binding=binding, session=session, fetch=handle)


def chat_remove(store, credential, human, request, *, binding, session):
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    store._refuse_sealed()
    if (binding is None or session is None or set(request) != {"employee", "handle"}
            or request["employee"] != store.identity()["id"]
            or not isinstance(request["handle"], str) or not re.fullmatch("[0-9a-f]{64}", request["handle"])):
        raise ChannelError("bad_line", "Invalid removal.")
    with store._tx():
        return project(store, credential, human, binding=binding, session=session,
                       fetch=request["handle"], remove=True)


def _attachment(store, item, image, uploads, token, fetch):
    from . import desk_blob, desk_content, imagefile
    info = item["image"] if image else uploads[item["id"]]
    mime = "image/" + info["type"] if image else info["mime"]
    if fetch is None:
        name = info["name"]
        if not desk_content.safe_name(name):
            name = "attachment." + desk_content.SUFFIX.get(mime, "bin")
        return dict(handle=token, mime=mime, size=info["size"], name=name, sha256=info["sha256"])
    try:
        if image:
            return mime, imagefile.load(store.home, info)
        return mime, desk_blob.read(store.home, info["storage"], info["size"], info["sha256"])
    except (ValueError, OSError):
        raise ChannelError("unknown_message", "Unavailable attachment.") from None


def project(store, credential, human, send=None, display=None, binding=None, *, session=None, fetch=None, remove=False):
    """Caller holds the transaction. Raw anchors never leave the engine."""
    me = store.identity()
    policy, channel = _grant(store, credential, human, me["id"], binding)
    reader = channel["id"]
    labels = policy["connectors"]
    trusted = {c["id"]: labels[c["id"]] for c in store.channel_list() if c["id"] in labels}
    if binding is not None and reader in labels:
        trusted[reader] = labels[reader]
    compose = (policy.get("compose") is True and reader in trusted
               and any("lookout:chat".startswith(p) for p in channel["source_prefixes"]))
    routed = bool(store.routed_by(human))
    key = credential.strip()
    if isinstance(key, str):
        key = key.encode()

    def opaque(*parts):
        data = json.dumps([me["id"], human, *parts]).encode()
        return hmac.new(key, data, hashlib.sha256).hexdigest()

    # The request's title is question content, so it needs the permission to read questions, on both sides,
    # like the cards themselves. A write or a file fetch has no use for these rows.
    answers = (reader if binding is not None and binding[1].owner_questions is True
               and policy.get("owner_questions") is True and send is None and display is None and fetch is None
               else None)
    threads, messages, seen, groups = {}, {}, {}, {}
    order = []
    desk_threads = {}
    roots = {}
    if display is not None and (display["employee"] != me["id"] or not compose):
        raise ChannelError("not_routed", "Display disabled.")
    pending = {}
    latest_reply_id = None
    media = session is not None and binding is not None
    if media:
        from . import desk_stage
        if not isinstance(session, str) or not re.fullmatch("[0-9a-f]{64}", session):
            raise ChannelError("bad_line", "Invalid attachment session.")
        scope = desk_stage.scope(binding, human, session)
        uploads = {r["event"]: r for r in store.db.execute(
            "SELECT * FROM desk_upload WHERE state IN ('bound','removed')")}
    visible = _visible(store, me["id"], human, trusted, routed, answers)
    for item, origin, label, direction, status, pending_seq in visible:
        mid = opaque("row", item["id"])
        order.append(mid)
        if "card" in item:
            # In the timeline only. It starts no conversation and nothing hangs from it, so replies keep
            # the threads and receipts they have without it.
            messages[mid] = [dict(item["card"], id=mid, direction=direction, channel=label, time=item["created_at"],
                                  parent=None, kind="message", receipt=status)]
            continue
        if direction == "employee":
            latest_reply_id = mid
        if pending_seq is not None:
            pending[item["id"]] = pending_seq, mid
        parent = seen.get(item.get("in_reply_to"))
        group = (origin, item.get("thread"))
        # A cross-connector explicit link joins this row, not the connector's
        # whole raw thread. A hidden or forward reference is never emitted.
        if parent:
            tid = parent[0]
        elif origin is None and group[1] in desk_threads:
            # A worker may preserve the thread without setting in_reply_to.
            # Only join threads minted by Desk, never arbitrary connector IDs.
            tid = desk_threads[group[1]]
        elif group[1]:
            tid = groups.setdefault(group, opaque("thread", *group))
        else:
            tid = opaque("root", item["id"])
        desk_thread = item.get("thread") if origin == reader and "desk_request" in item else None
        if desk_thread:
            desk_threads[desk_thread] = tid
            # A continuation of a provider conversation isn't a Desk root.
            if (item.get("source") == "lookout:chat" and not item.get("in_reply_to")
                    and desk_thread == item.get("external_id")):
                roots[desk_thread] = tid
        seen[item["id"]] = tid, mid, desk_thread
        image = item["kind"] == "image"
        row = dict(id=mid, direction=direction, channel=label, time=item["created_at"],
                   parent=parent[1] if parent else None, kind="attachment" if image else "message",
                   text="Attachment not shown" if image else item["body"], receipt=status)
        upload = uploads.get(item["id"]) if media and not image else None
        if upload and upload["state"] == "removed":
            row["text"] = (item["body"] + "\n" if item["body"] else "") + "file removed"
        elif media and (image or upload):
            token = opaque("attachment", scope, item["id"])
            if fetch is None:
                meta = _attachment(store, item, image, uploads, token, fetch)
                row.update(kind="attachment", text=item["body"], attachments=[meta])
            elif hmac.compare_digest(token, fetch):
                if remove:
                    if not (compose and upload and direction == "human" and origin == reader):
                        raise ChannelError("unknown_message", "Unavailable attachment.")
                    desk_stage.remove(store, upload)
                    return {"receipt": "removed"}
                return _attachment(store, item, image, uploads, token, fetch)
        if origin == reader and "desk_request" in item:
            row["request_id"] = item["desk_request"]
        if (compose and direction == "employee" and not image and not item.get("question_id")
                and roots.get(item.get("thread")) == tid
                and not any(state["state"] in ("claimed", "uncertain")
                            for state in (item.get("channel_states") or {}).values())):
            outcome = store.delivery_summary(item)
            if outcome == "pending":
                row.update(display_ack=True, receipt="pending")
            elif outcome == "delivered":
                row["receipt"] = "delivered"
            if display is not None and mid == display["id"] and outcome in ("pending", "delivered"):
                return item, reader
        messages.setdefault(tid, []).append(row)
        thread = threads.pop(tid, dict(id=tid, channel=label, title="Conversation"))
        thread["latest"] = row["time"]
        threads[tid] = thread
    if fetch is not None:
        raise ChannelError("unknown_message", "Unavailable attachment.")
    if display is not None:
        raise ChannelError("unknown_message", "Unknown reply.")
    for rows in messages.values():
        rows.reverse()
    if send is not None:
        employee, target = send
        if employee != me["id"] or not compose:
            raise ChannelError("not_routed", "Compose disabled.")
        if target is None:
            return channel, None
        for raw, (tid, _, desk_thread) in seen.items():
            if target == tid:
                return channel, (raw, desk_thread)  # oldest visible anchor; never pick a moving latest row
        raise ChannelError("unknown_message", "Unknown thread.")
    return dict(timeline=order[::-1], latest_reply_id=latest_reply_id,
                v=1, compose=compose, error=None, employee=me["id"], name=me["name"], human=human,
                processing=_processing(store, pending), route="configured" if routed else "unavailable",
                threads=list(reversed(threads.values())), messages=messages)


def chat_display(store, credential, human, request, *, binding=None):
    """One client delivery, not a read receipt or a general route to the owner."""
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    store._refuse_sealed()
    if (not isinstance(request, dict) or set(request) != {"employee", "id"}
            or not isinstance(request["id"], str) or not re.fullmatch("[0-9a-f]{64}", request["id"])):
        raise ChannelError("bad_line", "Expected one reply ID.")
    with store._tx():
        item, reader = project(store, credential, human, display=request, binding=binding)
        if store.delivery_summary(item) == "pending":
            now = timestamp()
            store._chan_state(item, reader).update(state="delivered", updated_at=now, receipt="desk-display")
            item.setdefault("deliveries", []).append(dict(channel=reader, status="delivered",
                                                          receipt="desk-display", detail={}, at=now))
            store._save("messages", item, "message.delivery_recorded")
        return dict(v=1, error=None, id=request["id"], receipt="delivered")


def _envelope(employee, human, target, text, rid, *, attached=False):
    if (not isinstance(text, str) or (not attached and not text.strip()) or "\0" in text
            or len(text.encode("utf8", "surrogatepass")) > 8192 or re.search(r"[\ud800-\udfff]", text)
            or not isinstance(rid, str)
            or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", rid)):
        raise ChannelError("bad_line", "Invalid chat text or request ID.")
    rid = rid.lower()
    scope = hashlib.sha256(json.dumps([employee, human]).encode()).hexdigest()
    external = "desk:" + scope + ":" + rid
    return rid, external, external if target is None else "desk:" + str(target)


def chat_send(store, credential, human, request, *, binding=None):
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    fields = {"employee", "thread", "text", "request_id"}
    attachment = None
    if (binding is not None and isinstance(request, dict)
            and set(request) == fields | {"attachment_handle", "attachment_session"}):
        attachment = request["attachment_handle"], request["attachment_session"]
    elif not isinstance(request, dict) or set(request) != fields:
        raise ChannelError("bad_line", "Expected one chat request.")
    text, rid = request["text"], request["request_id"]
    employee, target = request["employee"], request["thread"]
    rid, external, thread = _envelope(employee, human, target, text, rid, attached=attachment is not None)
    event = store.feed(human, text, source="lookout:chat", credential=credential,
                       thread=thread, desk_attachment=attachment,
                       external_id=external, direct_chat=True, desk_send=(employee, target, rid, binding))
    # Reproject before returning any handles. If permission changed after commit,
    # caller can retry with the same UUID when access is restored.
    history = chat_history(store, credential, human, binding=binding)
    key = credential.strip()
    data = json.dumps([employee, human, "row", event["id"]]).encode()
    mid = hmac.new(key.encode() if isinstance(key, str) else key, data, hashlib.sha256).hexdigest()
    for tid, rows in history["messages"].items():
        if any(row["id"] == mid for row in rows):
            return dict(v=1, error=None, thread=tid, id=mid, receipt="accepted")
    raise ChannelError("invalid_state", "Receipt unavailable.")


def _answer_id(employee, human, rid):
    scope = hashlib.sha256(json.dumps([employee, human]).encode()).hexdigest()
    return "desk-answer:" + scope + ":" + rid


NO_NOTE, NOTE = " pressed Done, no text", " pressed Done and wrote:\n\n"


def _pressed(human):
    return human[:1].upper() + human[1:]


def _answers_enabled(policy, reader):
    """Answering is its own permission, on top of reading the owner's questions and writing in chat."""
    return (policy.get("owner_answers") is True and policy.get("owner_questions") is True
            and policy.get("compose") is True and reader in policy["connectors"])


def _answer_grant(store, credential, human, employee, binding):
    if binding is None or employee != store.identity()["id"]:
        raise ChannelError("not_routed", "Answering needs enrollment.")
    policy, channel = _grant(store, credential, human, employee, binding)
    if binding[1].owner_questions is not True or not _answers_enabled(policy, channel["id"]):
        raise ChannelError("not_routed", "Answering not enabled.")
    return channel


def chat_answer(store, credential, human, request, *, binding=None):
    """Answer one open question addressed to the owner, and so close it. Never an approval. The same request ID
    and text again returns the first result, also after the question closed."""
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    if (binding is None or not isinstance(request, dict)
            or set(request) != {"employee", "question", "text", "done", "request_id"}
            or type(request["done"]) is not bool or not isinstance(request["text"], str)
            or not isinstance(request["question"], str)
            or not store.QUESTION_FULL_ID.fullmatch(request["question"])):
        raise ChannelError("bad_line", "Expected one answer.")
    employee, qid = request["employee"], request["question"]
    text = request["text"].strip()
    # Only his own words are limited; a press without a note has none.
    rid, _, _ = _envelope(employee, human, None, text or ("-" if request["done"] else ""), request["request_id"])
    if request["done"]:
        _answer_grant(store, credential, human, employee, binding)  # before the body is looked at
        from . import needs
        from .desk_feed import asks_to_do
        asked = store._find("questions", qid)
        if asked is None or not asks_to_do(asked["body"], asked.get("approval_id") is not None,
                                           needs.of(store, asked.get("need_id"))):
            raise ChannelError("bad_line", "This question doesn't ask for something to be done.")
        # Say what happened. A bare "Done" would read as words he wrote, or as a yes.
        text = _pressed(human) + (NOTE + text if text else NO_NOTE)
    store.feed(human, text, source="lookout:desk", credential=credential, reply_to=qid,
               external_id=_answer_id(employee, human, rid), desk_answer=(employee, rid, binding, None))
    return dict(v=1, error=None, question=qid, receipt="answered")


def chat_typing(store, credential, human, request, *, binding=None):
    """Best effort only: no draft content, event, or independent wake."""
    if (store.run_id is not None or binding is None or not isinstance(request, dict)
            or set(request) != {"employee", "typing"} or type(request["typing"]) is not bool):
        raise ChannelError("bad_line", "Expected enrolled typing signal.")
    with store._tx():
        project(store, credential, human, (request["employee"], None), binding=binding)
        if request["typing"]:
            store._desk_activity(human)
    return dict(v=1, error=None, receipt="accepted")
