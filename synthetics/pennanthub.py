"""Single-writer laptop hub. Only the hub has Slack credentials; no local homes."""
import json
import re
import sqlite3

from . import pennant as p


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
                CREATE TABLE IF NOT EXISTS roots(channel TEXT, root TEXT, employee TEXT NOT NULL,
                                                 PRIMARY KEY(channel, root));
                CREATE TABLE IF NOT EXISTS inbound(item TEXT PRIMARY KEY, employee TEXT NOT NULL, body TEXT);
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
            self.db.execute("INSERT OR IGNORE INTO roots VALUES(?,?,?)", (channel, root, employee))
            if self._owner(channel, root) != owner:
                raise p.PennantError("Conflicting thread owner.")
            self.db.execute("INSERT INTO inbound VALUES(?,?,?)",
                            (item, employee, json.dumps(line, sort_keys=True, ensure_ascii=False)))

    def flush(self):
        """Called separately from Socket Mode drain. Lost responses replay identical puts."""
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
                reply = self.relay(dict(op="put", employee=employee, item=item, body=body))
                if reply.get("state") not in ("pending", "delivered", "rejected"):
                    raise p.PennantError("Unexpected relay put response.")
            with self.db:
                self.db.execute("UPDATE inbound SET body=NULL WHERE item=?", (item,))
