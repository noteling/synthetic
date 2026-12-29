"""Pennant: the Slack adapter for the channel contract v1.

One Pennant process serves one company: one Slack app, many employee homes. Each employee posts under
their own name and icon (chat.postMessage ``username`` + ``icon_emoji``; Slack scope chat:write.customize).

* outbound: for each configured home, every routed pending message is claimed, then posted with
  chat.postMessage, then acked. ``delivered`` carries receipt ``slack:<channel>:<ts>`` and adds a line to that
  employee's sent log (``<state_dir>/sent/<home>.jsonl``).
* no blind resend: a timeout, a lost answer or a Slack error that "may have succeeded" (internal_error,
  fatal_error) is acked ``uncertain``. Pennant settles an uncertain claim only from its own sent log; anything
  else stays for the operator (``channel reconcile``), and ``pennant status`` counts it.
* rate limit: Slack allows an app about 1 message per second per channel, shared by every employee, so there
  is one gate per Slack channel. HTTP 429 is a retryable failure and holds that channel for Retry-After seconds.
* off switch: ``pennant off`` writes ``<state_dir>/OFF``. While it exists Pennant claims nothing. A dead token
  (invalid_auth, token_revoked, ...) writes OFF too. The switch stops future posts only; it cannot unsend.
* name guard: every display name is ``<name> (<suffix>)`` with a required, non-blank suffix (default
  "Synthetics"), and Pennant refuses to start when a name copies a mapped human or a denied name.

Like Postern, Pennant never imports the Store. It drives ``synthetics --home H channel ...``.
The bot token is read from a 0600 file and never logged.
"""
import datetime
import json
import logging
import os
import re
import socket
import stat
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path

VERSION = 1
DEFAULT_API = "https://slack.com/api"
DEFAULT_SUFFIX = "Synthetics"
DEFAULT_ICON = ":robot_face:"
CHANNEL_GAP = 1.0  # seconds between posts to one Slack channel (chat.postMessage "Rate limiting")
POST_KINDS = ("message", "question")
# chat.postMessage errors whose own description says "It's possible some aspect of the operation succeeded".
MAYBE_POSTED = frozenset({"internal_error", "fatal_error"})
# Errors that mean the token no longer works: turn Pennant off rather than fail message after message.
TOKEN_DEAD = frozenset({"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive"})
# Errors where nothing was posted and a later attempt can work.
RETRYABLE = frozenset({"ratelimited", "service_unavailable", "request_timeout"})
_TOKEN_RE = re.compile(r"(?:xox[a-z]|xapp)-[A-Za-z0-9-]+")
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")


class PennantError(RuntimeError):
    pass


def _scrub(text):
    return _TOKEN_RE.sub("[token]", str(text))


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _fold(text):
    return " ".join(str(text).split()).casefold()


def display_name(name, suffix):
    return "%s (%s)" % (name, suffix)


def load_config(path, *, hub=False):
    path = Path(path).expanduser()
    if hub:
        from .pennantrelay import unique
        config = json.loads(path.read_text(), object_pairs_hook=unique)
    else:
        config = json.loads(path.read_text())
    if not isinstance(config, dict) or config.get("v") != VERSION:
        raise PennantError("Pennant config %s must be a JSON object with \"v\": 1." % path)
    required = ("app_token_file", "relay_token_file", "relay", "access") if hub else ("key_file",)
    for field in required + ("bot_token_file", "state_dir", "employees"):
        if not config.get(field):
            raise PennantError("Pennant config %s is missing %r." % (path, field))
    base = path.parent
    resolve = lambda value: (base / Path(value).expanduser()).resolve()
    if hub:
        # Keep final component unresolved for the O_NOFOLLOW token reader.
        config["relay_token_file"] = base / Path(config["relay_token_file"]).expanduser()
        if config.get("api_base", DEFAULT_API) != DEFAULT_API or "key_file" in config:
            raise PennantError("Hub needs the Slack API and no local channel key.")
    else:
        config["key_file"] = str(resolve(config["key_file"]))
    config["bot_token_file"] = str(resolve(config["bot_token_file"]))
    if config.get("app_token_file"):
        config["app_token_file"] = str(resolve(config["app_token_file"]))
    config["state_dir"] = resolve(config["state_dir"])
    config.setdefault("channel", "pennant")
    config.setdefault("api_base", DEFAULT_API)
    config.setdefault("timeout", 10.0)
    config.setdefault("humans", {})
    config.setdefault("channels", {})
    config.setdefault("deny_names", [])
    if "suffix" not in config:
        config["suffix"] = DEFAULT_SUFFIX
    if not isinstance(config["employees"], list):
        raise PennantError("Pennant config \"employees\" must be a list of {home, employee_id, name}.")
    employees = []
    for entry in config["employees"]:
        if hub and isinstance(entry, dict):
            if "home" in entry or not re.fullmatch("employee-[0-9a-f]{32}", str(entry.get("employee_id"))):
                raise PennantError("Hub needs canonical employee IDs without local homes.")
            entry = dict(entry, home=entry["employee_id"])
        if not isinstance(entry, dict) or not all(entry.get(k) for k in ("home", "employee_id", "name")):
            raise PennantError("Each Pennant employee needs \"home\", \"employee_id\" and \"name\".")
        if not hub:
            entry = dict(entry, home=str(resolve(entry["home"])))
        if entry.get("icon_url") and not entry.get("icon_emoji"):
            pass  # an explicit icon_url is allowed; the default stays icon_emoji so Slack fetches no URL
        elif not entry.get("icon_emoji"):
            entry["icon_emoji"] = DEFAULT_ICON
        employees.append(entry)
    config["employees"] = employees
    check_config(config)
    if hub:
        for entry in employees:
            del entry["home"]
    return config


