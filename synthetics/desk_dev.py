"""Desk development mode: a small separate service that needs no code (docs/desk-development.md).

TEMPORARY. To remove it, see the end of docs/desk-development.md.

The person connecting only says who they are, so nothing here is proof of anything:
  - Off by default. It runs only when someone starts this module by hand, on its own port.
  - It is an ordinary channel adapter holding one key, for the channel `desk-dev`. A home that hasn't
    registered that key refuses it, and it takes at most two homes. It never opens a Store.
  - Every message goes out from the sender `desk-dev` with a first line saying what it is. The engine stamps
    the channel that owns the key, so the verified owner mark (desk-owner-v1) can't come from here.
  - It shows only messages sent through it, and replies addressed to `desk-dev`. It never reads a chat, lists
    or answers a question, or approves anything.
"""
import argparse
import hashlib
import hmac
import json
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from . import answer_desk as desk, chat_history, chat_pages, desk_feed
from .store import ChannelError

PORT = 8767
CHANNEL = "desk-dev"
SOURCE = "desk-dev:chat"
WHO = dict(david="David", juniper="Juniper", codex="Codex")
MAX_HOMES = 2
POLL_SECONDS = 3
MAX_BODY = desk.MAX_BODY * 6 + 2048


def label(who):
    return "[Desk, development mode, test only, says it's %s, not verified]" % WHO[who]


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _id(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class Service:
    def __init__(self, key_file, homes, state):
        self.key_file = Path(key_file).expanduser().resolve()
        if self.key_file.stat().st_mode & 0o077:
            raise ValueError("The key file must not be readable by others (chmod 600).")
        homes = [Path(home).resolve(strict=True) for home in homes]
        if not homes or len(homes) > MAX_HOMES or len(set(homes)) != len(homes):
            raise ValueError("Name one or two different homes.")
        self.people = {}
        for home in homes:
            me = desk.contract(home, self.key_file, "identity")
            if me.get("error"):
                raise ValueError("%s refused the %s key: %s" % (home.name, CHANNEL, me["error"].get("code")))
            self.people[me["employee_id"]] = SimpleNamespace(home=home, employee=me["employee_id"], name=me["name"])
        self.state = Path(state).expanduser()
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.state / "messages.json"
        # A damaged file stops the start instead of being overwritten by the next message.
        self.rows = json.loads(self.path.read_text(encoding="utf-8"))["rows"] if self.path.exists() else []
        self.lock = threading.Lock()
        self.polling = {employee: threading.Lock() for employee in self.people}
        self.polled = {}

    # Not a login. It only keeps the chosen name with one app, and a web page can't guess it.
    def cookie(self, who):
        return hmac.new(self.key_file.read_bytes().strip(), ("desk-dev|" + who).encode(), hashlib.sha256).hexdigest()

    def who(self, cookie):
        return next((who for who in WHO if hmac.compare_digest(self.cookie(who).encode(),
                                                               (cookie or "").encode("utf-8", "replace"))), None)

    def keep(self, row):
        """Add one message unless it's already here."""
        with self.lock:
            if all(old["id"] != row["id"] for old in self.rows):
                rows = self.rows + [row]
                desk._write_private(self.path, dict(rows=rows))
                self.rows = rows

    def send(self, employee, who, text, request_id):
        rid, _, _ = chat_history._envelope(employee, who, None, text, request_id)
        thread = "desk-dev:" + who
        result = desk.contract(self.people[employee].home, self.key_file, "inbound", lines=[dict(
            v=1, kind="message", sender=CHANNEL, source=SOURCE, thread=thread,
            external_id="%s:%s" % (thread, rid), body=label(who) + "\n\n" + text)])
        if result.get("result") not in ("accepted", "duplicate"):
            code = (result.get("error") or {}).get("code")
            raise desk.Refused(409 if code == "conflict" else 503, "Not confirmed.")
        row = dict(id=_id(employee, result["event_id"]), employee=employee, who=who, direction="human", text=text,
                   time=_now(), request_id=rid, event=result["event_id"])
        self.keep(row)  # if this fails, the same request again finds the event and lands here once more
        return row["id"]

    def collect(self, employee):
        """Fetch replies addressed to desk-dev. Saved before it's claimed, so a stop in between loses nothing."""
        home = self.people[employee].home
        # contract() returns one line, so take one reply at a time.
        for _ in range(20):
            item = desk.contract(home, self.key_file, "pending", "--limit", "1")
            if item.get("error") or not item.get("message_id") or item.get("to") != CHANNEL:
                return
            events = {row["event"]: row["who"] for row in self.rows if row["employee"] == employee and "event" in row}
            who = events.get(item.get("in_reply_to")) or str(item.get("thread") or "").removeprefix("desk-dev:")
            self.keep(dict(id=_id(employee, item["message_id"]), employee=employee, who=who if who in WHO else None,
                           direction="employee", text=item["body"], time=item["created_at"]))
            claim = desk.contract(home, self.key_file, "claim", "--message", item["message_id"])
            if claim.get("error"):
                return
            desk.contract(home, self.key_file, "ack", lines=[dict(v=1, message_id=item["message_id"],
                                                                 outcome="delivered", receipt="desk-dev")])

    def poll(self, employee):
        """In the background, so opening a chat never waits for it. Only while an app is asking."""
        lock = self.polling[employee]
        if time.monotonic() - self.polled.get(employee, -POLL_SECONDS) < POLL_SECONDS or not lock.acquire(blocking=False):
            return

        def run():
            try:
                self.collect(employee)
            finally:
                self.polled[employee] = time.monotonic()
                lock.release()
        threading.Thread(target=run, daemon=True).start()

    def timeline(self, employee, who):
        """Newest first. A reply that names nobody shows for everyone rather than disappearing."""
        out = []
        for row in self.rows:
            if row["employee"] != employee or row["who"] not in (who, None):
                continue
            mine = row["direction"] == "human"
            item = dict(id=row["id"], direction=row["direction"], time=row["time"], text=row["text"], parent=None,
                        channel="Development mode · says it's %s, not verified" % WHO[who] if mine
                        else "Development mode · test only",
                        kind="message", receipt="accepted" if mine else "delivered")
            if mine:
                item["request_id"] = row["request_id"]
            out.append(item)
        return out[::-1]

    def employees(self, who):
        rows = []
        for employee, person in sorted(self.people.items()):
            replies = (r["id"] for r in self.timeline(employee, who) if r["direction"] == "employee")
            rows.append(dict(id=employee, name=person.name, route="configured", latest_reply_id=next(replies, None),
                             processing=None))
        return rows

    def inbox(self):
        """Status lights only. Questions are never read here, so none can be shown or answered."""
        homes = {person.home.name: person for person in self.people.values()}
        scope = SimpleNamespace(human=CHANNEL, members=homes, homes=lambda: [p.home for p in homes.values()],
                                home=lambda name: homes[name].home if name in homes else None)
        as_of = _now()
        team = desk_feed.team(scope, as_of, set(), live=set())
        for row in team:
            row["questions_state"] = "not_shared"
        return dict(needs_you=[], worth_noticing=[], blockers=[], you_could=[], questions_incomplete=False,
                    team=team, as_of=as_of)


def make_handler(service):
    pages = chat_pages.Pages()

    class Handler(BaseHTTPRequestHandler):
        server_version = "DeskDevelopment/1"
        timeout = 15

        def _send(self, status, data=None, extra=()):
            body = b"" if data is None else json.dumps(data).encode()
            self.send_response(status)
            for name, value in (("Content-Type", "application/json"), ("Content-Length", str(len(body))),
                                ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"), *extra):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _origin(self):
            host = "%s:%d" % (desk.BIND, self.server.server_address[1])
            if self.headers.get("Host") != host:
                raise desk.Refused(403, "Wrong Host.")
            if self.command == "POST" and self.headers.get("Origin") != "http://" + host:
                raise desk.Refused(403, "Cross-origin or missing Origin.")
            if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
                raise desk.Refused(403, "Not same-origin.")

        def _body(self, mime):
            length = self.headers.get("Content-Length") or ""
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != mime:
                raise desk.Refused(400, "Wrong content type.")
            if not re.fullmatch("[0-9]{1,6}", length) or int(length) > MAX_BODY:
                raise desk.Refused(400, "Missing or oversized body.")
            return self.rfile.read(int(length)).decode("utf-8", "replace")

        def _connect(self):
            who = parse_qs(self._body("application/x-www-form-urlencoded")).get("who", [""])[-1]
            if who not in WHO:
                raise desk.Refused(400, "Choose who is connecting.")
            self._send(303, extra=[("Location", "/"), ("Set-Cookie", "%s=%s; HttpOnly; SameSite=Strict; Path=/" % (
                desk.COOKIE, service.cookie(who)))])

        def _chat_send(self, path, employee, who, cookie):
            if self.command == "GET":
                nonce = secrets.token_hex(16)
                return self._send(200, dict(nonce=nonce, token=desk.csrf(cookie, path, nonce)))
            try:
                fields = json.loads(self._body("application/json"))
                if (not isinstance(fields, dict) or set(fields) != {"nonce", "token", "request_id", "thread", "text"}
                        or not all(isinstance(fields[k], str) for k in fields if k != "thread")
                        or fields["thread"] not in (None, "development")):
                    raise ValueError
            except (ValueError, RecursionError):
                raise desk.Refused(400, "Invalid message.") from None
            if (not desk.NONCE.fullmatch(fields["nonce"]) or not fields["token"].isascii()
                    or not hmac.compare_digest(desk.csrf(cookie, path, fields["nonce"]), fields["token"])):
                raise desk.Refused(403, "Bad token.")
            try:
                mid = service.send(employee, who, fields["text"], fields["request_id"])
            except ChannelError as exc:
                raise desk.Refused(400, str(exc)) from None
            self._send(200, dict(thread="development", id=mid, receipt="accepted"))

        def _route(self):
            self._origin()
            split = urlsplit(self.path)
            path, parts = split.path, split.path.strip("/").split("/")
            if self.command == "POST" and path == "/development/connect":
                return self._connect()
            cookie = next((v for k, _, v in (p.strip().partition("=") for p in
                                             (self.headers.get("Cookie") or "").split(";")) if k == desk.COOKIE), None)
            who = service.who(cookie)
            if not who:
                raise desk.Refused(401, "Choose who is connecting.")
            if path == "/api/v1/disconnect" and self.command == "POST":
                return self._send(200, dict(receipt="disconnected"))
            if len(parts) == 5 and parts[:3] == ["api", "v1", "chat"] and parts[3] in service.people and parts[4] == "send":
                return self._chat_send(path, parts[3], who, cookie)
            if self.command != "GET":
                raise desk.Refused(404, "Not in development mode.")
            if path == "/api/v1/inbox":
                return self._send(200, service.inbox())
            if path == "/api/v1/chat/employees":
                for employee in service.people:
                    service.poll(employee)
                rows = service.employees(who)
            elif len(parts) == 5 and parts[:3] == ["api", "v1", "chat"] and parts[3] in service.people and parts[4] == "timeline":
                service.poll(parts[3])
                rows = service.timeline(parts[3], who)
            else:
                raise desk.Refused(404, "Not in development mode.")
            try:
                older = parse_qs(split.query).get("older", [None])[-1]
                self._send(200, pages.page([who], path, rows, older))
            except chat_pages.NotFound:
                raise desk.Refused(404, "Unknown cursor.") from None
            except chat_pages.Restart:
                raise desk.Refused(409, "Refresh history.") from None

        def do_GET(self):
            try:
                self._route()
            except desk.Refused as exc:
                self._send(exc.status, dict(error=str(exc)))
            except Exception as exc:  # noqa: BLE001 - never a traceback in a response
                self._send(500, dict(error=type(exc).__name__))

        do_POST = do_GET

        def log_message(self, fmt, *args):  # never log paths or text
            pass
    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m synthetics.desk_dev", description=(
        "Desk development mode: no code, not verified, test messages only. Off unless you run this."))
    parser.add_argument("--home", action="append", required=True, dest="homes", help="one or two employee homes")
    parser.add_argument("--key-file", required=True, help="the desk-dev channel key (0600)")
    parser.add_argument("--state", required=True, help="folder for the test messages")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)
    desk.refuse_in_session("development mode")
    try:
        service = Service(args.key_file, args.homes, args.state)
    except (OSError, ValueError, KeyError) as exc:
        raise SystemExit("Can't start: %s" % exc)
    server = ThreadingHTTPServer((desk.BIND, args.port), make_handler(service))
    print("Desk development mode on http://%s:%d for %s. Not verified, test only." % (
        desk.BIND, args.port, " and ".join(p.name for p in service.people.values())), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    sys.exit(main())
