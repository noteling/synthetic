"""One employee laptop, one dedicated channel. No Slack credentials or Store."""
import fcntl
import json
from pathlib import Path
import re
import sys
import time
import uuid

from . import pennant as p
from .pennantrelay import Relay, RelayError, unique


class Connector:
    _contract = p.Pennant._contract
    check_identities = p.Pennant.check_identities

    def __init__(self, config, relay):
        self.config = config
        self.relay = relay
        self.home = config["home"]
        self.employees = [config]
        self.instance = "pennant-" + uuid.uuid4().hex
        self.command = [sys.executable, "-m", "synthetics"]
        self.check_identities()

    def _accept(self, row):
        try:
            line = json.loads(row["body"], object_pairs_hook=unique)
            if not isinstance(line, dict) or set(line) != {
                    "v", "source", "sender", "body", "external_id", "thread", "provider"}:
                return False
            info = line["provider"]
            team = self.config["team_id"]
            channel = info["channel"]
            if (line["v"] != 1 or info["team_id"] != team or line["source"] != "slack:%s:%s" % (team, channel)
                    or row["item"] != line["external_id"] or row["item"] != channel + ":" + info["ts"]
                    or line["thread"] != "slack:%s:%s" % (channel, info.get("thread_ts", info["ts"]))):
                return False
            json.dumps(line, ensure_ascii=False).encode()
        except (ValueError, TypeError, KeyError, RecursionError):
            return False
        result, = self._contract(self.home, "inbound", lines=[line])
        return result["result"] in ("accepted", "duplicate")

    def _settle(self, mid, state):
        if state == "delivered":
            args = ["delivered", "--receipt", "pennant:" + mid]
        elif state == "rejected":
            args = ["failed", "--final"]
        else:
            # Even a missing relay record is not proof that Slack didn't post.
            return
        self._record("reconcile", "--message", mid, "--outcome", *args,
                     "--by", self.instance, "--note", "Pennant relay: " + state)

    def _record(self, *args, **kwargs):
        reply, = self._contract(self.home, *args, **kwargs)
        if reply["result"] == "rejected":
            raise p.PennantError("Channel refused Pennant " + args[0])

    def _send(self, row):
        mid = row["message_id"]
        ack = dict(v=1, message_id=mid, outcome="uncertain")
        if row["kind"] not in p.POST_KINDS:
            ack.update(outcome="failed", retryable=False, detail=dict(reason="unsupported_kind"))
            self._record("ack", lines=[ack])
            return
        payload = dict(to=row["to"], body=row["body"])
        if (row.get("thread") or "").startswith("slack:"):
            payload["thread"] = row["thread"]
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        try:
            state = self.relay(dict(op="put", item=mid, body=body))["state"]
        except RelayError as exc:
            if exc.status in (400, 413):
                self._record("ack", lines=[ack])
                self._settle(mid, "rejected")
                return
            if exc.status in (401, 403, 429):
                ack.update(outcome="failed", retryable=True, detail=dict(reason="relay_refusal"))
            self._record("ack", lines=[ack])
            raise
        self._record("ack", lines=[ack])
        self._settle(mid, state)

    def cycle(self):
        rows = self.relay(dict(op="poll"))["items"]
        if any(row["employee"] != self.config["employee_id"] for row in rows):
            raise p.PennantError("Relay token does not match this employee.")
        for row in rows:
            result = "delivered" if self._accept(row) else "rejected"
            self.relay(dict(op="finish", item=row["item"], result=result))
        for row in self._contract(self.home, "uncertain"):
            mid = row["message_id"]
            self._settle(mid, self.relay(dict(op="status", item=mid))["state"])
        for row in self._contract(self.home, "pending"):
            claim, = self._contract(self.home, "claim", "--message", row["message_id"])
            if claim.get("state") == "claimed" and claim.get("result") != "rejected":
                self._send(claim)


def run(path, *, once=False, interval=5.0):
    if not 1 <= interval <= 3600:
        raise p.PennantError("Connector interval must be 1–3600 seconds.")
    try:
        config = json.loads(Path(path).read_text(), object_pairs_hook=unique)
        if (not isinstance(config, dict) or set(config) != {
                "home", "employee_id", "key_file", "team_id", "relay", "relay_token_file"}
                or not all(isinstance(v, str) and v for v in config.values())
                or not re.fullmatch("T[A-Z0-9]+", config["team_id"])):
            raise ValueError
        for name in ("home", "key_file", "relay_token_file"):
            config[name] = str((Path(path).absolute().parent / config[name]).absolute())
        relay = Relay(config["relay"], config["relay_token_file"], "employee")
    except (OSError, ValueError, RelayError, RecursionError):
        raise p.PennantError("Check connector config and private employee token.") from None
    with open(config["key_file"], "rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise p.PennantError("Another connector owns this channel key.") from None
        app = Connector(config, relay)
        while True:
            delay = interval
            try:
                app.cycle()
            except RelayError as exc:
                if once:
                    raise p.PennantError(str(exc)) from None
                delay = max(interval, exc.delay)
                sys.stderr.write("pennant connector: %s; next cycle in %gs\n" % (exc, delay))
            if once:
                return 0
            time.sleep(delay)