def check_config(config):
    """Refuse to start on anything that could let a post pass for a person's, or send the token astray."""
    suffix = config.get("suffix")
    if not isinstance(suffix, str) or not suffix.strip():
        raise PennantError("Refusing to start: \"suffix\" must be a non-empty word (default %r). Slack says a "
                           "customized name must never surprise anyone, so every employee name carries it."
                           % DEFAULT_SUFFIX)
    api = urllib.parse.urlsplit(config["api_base"])
    if api.scheme != "https" and not (api.scheme == "http" and api.hostname in _LOCAL_HOSTS):
        raise PennantError("Refusing to start: api_base %r must be https (http only for a local test server)."
                           % config["api_base"])
    taken = set()
    for human_id, human in (config.get("humans") or {}).items():
        taken.add(_fold(human_id))
        if isinstance(human, dict) and human.get("real_name"):
            taken.add(_fold(human["real_name"]))
    taken |= {_fold(name) for name in config.get("deny_names") or []}
    seen = set()
    for entry in config["employees"]:
        shown = display_name(entry["name"], suffix)
        bare = re.sub(r"\([^)]*\)", " ", entry["name"])  # "David Lu (Synthetics)" is still David Lu
        for candidate in (entry["name"], shown, bare):
            if _fold(candidate) in taken:
                raise PennantError("Refusing to start: employee name %r copies a mapped human or a denied name. "
                                   "Give the employee a name of their own." % entry["name"])
        if _fold(shown) in seen:
            raise PennantError("Refusing to start: two employees would post as %r." % shown)
        seen.add(_fold(shown))
    homes = [entry["home"] for entry in config["employees"]]
    if len(set(homes)) != len(homes):
        raise PennantError("Refusing to start: a home is listed twice under \"employees\".")
    ids = [entry["employee_id"] for entry in config["employees"]]
    if len(set(ids)) != len(ids) or len({Path(home).name for home in homes}) != len(homes):
        raise PennantError("Pennant needs distinct employee IDs and distinct home basenames.")
    humans, channels = config["humans"], config["channels"]
    users = [h.get("slack_user") for h in humans.values()]
    if (len(set(users)) != len(users) or set(humans).intersection(channels)
            or len(set(channels.values())) != len(channels)):
        raise PennantError("Ambiguous Pennant user, channel or address mapping.")
    if config.get("app_token_file"):
        if not config.get("team_id") or not all(isinstance(u, str) and u for u in users):
            raise PennantError("Socket Mode requires team_id and slack_user for every mapped human.")
    for name, default in config.get("channel_defaults", {}).items():
        if name not in channels or default not in ids:
            raise PennantError("Unknown channel or employee in channel_defaults.")
    for human in humans.values():
        if "default_employee" in human and human["default_employee"] not in ids:
            raise PennantError("Unknown default_employee in humans.")

    if "access" in config:
        access = config["access"]
        if not isinstance(access, dict) or set(access) != set(ids):
            raise PennantError("access must list exactly the configured employee IDs.")
        if (any(not isinstance(u, str) or not re.fullmatch(r"[UW][A-Z0-9]+", u) for u in users)
                or any(not isinstance(c, str) or not re.fullmatch(r"[CG][A-Z0-9]+", c)
                       for c in channels.values())):
            raise PennantError("With access, use Slack member IDs U/W and channel IDs C/G.")
        known = set(humans) | set(channels)
        for addresses in access.values():
            if (not isinstance(addresses, list)
                    or any(not isinstance(a, str) or a not in known for a in addresses)
                    or len(set(addresses)) != len(addresses)):
                raise PennantError("Each access list must contain distinct known addresses.")
        for name, human in humans.items():
            if "default_employee" in human and name not in access[human["default_employee"]]:
                raise PennantError("DM default employee lacks access to the sender.")
        for name, default in config.get("channel_defaults", {}).items():
            if name not in access[default]:
                raise PennantError("Channel default employee lacks access to the channel.")


