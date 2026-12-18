"""Keyed Desk projection. Thread/import history is not an audience boundary."""
import hashlib
import hmac
import json

from .capture import default_human
from .store import ChannelError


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
        SELECT a.seq, 1 AS inbound, e.data FROM audit a JOIN events e ON e.id=a.record_id
          WHERE a.action='event.received'
        UNION ALL
        SELECT a.seq, 0 AS inbound, m.data FROM audit a JOIN messages m ON m.id=a.record_id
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
            yield item, origin, labels[origin], "human", "accepted"
        else:
            if (item.get("sender") != employee or item.get("to") != human
                    or item.get("kind") not in ("message", "image") or item.get("awaiting_claim")):
                continue
            status = store.delivery_summary(item)
            if status == "uncertain":
                status = "pending"
            if status == "pending" and not routed:
                status = "unavailable"
            yield item, None, "Outbox", "employee", status


def chat_history(store, credential, human):
    if store.run_id is not None:
        raise ChannelError("in_session", "Adapter operation only.")
    store._refuse_sealed()
    with store._tx():
        reader = store._channel_by_key(credential)["id"]
        me = store.identity()
        policy = _grant(store, reader, human, me["id"])
        labels = policy["connectors"]
        trusted = {c["id"]: labels[c["id"]] for c in store.channel_list() if c["id"] in labels}
        routed = bool(store.routed_by(human))
        key = credential.strip()
        if isinstance(key, str):
            key = key.encode()

        def opaque(*parts):
            data = json.dumps([me["id"], human, *parts]).encode()
            return hmac.new(key, data, hashlib.sha256).hexdigest()

        threads, messages, seen, groups = {}, {}, {}, {}
        for item, origin, label, direction, status in _visible(store, me["id"], human, trusted, routed):
            mid = opaque("row", item["id"])
            parent = seen.get(item.get("in_reply_to"))
            group = (origin, item.get("thread"))
            # A cross-connector explicit link joins this row, not the connector's
            # whole raw thread. A hidden or forward reference is never emitted.
            if parent:
                tid = parent[0]
            elif group[1]:
                tid = groups.setdefault(group, opaque("thread", *group))
            else:
                tid = opaque("root", item["id"])
            seen[item["id"]] = tid, mid
            image = item["kind"] == "image"
            row = dict(id=mid, direction=direction, channel=label, time=item["created_at"],
                       parent=parent[1] if parent else None, kind="attachment" if image else "message",
                       text="Attachment not shown" if image else item["body"], receipt=status)
            messages.setdefault(tid, []).append(row)
            thread = threads.pop(tid, dict(id=tid, channel=label, title="Conversation"))
            thread["latest"] = row["time"]
            threads[tid] = thread
        for rows in messages.values():
            rows.reverse()
        return dict(v=1, error=None, employee=me["id"], name=me["name"], human=human,
                    route="configured" if routed else "unavailable",
                    threads=list(reversed(threads.values())), messages=messages)
