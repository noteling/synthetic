"""One enrolled chat operation per subprocess. No generic channel dispatch."""
import json
import os
import re
import stat
import sys
from pathlib import Path

from . import desk_policy
from . import chat_history, desk_enrollment, desk_blob, desk_content, desk_stage
from .store import SESSION_ENV, ChannelError, Store, read_credential_file


def _questions(store, key, human, *, binding, session):
    """One authorized snapshot, independent of shared docket freshness. Never return answer material."""
    employee = store.identity()["id"]
    policy, channel = chat_history._grant(store, key, human, employee, binding)
    if binding[1].owner_questions is not True or policy.get("owner_questions") is not True:
        raise ChannelError("not_routed", "Question read not enabled.")
    rows = []
    answers = chat_history._answers_enabled(policy, channel["id"])
    from . import desk_approve
    approvals = desk_approve.enabled(policy, channel["id"])
    with store._tx():
        # Project only addressed open questions. Never load a peer's question,
        # answer history, work, or outbox as a source of owner cards.
        selected = store.db.execute("""
            SELECT id, json_extract(data,'$.body') AS body,
                   json_extract(data,'$.created_at') AS created_at,
                   coalesce(json_extract(data,'$.approval_id'), json_extract(data,'$.click_id')) AS approval_id,
                   json_extract(data,'$.need_id') AS need_id
            FROM questions WHERE json_extract(data,'$.status')='open'
              AND json_extract(data,'$.to')=:owner
              AND coalesce(json_extract(data,'$.to_id'),:owner)=:owner
            ORDER BY rowid
        """, {"owner": human})
        for q in selected:
            if not store.QUESTION_FULL_ID.fullmatch(q["id"]):
                raise ValueError
            from . import desk_feed, needs  # a third of the import time, and only needed here
            approval = q["approval_id"] is not None
            need = needs.of(store, q["need_id"])
            group, title = desk_feed.question_title(q["body"], approval, need)
            request = desk_approve.card(store, store._get("questions", q["id"]), human) if approvals and approval \
                else None
            body = desk_approve.card_body(q["body"]) if request else q["body"]
            rows.append(dict(id=q["id"], title=title, body=body, group=group, created_at=q["created_at"],
                             approval=approval, answer=answers and not approval,
                             do=desk_feed.asks_to_do(q["body"], approval, need),
                             need=need and dict(id=need["id"], kind=need["kind"]), request=request))
            store._audit("channel.question_read", q["id"], dict(channel=channel["id"], result="returned"))
    return dict(employee=employee, human=human, rows=rows)


def _fix(store, key, human, request, *, binding):
    from . import desk_fix  # not needed by a chat call
    return desk_fix.contract(store, key, human, request, binding=binding)


def _approval(store, key, human, request, *, binding):
    from . import desk_approve
    return desk_approve.contract(store, key, human, request, binding=binding)


def _media(store, key, human, binding, session, action, request, payload):
    if action == "download":
        if payload or set(request) != {"handle"}:
            raise ValueError
        return chat_history.download(store, key, human, binding=binding,
                                     session=session, handle=request["handle"])
    if (set(request) != {"upload", "name", "mime"} or not isinstance(request["upload"], str)
            or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", request["upload"])):
        raise ValueError

    def authorize():
        # Enrolled readers have a fixed channel and source prefix (_grant).
        policy, channel = chat_history._grant(store, key, human, store.identity()["id"], binding)
        if policy.get("compose") is not True or channel["id"] not in policy["connectors"]:
            raise ChannelError("not_routed", "Compose not enabled.")

    scope = desk_stage.scope(binding, human, session)
    return desk_stage.stage(store, authorize, scope, request["upload"].lower(),
                            request["name"], request["mime"], payload)


def execute(data, payload=None):
    desk_policy.require_adapter()
    if os.environ.get(SESSION_ENV):
        raise ChannelError("in_session", "Adapter operation only.")
    data = dict(data)
    session = data.pop("scope", None)
    if session is not None and (not isinstance(session, str) or not re.fullmatch("[0-9a-f]{64}", session)):
        raise ValueError
    if set(data) != {"root", "pin", "employee", "human", "action", "request"}:
        raise ValueError
    root = Path(data["root"]).resolve(strict=True)
    enrollment = desk_enrollment.load(root, data["pin"])
    human = data["human"]
    if enrollment is None or enrollment.human != human:
        raise ValueError
    member, = (m for m in enrollment.members if m.employee == data["employee"])
    action, request = data["action"], data["request"]
    kwargs = {}
    if payload is not None:
        if (session is None or action not in ("stage", "download")
                or not isinstance(request, dict) or len(payload) > desk_blob.MAX_BYTES):
            raise ValueError
    else:
        submit = {
            "history": chat_history.chat_history,
            "questions": _questions,
            "send": chat_history.chat_send,
            "answer": chat_history.chat_answer,
            "remove": chat_history.chat_remove,
            "display": chat_history.chat_display,
            "typing": chat_history.chat_typing,
            "fix": _fix,
            "approval": _approval,
        }[action]
        if action in ("history", "questions"):
            if request is not None:
                raise ValueError
            args = ()
            kwargs["session"] = session
        else:
            if not isinstance(request, dict) or request.get("employee") != member.employee:
                raise ValueError
            if action == "remove":
                kwargs["session"] = session
            if "attachment_session" in request:
                raise ValueError
            if action == "send" and "attachment_handle" in request:
                if session is None:
                    raise ValueError
                request = dict(request, attachment_session=session)
            args = (request,)

    path = root / "answer-desk" / member.slot
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError
    key = read_credential_file(path)
    db = (member.home / "state.sqlite3").lstat()
    if (Store.credential_hash(key) != member.digest
            or not stat.S_ISREG(db.st_mode) or db.st_nlink != 1):
        raise ValueError
    with Store(member.home) as store:
        store._refuse_sealed()
        binding = enrollment.generation, member
        if payload is not None:
            return _media(store, key, human, binding, session, action, request, payload)
        return submit(store, key, human, *args, binding=binding, **kwargs)


if __name__ == "__main__":
    body = b""
    try:
        if sys.argv[1:] == ["--media"]:
            # One bounded JSON header and the remaining raw bytes, delimited by EOF.
            header = sys.stdin.buffer.readline(8192)
            if not header.endswith(b"\n"):
                raise ValueError
            data = json.loads(header.decode(), object_pairs_hook=desk_enrollment._unique)
            result = execute(data, sys.stdin.buffer.read(desk_blob.MAX_BYTES + 1))
            if isinstance(result, tuple):
                mime, body = result
                result = dict(mime=mime)
        else:
            result = execute(json.load(sys.stdin, object_pairs_hook=desk_enrollment._unique))
    except ChannelError as exc:
        result = dict(error=dict(code=exc.code))
    except desk_content.Unsupported:
        result = dict(error=dict(code="unsupported"))
    except desk_stage.Conflict:
        result = dict(error=dict(code="upload_conflict"))
    except desk_stage.Quota:
        result = dict(error=dict(code="quota"))
    except (OSError, TypeError, ValueError, KeyError):
        result = dict(error=dict(code="not_routed"))
    sys.stdout.buffer.write(json.dumps(result).encode() + b"\n")
    sys.stdout.buffer.write(body)