def read_token(path, *, app=False):
    kind, prefix = ("app", "xapp-") if app else ("bot", "xoxb-")
    path = Path(path)
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        raise PennantError("%s token file %s does not exist." % (kind, path))
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise PennantError("Refusing to start: %s token file %s is readable by others (mode %o). Run: chmod 600 %s"
                           % (kind, path, stat.S_IMODE(mode), path))
    token = path.read_text().strip()
    if not token.startswith(prefix):
        raise PennantError("Expected a %s token (%s...) in %s." % (kind, prefix, path))
    return token


class SlackResult:
    """posted / not_posted (retryable or not) / uncertain, from one chat.postMessage call."""

    def __init__(self, status, channel=None, ts=None, error=None, retryable=False, retry_after=None):
        self.status, self.channel, self.ts = status, channel, ts
        self.error, self.retryable, self.retry_after = error, retryable, retry_after


class SlackClient:
    """The two bot Web API calls, over the standard library (slack_sdk is only needed for Socket Mode)."""

    def __init__(self, api_base, token, timeout):
        self.api_base = api_base.rstrip("/")
        self._token = token
        self.timeout = float(timeout)

    def _request(self, method, payload):
        import urllib.request  # Lazy: every command builds the parser, and this loads http.client and ssl.
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(self.api_base + "/" + method, data=data, method="POST", headers={
            "Content-Type": "application/json; charset=utf-8", "Authorization": "Bearer " + self._token})
        return urllib.request.urlopen(request, timeout=self.timeout)

    def auth_test(self):
        try:
            with self._request("auth.test", {}) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (OSError, ValueError) as exc:
            raise PennantError("auth.test failed: %s" % _scrub(exc))
        if not body.get("ok"):
            raise PennantError("auth.test refused the bot token: %s" % _scrub(body.get("error")))
        return body

    def post(self, channel, text, username=None, icon_emoji=None, icon_url=None, thread_ts=None):
        payload = dict(channel=channel, text=text)
        if username:
            payload["username"] = username
        if icon_emoji:
            payload["icon_emoji"] = icon_emoji
        elif icon_url:
            payload["icon_url"] = icon_url
        if thread_ts:
            payload["thread_ts"] = thread_ts
        import urllib.error  # Lazy, as in _request.
        try:
            response = self._request("chat.postMessage", payload)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 429:
                return SlackResult("not_posted", error="http_429", retryable=True,
                                   retry_after=_retry_after(exc.headers.get("Retry-After")))
            if exc.code >= 500:
                return SlackResult("uncertain", error="http_%d" % exc.code)
            return SlackResult("not_posted", error="http_%d" % exc.code)
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ConnectionRefusedError):
                return SlackResult("not_posted", error="connection_refused", retryable=True)
            return SlackResult("uncertain", error=_scrub(exc.reason)[:200])
        except (socket.timeout, OSError) as exc:  # timeout or a connection lost after the request went out
            return SlackResult("uncertain", error=_scrub("%s: %s" % (type(exc).__name__, exc))[:200])
        try:
            with response:
                body = json.loads(response.read().decode("utf-8"))
        except (OSError, ValueError) as exc:
            return SlackResult("uncertain", error=_scrub("answer lost: %s" % exc)[:200])
        if body.get("ok") and body.get("ts"):
            return SlackResult("posted", channel=body.get("channel") or channel, ts=body["ts"])
        error = str(body.get("error") or "unknown_error")
        if error in MAYBE_POSTED:
            return SlackResult("uncertain", error=error)
        if error == "ratelimited":
            return SlackResult("not_posted", error=error, retryable=True, retry_after=1.0)
        return SlackResult("not_posted", error=error, retryable=error in RETRYABLE or error in TOKEN_DEAD)


