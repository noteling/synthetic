"""Single-writer laptop hub. Only the hub has Slack credentials; no local homes."""
import json
import re
import sqlite3

from . import pennant as p
from .pennantrelay import RelayError, unique


class Hub(p.Pennant):
    def __init__(self, config, *, relay, client=None):
        if not config.get("access") or not config.get("team_id"):
            raise p.PennantError("Hub requires explicit access and team_id.")
        entries = config["employees"]
        if not all(re.fullmatch("employee-[0-9a-f]{32}", e["employee_id"]) for e in entries):
            raise p.PennantError("Hub requires canonical employee IDs.")
        # Use synthetic labels only for the shared config validator. Never run a home command.
        p.check_config(dict(config, employees=[dict(e, home=e["employee_id"]) for e in entries]))
        super().__init__(config, client=client, check=False)
        self.relay = relay
        self.db = sqlite3.connect(self.state / "hub.sqlite3")
        try:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS workspace(singleton INTEGER PRIMARY KEY, team TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS backoff(singleton INTEGER PRIMARY KEY, employee TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS roots(channel TEXT, root TEXT, employee TEXT NOT NULL, member TEXT,
                                                 PRIMARY KEY(channel, root));
                CREATE TABLE IF NOT EXISTS outbound(employee TEXT, item TEXT, result TEXT NOT NULL,
                                                    finished INTEGER NOT NULL, PRIMARY KEY(employee,item));
                CREATE TABLE IF NOT EXISTS inbound(item TEXT PRIMARY KEY, employee TEXT NOT NULL, body TEXT);
                CREATE INDEX IF NOT EXISTS inbound_queue ON inbound(employee) WHERE body IS NOT NULL;
            """)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO workspace VALUES(1, ?)", (config["team_id"],))
                if self.db.execute("SELECT team FROM workspace").fetchone()[0] != config["team_id"]:
                    raise p.PennantError("Hub state belongs to a different workspace.")
        except Exception:
            self.close()
            raise

    def close(self):
        self.db.close()

    def _owner(self, channel, root):
        row = self.db.execute("SELECT employee FROM roots WHERE channel=? AND root=?", (channel, root)).fetchone()
        if row:
            for entry in self.employees:
                if entry["employee_id"] == row[0]:
                    return entry
            # Do not let a removed employee's thread fall through to a new default.
            raise p.PennantError("Thread owner no longer configured.")
        return None

    def _inbound(self, owner, line, record):
        channel = record["channel"]
        root = line["provider"].get("thread_ts") or record["ts"]
        employee = owner["employee_id"]
        item = line["external_id"]
        with self.db:
            if self.db.execute("SELECT 1 FROM inbound WHERE item=?", (item,)).fetchone():
                return
            member = line["provider"]["user"] if channel.startswith("D") else None
            self.db.execute("INSERT OR IGNORE INTO roots VALUES(?,?,?,?)", (channel, root, employee, member))
            if self._owner(channel, root) != owner:
                raise p.PennantError("Conflicting thread owner.")
            self.db.execute("INSERT INTO inbound VALUES(?,?,?)",
                            (item, employee, json.dumps(line, sort_keys=True, ensure_ascii=False)))

    def flush(self):
        """Called separately from Socket Mode drain. Lost responses replay identical puts."""
        # A 429 may mean a shared rate limit OR one full mailbox. Respect the
        # delay globally, then rotate the first attempt. Keep each mailbox FIFO.
        cursor = self.db.execute("SELECT employee FROM backoff").fetchone()
        if cursor:
            rows = self.db.execute("""
                SELECT item, employee, body FROM inbound WHERE body IS NOT NULL
                ORDER BY row_number() OVER (PARTITION BY employee ORDER BY rowid),
                         employee <= ?, employee LIMIT 100
            """, cursor).fetchall()
        else:
            rows = self.db.execute("SELECT item, employee, body FROM inbound WHERE body IS NOT NULL "
                                   "ORDER BY rowid LIMIT 100").fetchall()
        for item, employee, body in rows:
            if self.off_reason() is not None:
                return
            line = json.loads(body)
            provider, sender = line["provider"], line["sender"]
            channel = provider["channel"]
            allowed = self.config["access"].get(employee, [])
            if (sender not in allowed or self._target(sender) != provider["user"]
                    or not (channel.startswith("D") or any(self.config["channels"].get(a) == channel
                                                          for a in allowed))):
                self._unrouted(dict(direction="inbound", reason="access_changed", item=item))
            else:
                try:
                    reply = self.relay(dict(op="put", employee=employee, item=item, body=body))
                except RelayError as exc:
                    if exc.status == 429:
                        with self.db:
                            self.db.execute("INSERT OR REPLACE INTO backoff VALUES(1, ?)", (employee,))
                        raise
                    if exc.status not in (400, 409, 413):
                        raise
                    self._unrouted(dict(direction="inbound", reason="relay_%d" % exc.status, item=item))
                else:
                    if reply.get("state") not in ("pending", "delivered", "rejected"):
                        raise p.PennantError("Unexpected relay put response.")
            with self.db:
                self.db.execute("UPDATE inbound SET body=NULL WHERE item=?", (item,))

        if cursor and len(rows) < 100:
            with self.db:
                self.db.execute("DELETE FROM backoff")

    def _destination(self, employee, body):
        """Only the authenticated queue identifies the sender. Never downgrade a reply."""
        entry = next((e for e in self.employees if e["employee_id"] == employee), None)
        if not entry:
            return None
        try:
            row = json.loads(body, object_pairs_hook=unique)
            if not isinstance(row, dict) or set(row) - {"to", "body", "thread"}:
                return None
            to, text, thread = row.get("to"), row.get("body"), row.get("thread")
            if (to not in self.config["access"][employee] or not isinstance(text, str)
                    or not text.strip() or "\0" in text):
                return None
            text.encode("utf8")
            target = self._target(to)
            if thread is None:
                return entry, text, target, target, None
            if not isinstance(thread, str):
                return None
            match = re.fullmatch(r"slack:([DCG][A-Z0-9]+):([0-9]+\.[0-9]+)", thread)
            if not match:
                return None
            channel, root = match.groups()
            binding = self.db.execute("SELECT employee, member FROM roots WHERE channel=? AND root=?",
                                      (channel, root)).fetchone()
            if binding != (employee, target if channel.startswith("D") else None):
                return None
            if not channel.startswith("D") and channel != target:
                return None
            return entry, text, target, channel, root
        except (ValueError, RecursionError):
            return None

    def _post_once(self, destination):
        if destination is None:
            return "rejected"
        entry, text, target, channel, root = destination
        self._gate(target)
        if self.off_reason() is not None:
            return "rejected"
        result = self.client.post(channel, text, p.display_name(entry["name"], self.config["suffix"]),
                                  icon_emoji=entry.get("icon_emoji"), icon_url=entry.get("icon_url"),
                                  thread_ts=root)
        self._next[target] = self.clock() + (result.retry_after or p.CHANNEL_GAP)
        if result.status == "not_posted":
            if result.error in p.TOKEN_DEAD:
                self.turn_off("Slack refused the bot token")
            return "rejected"
        if result.status != "posted" or not result.ts or not result.channel:
            return "uncertain"
        if root is None:
            member = target if target.startswith(("U", "W")) else None
            self.db.execute("INSERT INTO roots VALUES(?,?,?,?)",
                            (result.channel, result.ts, entry["employee_id"], member))
        return "delivered"

    def _finish(self, employee, item, result):
        reply = self.relay(dict(op="finish", employee=employee, item=item, result=result))
        if reply.get("state") != result:
            raise p.PennantError("Unexpected relay finish response.")
        with self.db:
            self.db.execute("UPDATE outbound SET finished=1 WHERE employee=? AND item=?", (employee, item))

    def outbound(self):
        """Persist uncertainty before Slack. Only finish requests can be replayed."""
        pending = self.db.execute("SELECT employee, item, result FROM outbound WHERE finished=0 "
                                  "AND result!='uncertain'").fetchall()
        for args in pending:
            self._finish(*args)
        if self.off_reason() is not None:
            return
        for row in self.relay(dict(op="poll"))["items"]:
            if self.off_reason() is not None:
                return
            employee, item = row["employee"], row["item"]
            permit = self.relay(dict(op="claim", employee=employee, item=item))
            if permit.get("permit") is not True:
                continue
            with self.db:
                inserted = self.db.execute("INSERT OR IGNORE INTO outbound VALUES(?,?,'uncertain',0)",
                                           (employee, item)).rowcount
            if not inserted:
                continue
            with self.db:
                result = self._post_once(self._destination(employee, row["body"]))
                if result == "uncertain":
                    continue
                self.db.execute("UPDATE outbound SET result=? WHERE employee=? AND item=?",
                                (result, employee, item))
            self._finish(employee, item, result)


def run(path, *, once=False, interval=5.0):
    import fcntl
    import sys
    import time
    from contextlib import ExitStack
    from .pennantrelay import Relay

    if not 1 <= interval <= 3600:
        raise p.PennantError("Hub interval must be 1–3600 seconds.")
    config = p.load_config(path, hub=True)
    state = config["state_dir"]
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.stat().st_mode & 0o077:
        raise p.PennantError("Hub needs a private state directory (0700).")
    with ExitStack() as stack:
        lock = stack.enter_context((state / "hub.lock").open("a"))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise p.PennantError("Another hub owns this state directory.") from None
        try:
            relay = Relay(config["relay"], config["relay_token_file"], "hub")
        except RelayError as exc:
            raise p.PennantError(str(exc)) from None
        hub = Hub(config, relay=relay)
        stack.callback(hub.close)
        auth = hub.client.auth_test()
        hub.check_team(auth)
        if not once:
            stack.callback(hub.connect().close)
        while True:
            delay = interval
            try:
                if hub.off_reason() is None:
                    hub.drain(auth)
                    # Poll first: a full inbound queue must not freeze Slack posts.
                    hub.outbound()
                    hub.flush()
            except RelayError as exc:
                if once:
                    raise p.PennantError(str(exc)) from None
                delay = max(interval, exc.delay)
                sys.stderr.write("pennant hub: %s; next cycle in %gs\n" % (exc, delay))
            if once:
                return 0
            time.sleep(delay)
