"""One enrolled chat operation per subprocess. No generic channel dispatch."""
import json
import os
import stat
import sys
from pathlib import Path

from . import chat_history, desk_enrollment
from .store import SESSION_ENV, ChannelError, Store, read_credential_file


def execute(data):
    if os.environ.get(SESSION_ENV):
        raise ChannelError("in_session", "Adapter operation only.")
    if set(data) != {"root", "pin", "employee", "human", "action", "request"}:
        raise ValueError
    root = Path(data["root"]).resolve(strict=True)
    enrollment = desk_enrollment.load(root, data["pin"])
    human = data["human"]
    if enrollment is None or enrollment.human != human:
        raise ValueError
    member, = (m for m in enrollment.members if m.employee == data["employee"])
    action, request = data["action"], data["request"]
    submit = {
        "history": chat_history.chat_history,
        "send": chat_history.chat_send,
        "display": chat_history.chat_display,
        "typing": chat_history.chat_typing,
    }[action]
    if action == "history":
        if request is not None:
            raise ValueError
        args = ()
    else:
        if not isinstance(request, dict) or request.get("employee") != member.employee:
            raise ValueError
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
        return submit(store, key, human, *args, binding=(enrollment.generation, member))


if __name__ == "__main__":
    try:
        result = execute(json.load(sys.stdin, object_pairs_hook=desk_enrollment._unique))
    except ChannelError as exc:
        result = dict(error=dict(code=exc.code))
    except (OSError, TypeError, ValueError, KeyError):
        result = dict(error=dict(code="not_routed"))
    print(json.dumps(result))