def _retry_after(value):
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError):
        return 1.0


class Pennant:
    def __init__(self, config, command=None, instance=None, client=None, clock=None, sleep=None, check=True):
        self.config = config
        self.command = command or config.get("command") or [sys.executable, "-m", "synthetics"]
        self.instance = instance or "pennant-" + uuid.uuid4().hex[:12]
        self.state = Path(config["state_dir"])
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "sent").mkdir(exist_ok=True)
        self.employees = list(config["employees"])
        self.client = client or SlackClient(config["api_base"], read_token(config["bot_token_file"]),
                                            config["timeout"])
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        self._next = {}  # Slack channel -> earliest monotonic time for the next post
        if check:
            self.check_identities()

    # -- contract plumbing -------------------------------------------------
    def _contract(self, home, name, *args, lines=None, as_instance=True):
        argv = list(self.command) + ["--home", home, "channel", name, "--key-file", self.config["key_file"]]
        # --instance makes this process the channel's live instance: claims of any other instance turn
        # uncertain (contract C4). Read-only callers (identity, `pennant status`) must not pass it.
        if as_instance and name not in ("reconcile", "identity"):
            argv += ["--instance", self.instance]
        argv += list(args)
        stdin = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in lines) if lines is not None else None
        env = {k: v for k, v in os.environ.items() if k != "SYNTHETICS_SESSION_RUN"}
        try:
            out = subprocess.run(argv, input=stdin, capture_output=True, text=True, env=env, timeout=120)
        except subprocess.TimeoutExpired:
            raise PennantError("channel %s on %s timed out after 120 s" % (name, home))
        try:
            rows = [json.loads(text) for text in out.stdout.split("\n") if text.strip()]
        except ValueError as exc:
            raise PennantError("channel %s on %s printed a line that is not JSON: %s" % (name, home, exc))
        if out.returncode != 0:
            error = rows[0].get("error") if rows and isinstance(rows[0], dict) else None
            raise PennantError("channel %s on %s failed (exit %s): %s" % (
                name, home, out.returncode, error or out.stderr.strip()[-400:]))
        return rows

    def check_identities(self):
        """Each configured home must be the employee pennant.json says it is (contract §3.3)."""
        for entry in self.employees:
            rows = self._contract(entry["home"], "identity")
            found = rows[0].get("employee_id") if rows else None
            if found != entry["employee_id"]:
                raise PennantError("Refusing to start: home %s is %s, but pennant.json says %s." % (
                    entry["home"], found, entry["employee_id"]))

    # -- off switch ----------------------------------------------------------
    def off_reason(self):
        return off_state(self.state)

    def turn_off(self, reason, by="pennant"):
        set_off(self.state, reason, by)

    # -- logs ------------------------------------------------------------------
    def _sent_path(self, entry):
        return self.state / "sent" / (Path(entry["home"]).name + ".jsonl")

    def _sent_ids(self, entry):
        return {row.get("message_id"): row for row in _read_jsonl(self._sent_path(entry))}

    def _unrouted(self, record):
        _append_jsonl(self.state / "unrouted.jsonl", dict(record, at=_now()))

    # -- inbound (serialized with outbound by the run loop) --------------------
    def check_team(self, auth):
        if not auth.get("user_id") or auth.get("team_id") != self.config["team_id"]:
            raise PennantError("auth.test does not match the configured Slack workspace.")

    def connect(self):
        try:
            from slack_sdk import WebClient
            from slack_sdk.socket_mode import SocketModeClient
            from slack_sdk.socket_mode.response import SocketModeResponse
        except ImportError:
            raise PennantError("Socket Mode needs the optional synthetics[slack] package.") from None
        # SDK exceptions/logs can include signed WebSocket URLs and entire events.
        logger = logging.Logger("pennant.socket")
        logger.disabled = True
        token = read_token(self.config["app_token_file"], app=True)
        web = WebClient(base_url=self.config["api_base"].rstrip("/") + "/",
                        timeout=self.config["timeout"], logger=logger)
        client = SocketModeClient(app_token=token, web_client=web, logger=logger, concurrency=1)
        client.socket_mode_request_listeners.append(
            lambda socket, request: self.envelope(socket, request, SocketModeResponse))
        try:
            client.connect()
        except Exception:
            client.close()
            raise PennantError("Socket Mode connection failed; check the app token and network.") from None
        return client

    def envelope(self, socket, request, response):
        # SDK thread: persist before ack. Never wait here for subprocesses or rate limits.
        try:
            if request.type == "events_api" and request.payload.get("team_id") == self.config["team_id"]:
                inbox = self.state / "inbox"
                inbox.mkdir(mode=0o700, exist_ok=True)
                name = "%020d-%s.json" % (time.time_ns(), uuid.uuid4().hex)
                _atomic_write(inbox / name, json.dumps(request.payload).encode())
                fd = os.open(inbox, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            socket.send_socket_mode_response(response(envelope_id=request.envelope_id))
        except Exception as exc:
            sys.stderr.write("pennant: Socket Mode envelope not acknowledged (%s)\n" % type(exc).__name__)

    def drain(self, auth):
        # Main loop only: serialize contract, sent-log lookups and rate gates with outbound.
        for path in sorted((self.state / "inbox").glob("*.json"))[:100]:
            raw = path.read_bytes()
            try:
                self.receive(json.loads(raw), team_id=auth["team_id"], bot_user=auth["user_id"])
            except Exception:
                # An acknowledged event must not wedge every restart. Retain the original
                # for manual recovery; neither exception text nor payload belongs in logs.
                bad = path.parent / "bad"
                bad.mkdir(mode=0o700, exist_ok=True)
                path.rename(bad / path.name)
                self._unrouted(dict(direction="inbound", reason="receive_failed", file=path.name))
            else:
                path.unlink()

    def receive(self, payload, *, team_id, bot_user):
        event = payload.get("event") or {}
        user = event.get("user")
        if (not team_id or payload.get("team_id") != team_id or event.get("type") != "message"
                or event.get("bot_id") or event.get("subtype") or user == bot_user):
            return
        channel, ts = event.get("channel"), event.get("ts")
        text = event.get("text") or ""
        record = dict(direction="inbound", channel=channel, ts=ts, user=user, preview=text[:200])
        if self.off_reason() is not None:
            return self._unrouted(dict(record, reason="pennant_off"))
        if not (user and channel and ts and text.strip()):
            return self._unrouted(dict(record, reason="incomplete_message"))

        dm = channel.startswith("D")
        humans = self.config.get("humans") or {}
        senders = [name for name, human in humans.items() if human.get("slack_user") == user]
        if len(senders) != 1:
            self._unrouted(dict(record, reason="unmapped_sender"))
            if dm and not senders:
                self._notify_once(user, channel)
            return
        sender = senders[0]
        root = event.get("thread_ts") or ts
        owner = self._owner(channel, root) if event.get("thread_ts") else None
        if owner is None:
            if dm:
                default = humans[sender].get("default_employee")
            else:
                defaults = self.config.get("channel_defaults") or {}
                default = next((defaults[name] for name, value in self.config.get("channels", {}).items()
                                if value == channel and name in defaults), None)
            owner = next((e for e in self.employees if e["employee_id"] == default), None)
        if owner is None:
            return self._unrouted(dict(record, reason="no_route"))

        if "access" in self.config:
            allowed = self.config["access"][owner["employee_id"]]
            address = next((name for name, value in self.config["channels"].items() if value == channel), None)
            if sender not in allowed or (not dm and address not in allowed):
                record.pop("preview")
                return self._unrouted(dict(record, reason="address_denied"))

        provider = dict(team_id=team_id, channel=channel, ts=ts, user=user)
        if event.get("thread_ts"):
            provider["thread_ts"] = root
        line = dict(v=VERSION, sender=sender, body=text, provider=provider,
                    source="slack:%s:%s" % (team_id, channel), external_id=channel + ":" + ts,
                    thread="slack:%s:%s" % (channel, root))
        return self._inbound(owner, line, record)

    def _inbound(self, owner, line, record):
        user, channel = record["user"], record["channel"]
        root = line["provider"].get("thread_ts") or record["ts"]
        if channel.startswith("D"):
            _append_jsonl(self.state / "dm.jsonl", dict(user=user, channel=channel, root=root))
        try:
            rows = self._contract(owner["home"], "inbound", lines=[line])
        except PennantError:
            return self._unrouted(dict(record, reason="contract_error"))
        if len(rows) != 1 or rows[0].get("result") not in ("accepted", "duplicate"):
            self._unrouted(dict(record, reason="contract_rejected"))

    def _owner(self, channel, root):
        for entry in self.employees:
            if any(row.get("channel") == channel and row.get("ts") == root
                   for row in _read_jsonl(self._sent_path(entry))):
                return entry
        return None

    def _notify_once(self, user, channel):
        path = self.state / "autoreplied.jsonl"
        if any(row.get("user") == user for row in _read_jsonl(path)):
            return
        self._gate(channel)
        if self.off_reason() is not None:
            return
        # Reserve before posting: a crash or uncertain response must not cause a second notice.
        _append_jsonl(path, dict(user=user, channel=channel, at=_now()))
        result = self.client.post(channel, "This app isn't set up for you yet; ask your Slack admin.")
        self._next[channel] = self.clock() + (result.retry_after or CHANNEL_GAP)
        if result.error in TOKEN_DEAD:
            self.turn_off("slack refused the bot token: %s" % result.error)

    def _reply_target(self, to, thread):
        target = self._target(to)
        if target and isinstance(thread, str) and thread.startswith("slack:D"):
            # A user address maps to U…, not D…. Never trust an employee-supplied
            # thread to redirect a private message to another conversation.
            for row in reversed(_read_jsonl(self.state / "dm.jsonl")):
                if row["user"] == target and _thread_ts(thread, row["channel"]) == row["root"]:
                    return row["channel"], row["root"]
        return target, _thread_ts(thread, target)

    # -- outbound --------------------------------------------------------------
    def _target(self, to):
        human = (self.config.get("humans") or {}).get(to)
        if isinstance(human, dict) and human.get("slack_user"):
            return human["slack_user"]
        channel = (self.config.get("channels") or {}).get(to)
        return channel or None

    def _ack(self, home, message_id, outcome, receipt=None, retryable=False, detail=None):
        line = dict(v=VERSION, message_id=message_id, outcome=outcome, retryable=retryable, detail=detail or {})
        if receipt:
            line["receipt"] = receipt
        self._contract(home, "ack", lines=[line])

    def _gate(self, channel):
        wait = self._next.get(channel, 0.0) - self.clock()
        if wait > 0:
            self.sleep(wait)

    def deliver(self, entry):
        home = entry["home"]
        report = []
        if self.off_reason() is not None:
            return report
        for row in self._contract(home, "pending"):
            if self.off_reason() is not None:
                break
            message_id = row["message_id"]
            claimed = self._contract(home, "claim", "--message", message_id)
            if not claimed or claimed[0].get("result") == "rejected":
                continue  # another instance holds it, or it is no longer pending
            claimed = claimed[0]
            report.append(dict(home=Path(home).name, message_id=message_id,
                               outcome=self._send(entry, home, claimed)))
        return report

    def _send(self, entry, home, row):
        message_id = row["message_id"]
        if row.get("kind", "message") not in POST_KINDS:
            self._ack(home, message_id, "failed", detail=dict(reason="unsupported_kind", kind=row.get("kind")))
            return "failed"
        if "access" in self.config and row.get("to") not in self.config["access"][entry["employee_id"]]:
            self._ack(home, message_id, "failed", detail=dict(reason="address_denied"))
            self._unrouted(dict(direction="outbound", home=Path(home).name, message_id=message_id,
                                to=row.get("to"), reason="address_denied"))
            return "failed"
        target, thread_ts = self._reply_target(row.get("to"), row.get("thread"))
        if target is None:
            self._ack(home, message_id, "failed", detail=dict(reason="unmapped_address", to=row.get("to")))
            self._unrouted(dict(direction="outbound", home=Path(home).name, message_id=message_id,
                                to=row.get("to"), reason="unmapped_address"))
            return "failed"
        if self.off_reason() is not None:  # turned off between the claim and the call: nothing was posted
            self._ack(home, message_id, "failed", retryable=True, detail=dict(reason="pennant_off"))
            return "failed"
        # Slack accepts U… for a top-level DM but D… for replies in that same DM.
        rate_key = self._target(row.get("to"))
        self._gate(rate_key)
        if self.off_reason() is not None:
            self._ack(home, message_id, "failed", retryable=True, detail=dict(reason="pennant_off"))
            return "failed"
        result = self.client.post(target, row.get("body") or "", display_name(entry["name"], self.config["suffix"]),
                                  icon_emoji=entry.get("icon_emoji"), icon_url=entry.get("icon_url"),
                                  thread_ts=thread_ts)
        self._next[rate_key] = self.clock() + (result.retry_after or CHANNEL_GAP)
        if result.status == "posted":
            receipt = "slack:%s:%s" % (result.channel, result.ts)
            _append_jsonl(self._sent_path(entry), dict(message_id=message_id, to=row.get("to"),
                                                       channel=result.channel, ts=result.ts, receipt=receipt,
                                                       at=_now()))
            self._ack(home, message_id, "delivered", receipt=receipt)
            return "delivered"
        if result.status == "uncertain":
            self._ack(home, message_id, "uncertain", detail=dict(error=result.error))
            return "uncertain"
        if result.error in TOKEN_DEAD:
            self.turn_off("slack refused the bot token: %s" % result.error)
        self._ack(home, message_id, "failed", retryable=result.retryable, detail=dict(error=result.error))
        return "failed"

    def reconcile(self, entry):
        """Settle an uncertain claim only when this Pennant's sent log proves the post (c1 a); never guess."""
        home, settled = entry["home"], []
        sent = None
        for row in self._contract(home, "uncertain"):
            if sent is None:
                sent = self._sent_ids(entry)
            message_id = row["message_id"]
            record = sent.get(message_id)
            if record and record.get("receipt"):
                self._contract(home, "reconcile", "--message", message_id, "--outcome", "delivered",
                               "--receipt", record["receipt"], "--note", "pennant: in the sent log",
                               "--by", self.instance)
                settled.append(message_id)
        return settled

    def cycle(self):
        report = dict(delivered=[], failed=[], uncertain=[], reconciled=[], errors=[], off=self.off_reason())
        for entry in self.employees:
            name = Path(entry["home"]).name
            try:
                report["reconciled"] += [dict(home=name, message_id=m) for m in self.reconcile(entry)]
            except Exception as exc:  # noqa: BLE001 - contain it to this home
                report["errors"].append(dict(stage="reconcile", home=name, error=_describe(exc)))
                continue
            try:
                for item in self.deliver(entry):
                    report[item.pop("outcome")].append(item)
            except Exception as exc:  # noqa: BLE001
                report["errors"].append(dict(stage="deliver", home=name, error=_describe(exc)))
        report["off"] = self.off_reason()
        return report

    def status(self):
        homes, uncertain = [], 0
        for entry in self.employees:
            row = dict(home=Path(entry["home"]).name, employee_id=entry["employee_id"],
                       name=display_name(entry["name"], self.config["suffix"]),
                       sent=len(_read_jsonl(self._sent_path(entry))))
            try:
                row["uncertain"] = len(self._contract(entry["home"], "uncertain", as_instance=False))
                uncertain += row["uncertain"]
            except PennantError as exc:
                row["uncertain"], row["error"] = None, _describe(exc)
            homes.append(row)
        return dict(off=self.off_reason(), uncertain=uncertain,
                    unrouted=len(_read_jsonl(self.state / "unrouted.jsonl")), homes=homes)


def _thread_ts(thread, channel):
    """A reply thread Pennant knows is ``slack:<channel>:<ts>``; anything else posts at top level."""
    if isinstance(thread, str) and thread.startswith("slack:"):
        parts = thread.split(":")
        if len(parts) == 3 and parts[1] == channel and parts[2]:
            return parts[2]
    return None


def off_state(state_dir):
    path = Path(state_dir) / "OFF"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text()).get("reason") or "off"
    except (ValueError, AttributeError, OSError):
        return "off"


