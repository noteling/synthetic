"""Owner group endpoint. One private stdin request; no session material in argv.
Lock order groups -> desk; logout and disable serialize with acceptance.
"""
import hmac
import json
import secrets
import sys

from . import answer_desk as desk, group_gate
from .group_ledger import Conflict, Denied


def handle(root, pin, cookie, path, fields):
    if not pin:
        return 404, None
    with group_gate._gate(root) as state:
        epoch = group_gate._read(state / "groups.json")["epoch"]
    human = desk._principal(root, cookie, manifest=pin)
    if not human:
        return 401, None
    with group_gate.active(root, pin, human, epoch, desk._sha(cookie)) as (ledger, labels):
        with desk._locked(root):
            if desk._principal(root, cookie, manifest=pin) != human:
                return 401, None
            prefix = "/api/v1/chat/groups"
            if fields is None and path == prefix:
                return 200, dict(epoch=epoch, rows=ledger.rooms(labels))
            target, _, action = path.rpartition("/")
            if path != prefix + "/create":
                parent, _, room = target.rpartition("/")
                if parent != prefix or action not in ("send", "timeline"):
                    return 404, None
                ledger._members(room)
                if action == "timeline":
                    if fields is not None:
                        return 404, None
                    return 200, dict(epoch=epoch, rows=ledger.timeline(room))
            binding = path + ":" + epoch
            if fields is None:
                nonce = secrets.token_hex(16)
                return 200, dict(nonce=nonce, token=desk.csrf(cookie, binding, nonce))
            nonce, token = fields.pop("nonce", None), fields.pop("token", None)
            if not (isinstance(nonce, str) and desk.NONCE.fullmatch(nonce)
                    and isinstance(token, str) and token.isascii()
                    and hmac.compare_digest(token, desk.csrf(cookie, binding, nonce))):
                return 403, None
            try:
                result = ledger.create(fields) if action == "create" else ledger.send(room, fields)
            except Conflict:
                return 409, None
            except Denied:
                return 400, None
            return 200, dict(id=result, receipt="accepted")


if __name__ == "__main__":
    try:
        request = json.load(sys.stdin)
        if sys.argv[1:] == ["dispatch"]:
            from . import group_turns
            group_gate.dispatch(**request)
            group_turns.schedule(**request)
            response = 200, None
        else:
            response = handle(**request)
    except Denied:
        response = 404, None
    print(json.dumps(response))
