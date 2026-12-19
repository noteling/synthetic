"""Keyed Desk projection. Thread/import history is not an audience boundary."""
import hashlib
import hmac
import json
import re

from .capture import default_human
from .store import ChannelError, timestamp


def _grant(store, reader, human, employee):
    try:
        policy = json.loads((store.home / "desk-chat.json").read_text(encoding="utf8"))
        labels = policy["connectors"]
        if (human and human == default_human(store) == policy["human"]
                and employee == policy["employee"] and reader == policy["reader"]
                and isinstance(labels, dict)
                and all(isinstance(label, str) and label.strip() for label in labels.values())):
            return policy
    except (OSError, KeyError, TypeError, ValueError):
        pass
    raise ChannelError("not_routed", "Direct history not enabled for this audience.")


def _visible(store, employee, human, labels, routed):
    # Audit order establishes causality even for identical timestamps. Never import
    # historical transcripts or infer authorization from thread or provider fields.
    records = store.db.execute("""
        SELECT a.seq, 1 AS inbound, e.data, e.processed_run FROM audit a JOIN events e ON e.id=a.record_id
          WHERE a.action='event.received'
        UNION ALL
        SELECT a.seq, 0 AS inbound, m.data, NULL FROM audit a JOIN messages m ON m.id=a.record_id
          WHERE a.action='outbox.queued'
        ORDER BY 1
    """)
    for record in records:
        item = json.loads(record["data"])
        if record["inbound"]:
            origin = (item.get("auth") or {}).get("channel")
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


def chat_history(store, credential, human):
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    store._refuse_sealed()
    with store._tx():
        return project(store, credential, human)


def project(store, credential, human, send=None, display=None):
    """Caller holds the transaction. Raw anchors never leave the engine."""
    channel = store._channel_by_key(credential)
    reader = channel["id"]
    me = store.identity()
    policy = _grant(store, reader, human, me["id"])
    labels = policy["connectors"]
    trusted = {c["id"]: labels[c["id"]] for c in store.channel_list() if c["id"] in labels}
    compose = (policy.get("compose") is True and reader in trusted
               and any("lookout:chat".startswith(p) for p in channel["source_prefixes"]))
    routed = bool(store.routed_by(human))
    key = credential.strip()
    if isinstance(key, str):
        key = key.encode()

    def opaque(*parts):
        data = json.dumps([me["id"], human, *parts]).encode()
        return hmac.new(key, data, hashlib.sha256).hexdigest()

    threads, messages, seen, groups = {}, {}, {}, {}
    desk_threads = {}
    roots = {}
    if display is not None and (display["employee"] != me["id"] or not compose):
        raise ChannelError("not_routed", "Display disabled.")
    pending = {}
    latest_reply_id = None
    visible = _visible(store, me["id"], human, trusted, routed)
    for item, origin, label, direction, status, pending_seq in visible:
        mid = opaque("row", item["id"])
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
                return item
        messages.setdefault(tid, []).append(row)
        thread = threads.pop(tid, dict(id=tid, channel=label, title="Conversation"))
        thread["latest"] = row["time"]
        threads[tid] = thread
    if display is not None:
        raise ChannelError("unknown_message", "Unknown reply.")
    for rows in messages.values():
        rows.reverse()
    if send is not None:
        employee, target = send
        if employee != me["id"] or not compose:
            raise ChannelError("not_routed", "Compose disabled.")
        if target is None:
            return None
        for raw, (tid, _, desk_thread) in seen.items():
            if target == tid:
                return raw, desk_thread  # oldest visible anchor; never pick a moving latest row
        raise ChannelError("unknown_message", "Unknown thread.")
    timeline = [mid for _, mid, _ in reversed(seen.values())]
    return dict(timeline=timeline, latest_reply_id=latest_reply_id,
                v=1, compose=compose, error=None, employee=me["id"], name=me["name"], human=human,
                processing=_processing(store, pending), route="configured" if routed else "unavailable",
                threads=list(reversed(threads.values())), messages=messages)


def chat_display(store, credential, human, request):
    """One client delivery, not a read receipt or a general route to the owner."""
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    store._refuse_sealed()
    if (not isinstance(request, dict) or set(request) != {"employee", "id"}
            or not isinstance(request["id"], str) or not re.fullmatch("[0-9a-f]{64}", request["id"])):
        raise ChannelError("bad_line", "Expected one reply ID.")
    with store._tx():
        item = project(store, credential, human, display=request)
        if store.delivery_summary(item) == "pending":
            reader = store._channel_by_key(credential)["id"]
            now = timestamp()
            store._chan_state(item, reader).update(state="delivered", updated_at=now, receipt="desk-display")
            item.setdefault("deliveries", []).append(dict(channel=reader, status="delivered",
                                                          receipt="desk-display", detail={}, at=now))
            store._save("messages", item, "message.delivery_recorded")
        return dict(v=1, error=None, id=request["id"], receipt="delivered")


def chat_send(store, credential, human, request):
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    if not isinstance(request, dict) or set(request) != {"employee", "thread", "text", "request_id"}:
        raise ChannelError("bad_line", "Expected one chat request.")
    text, rid = request["text"], request["request_id"]
    if (not isinstance(text, str) or not text.strip() or "\0" in text
            or len(text.encode("utf8", "surrogatepass")) > 8192 or re.search(r"[\ud800-\udfff]", text)
            or not isinstance(rid, str)
            or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", rid)):
        raise ChannelError("bad_line", "Invalid chat text or request ID.")
    rid = rid.lower()
    employee, target = request["employee"], request["thread"]
    scope = hashlib.sha256(json.dumps([employee, human]).encode()).hexdigest()
    external = "desk:" + scope + ":" + rid
    event = store.feed(human, text, source="lookout:chat", credential=credential,
                       thread=external if target is None else "desk:" + str(target),
                       external_id=external, direct_chat=True, desk_send=(employee, target, rid))
    # Reproject before returning any handles. If permission changed after commit,
    # caller can retry with the same UUID when access is restored.
    history = chat_history(store, credential, human)
    key = credential.strip()
    data = json.dumps([employee, human, "row", event["id"]]).encode()
    mid = hmac.new(key.encode() if isinstance(key, str) else key, data, hashlib.sha256).hexdigest()
    for tid, rows in history["messages"].items():
        if any(row["id"] == mid for row in rows):
            return dict(v=1, error=None, thread=tid, id=mid, receipt="accepted")
    raise ChannelError("invalid_state", "Receipt unavailable.")