def set_off(state_dir, reason, by):
    state = Path(state_dir)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    _atomic_write(state / "OFF", (json.dumps(dict(reason=reason, by=by, at=_now()), sort_keys=True) + "\n").encode())


def _read_jsonl(path):
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        return []
    rows = []
    for line in text.split("\n"):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def _append_jsonl(path, record):
    path = Path(path)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _describe(exc):
    text = str(exc) if isinstance(exc, PennantError) else "%s: %s" % (type(exc).__name__, exc)
    return _scrub(text)[-400:]


def _atomic_write(path, data):
    path = Path(path)
    tmp = path.with_name(".%s.%s.tmp" % (path.name, uuid.uuid4().hex[:8]))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        remaining = memoryview(data)
        while remaining:
            remaining = remaining[os.write(fd, remaining):]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def run(config_path, once=False, interval=5.0, out=None):
    out = out or sys.stdout
    config = load_config(config_path)
    pennant = Pennant(config)
    auth = pennant.client.auth_test()
    socket_client = None
    if config.get("app_token_file"):
        pennant.check_team(auth)
        if not once:
            socket_client = pennant.connect()
    try:
        return _loop(pennant, auth, once, interval, out)
    finally:
        if socket_client:
            socket_client.close()


def _loop(pennant, auth, once, interval, out):
    while True:
        report = dict(errors=[])
        try:
            if pennant.config.get("app_token_file"):
                pennant.drain(auth)
            report = pennant.cycle()
            busy = any(report[k] for k in ("delivered", "failed", "uncertain", "reconciled", "errors"))
            if once or busy:
                out.write(json.dumps(dict(report, instance=pennant.instance), sort_keys=True) + "\n")
                out.flush()
            for error in report["errors"]:
                sys.stderr.write("pennant: %s\n" % json.dumps(error, sort_keys=True))
        except Exception as exc:  # noqa: BLE001 - a long-running bridge logs and keeps cycling
            if once:
                raise PennantError(_describe(exc))
            sys.stderr.write("pennant: %s\n" % _describe(exc))
        if once:
            return 1 if report["errors"] else 0
        time.sleep(interval)


def cli(args, out=None):
    """off / on / status / sent. They read pennant.json; only status calls the contract (to count uncertain)."""
    out = out or sys.stdout
    config = load_config(args.config, hub=getattr(args, "hub", False))
    if args.pennant_command == "off":
        set_off(config["state_dir"], args.reason or "turned off by the operator", args.by)
        result = dict(off=off_state(config["state_dir"]))
    elif args.pennant_command == "on":
        path = Path(config["state_dir"]) / "OFF"
        was = off_state(config["state_dir"])
        if path.exists():
            path.unlink()
        result = dict(off=None, was=was)
    elif args.pennant_command == "status":
        result = Pennant(config, check=False, client=_NoClient()).status()
    else:  # sent
        matches = [e for e in config["employees"] if args.employee in (e["employee_id"], e["name"],
                                                                         Path(e["home"]).name)]
        if not matches:
            raise PennantError("No employee %r in %s." % (args.employee, args.config))
        result = _read_jsonl(Path(config["state_dir"]) / "sent" / (Path(matches[0]["home"]).name + ".jsonl"))
    out.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return 0


class _NoClient:
    """status never posts, so it never needs to read the token."""

    def post(self, *args, **kwargs):  # pragma: no cover - never called
        raise PennantError("status does not post")


def add_parser(sub):
    parser = sub.add_parser("pennant", help="Pennant: Slack adapter (employees post under their own name and icon)")
    psub = parser.add_subparsers(dest="pennant_command", required=True)
    run_parser = psub.add_parser("run", help="bridge Slack and configured homes")
    run_parser.add_argument("--config", required=True)
    run_parser.add_argument("--once", action="store_true", help="one cycle, then exit")
    run_parser.add_argument("--interval", type=float, default=5.0)
    hub_parser = psub.add_parser("hub", help="bridge Slack and the Pennant relay from one laptop")
    hub_parser.add_argument("--config", required=True)
    hub_parser.add_argument("--once", action="store_true", help="drain local spool and poll; no socket")
    hub_parser.add_argument("--interval", type=float, default=5.0)
    connector = psub.add_parser("connector", help="bridge one employee home and the Pennant relay")
    connector.add_argument("--config", required=True)
    connector.add_argument("--once", action="store_true")
    connector.add_argument("--interval", type=float, default=5.0)
    off_parser = psub.add_parser("off", help="stop every post now (writes state_dir/OFF); cannot unsend")
    off_parser.add_argument("--config", required=True)
    off_parser.add_argument("--reason")
    off_parser.add_argument("--by", default="operator")
    on_parser = psub.add_parser("on", help="remove the off switch")
    on_parser.add_argument("--config", required=True)
    for switch in (off_parser, on_parser):
        switch.add_argument("--hub", action="store_true", help="use a hub config")
    status_parser = psub.add_parser("status", help="off state and counts of sent, uncertain and unrouted messages")
    status_parser.add_argument("--config", required=True)
    sent_parser = psub.add_parser("sent", help="one employee's sent log")
    sent_parser.add_argument("--config", required=True)
    sent_parser.add_argument("--employee", required=True, help="employee id, name or home directory name")
    return parser
