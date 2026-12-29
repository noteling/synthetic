"""Background read and fill in a separate Chrome with an empty profile, on our own loopback page or on the one real
practice form that the helper knows (docs/deskhand4.md).

    python -m synthetics.deskhand_chrome RUN_FOLDER probe|fill [page=20] [settle=5] [launch=20] [ax=attribute|switch]
                                          [form=plain|password|twice|missing]

RUN_FOLDER holds go.json, the manager's GO. It is for our own page unless it says "site": "httpbin". One GO covers at
most MAX tries. Each try takes and drops the screen lock,
keeps its own result file and starts only when the one before it ended cleanly. No retry inside a try, and nothing here
kills a process; the helper sends its own Chrome at most one SIGTERM (docs/deskhand4.md).
"""
import json
import math
import os
import re
import secrets
import shutil
import stat
import sys
import threading
import time
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path

from . import deskhand as d
from . import deskhand_trial as t

MAX = 5
WINDOW_MAX = 24 * 3600
# The helper stops looking at 90 to 100 s and waits at most about 45 s more: 10 + 10 + 5 for Chrome, 20 for its children.
# One that is stuck ends itself at 165 s (CHROME_LIMIT in Deskhand.swift).
TIMEOUT = 180
SETTINGS = {"page": (20, 5, 40), "settle": (5, 1, 15), "launch": (20, 5, 30)}
AX = ("attribute", "switch")
LABELS = ("Name", "Email", "Phone", "Message", "Send me a copy")
BY_HAND = ["Topic"]  # The helper has no way to choose in a drop-down without opening its menu. A person must.
# What the helper fills on each site, what it leaves to a person, and its word for a filled field. A real page confirms nothing
# by itself, so there a field is only "readBack". The helper has its own copy of all this, and of the address.
SITES = {"ours": dict(labels=LABELS, by_hand=BY_HAND, proof="verified"),
         "httpbin": dict(labels=("Customer name", "Telephone", "E-mail address", "Delivery instructions", "Extra Cheese"),
                         by_hand=["Pizza Size", "Preferred delivery time"], proof="readBack")}
SHA = re.compile("[0-9a-f]{64}")
WORD = re.compile("[A-Za-z_]{1,40}")

PAGE = b"""<!doctype html><html lang="en"><meta charset="utf-8"><title>Deskhand test page</title>
<form id="form" autocomplete="off">
<p><label for="name">Name</label> <input id="name" type="text"></p>
<p><label for="email">Email</label> <input id="email" type="email"></p>
<p><label for="phone">Phone</label> <input id="phone" type="tel"></p>
<p><label for="topic">Topic</label> <select id="topic"><option>Choose one</option><option>Support</option><option>Billing</option></select></p>
<p><label for="copy">Send me a copy</label> <input id="copy" type="checkbox"></p>
<p><label for="message">Message</label> <textarea id="message" rows="3" cols="40"></textarea></p>
<p><button id="send">Send</button></p>
</form>
<p id="name-heard">Name heard: empty</p>
<p id="email-heard">Email heard: empty</p>
<p id="phone-heard">Phone heard: empty</p>
<p id="message-heard">Message heard: empty</p>
<p id="copy-heard">Send me a copy heard: off, input events 0</p>
<p id="rest">Sent: no; changed otherwise: none</p>
<p id="events">Events: none</p>
<script>
const form = document.getElementById("form"), seen = [], others = [];
let sent = "no", copies = 0;
const rest = () => { document.getElementById("rest").textContent = "Sent: " + sent + "; changed otherwise: " + (others.join(" ") || "none"); };
for (const kind of ["focusin", "input", "change"]) form.addEventListener(kind, event => {
  const at = event.target, line = document.getElementById(at.id + "-heard");
  seen.push(at.id + "-" + kind);
  document.getElementById("events").textContent = "Events, page " + document.visibilityState + ": " + seen.slice(0, 12).join(" ");
  if (kind === "focusin") return;
  if (!line) { others.push(at.id); rest(); }
  else if (kind === "input") line.textContent = line.textContent.split(":")[0] + ": " + (at.type === "checkbox" ? (at.checked ? "on" : "off") + ", input events " + ++copies : at.value.replace(/\\n/g, " / ") || "empty");
});
document.getElementById("send").addEventListener("click", () => { sent = "yes"; rest(); });
form.addEventListener("submit", event => { event.preventDefault(); sent = "yes"; rest(); });
</script></html>"""
PHONE = b'<p><label for="phone">Phone</label> <input id="phone" type="tel"></p>\n'
# The other three must be refused with every field untouched.
FORMS = {"plain": PAGE,
         "password": PAGE.replace(PHONE, PHONE + b'<p><label for="secret">Password</label> <input id="secret" type="password"></p>\n'),
         "twice": PAGE.replace(PHONE, PHONE + PHONE.replace(b'"phone"', b'"phone2"')),
         "missing": PAGE.replace(PHONE, b"")}


class Page(t.Fixture):
    @property
    def page(self):
        return self.server.page


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # A browser may drop a spare connection. Never print into the job log.


class Stop(Exception):
    """Nothing was started and no try was used."""


def private(path, mode, kind):
    info = os.lstat(path)
    return kind(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == mode


def load(path):
    if not private(path, 0o600, stat.S_ISREG):
        raise ValueError
    return json.loads(Path(path).read_text())


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def go(folder, now):
    """The approved helper SHA-256 and the site, while the GO's window is open."""
    try:
        value = load(folder / "go.json")
        site = value.pop("site", "ours")
        good = (type(site) is str and site in SITES and set(value) == {"event", "helper", "from", "until"} and
                re.fullmatch("event-[0-9a-f]{32}", value["event"]) and SHA.fullmatch(value["helper"]) and
                number(value["from"]) and number(value["until"]) and
                0 < value["until"] - value["from"] <= WINDOW_MAX)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        good = False
    if not good:
        raise Stop("no_go")
    if not value["from"] <= now <= value["until"] - TIMEOUT:
        raise Stop("outside_window")
    return value["helper"], site


def settings(items):
    out = {name: spec[0] for name, spec in SETTINGS.items()}
    out.update(ax=AX[0], form="plain")
    seen = set()
    for item in items:
        name, _, text = item.partition("=")
        if name in seen:
            raise Stop("bad_settings")
        seen.add(name)
        if (name == "ax" and text in AX) or (name == "form" and text in FORMS):
            out[name] = text
        elif name in SETTINGS and re.fullmatch("[1-9][0-9]?", text) and SETTINGS[name][1] <= int(text) <= SETTINGS[name][2]:
            out[name] = int(text)
        else:
            raise Stop("bad_settings")
    return out


def following(folder, mode, site):
    """The next try's number. Anything unclear about an earlier try ends the kit, and so does one on another site."""
    probed = False
    for n in range(1, MAX + 1):
        path = folder / ("try-%d.json" % n)
        if not os.path.lexists(path):
            if any(os.path.lexists(folder / ("%s-%d%s" % (a, m, b)))
                   for m in range(n, MAX + 1) for a, b in (("try", ".json"), ("profile", ""))):
                raise Stop("kit_ended")
            if mode == "fill" and not probed:
                raise Stop("read_first")
            return n
        try:
            last = load(path)
            again = last["next"] is True and last["try"] == n and last["site"] == site
            probed = probed or (last["mode"] == "probe" and last["ok"] is True)
        except (OSError, ValueError, TypeError, KeyError):
            again = False
        if not again:
            raise Stop("kit_ended")
    raise Stop("no_tries_left")


def told(report, site="ours"):
    """The state of each planned field, or None unless the report gives exactly that."""
    rows, labels, states = report.get("fields"), SITES[site]["labels"], ("untouched", "uncertain", SITES[site]["proof"])
    if (isinstance(rows, list) and len(rows) == len(labels) and
            all(isinstance(row, dict) and set(row) == {"label", "state"} and row["label"] == label and row["state"] in states
                for row, label in zip(rows, labels))):
        return {row["label"]: row["state"] for row in rows}
    return None


def judge(report, mode, site="ours"):
    """(ok, next, reason) from the helper's report. Only a complete, clean report allows another try."""
    code = report.get("exit")
    if report.get("schema") != "chrome3" or report.get("mode") != mode or report.get("site") != site:
        # The helper refused before it could start Chrome, or gave no usable answer.
        why = report.get("reason")
        return False, False, why if isinstance(why, str) and d.REASON.match(why) else "no_answer"
    end, failure = report.get("end"), report.get("failure")
    why = end or failure
    why = why if isinstance(why, str) and WORD.fullmatch(why) else None if why is None else "unknown"
    clean = end is None and report.get("quit") is True
    setter = {"probe": "untouched", "fill": SITES[site]["proof"]}[mode]
    states = told(report, site)
    ok = (type(code) is int and code == 0 and clean and failure is None and report.get("done") is True
          and report.get("bound") is True and report.get("stage") == "complete" and report.get("setter") == setter
          and states is not None and set(states.values()) == {setter})
    if not ok and why is None:
        return False, False, "unclear"
    # A complete fill is the goal: nothing is left to try.
    return ok, clean and not (ok and mode == "fill"), why


def store(path, value, create=False):
    data = json.dumps(value, indent=1, sort_keys=True).encode() + b"\n"
    flags = os.O_WRONLY | os.O_NOFOLLOW | (os.O_CREAT | os.O_EXCL if create else os.O_TRUNC)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def attempt(folder, mode, chosen):
    if mode not in ("probe", "fill"):
        raise Stop("bad_mode")
    chosen = settings(chosen)
    if not folder.is_absolute() or os.path.realpath(folder) != str(folder) or not private(folder, 0o700, stat.S_ISDIR):
        raise Stop("bad_folder")
    go(folder, time.time())
    try:
        lock = d._lock()
    except d.Refused as exc:
        raise Stop(exc.reason)
    with closing(lock):
        helper, site = go(folder, time.time())
        if site != "ours" and chosen["form"] != "plain":
            raise Stop("bad_settings")
        n = following(folder, mode, site)
        placed = t.receipt()
        cfg = dict(helper=t.APP, sha256=helper)
        if placed is None or placed[0] != helper or d.helper_check(cfg) is not None or not t.signed():
            raise Stop("helper_changed")
        if not t.agenda_idle():
            raise Stop("not_idle")
        result = folder / ("try-%d.json" % n)
        row = dict(mode=mode, site=site, ok=False, next=False, reason="unfinished", settings=chosen, started=time.time())
        row["try"] = n
        store(result, row, create=True)  # From here the try is used, whatever happens.
        profile = folder / ("profile-%d" % n)
        os.mkdir(profile, 0o700)
        server, page = None, site   # The helper knows a real site's address. It takes the site's word only.
        try:
            if site == "ours":
                server = Server(("127.0.0.1", 0), Page)
                server.page = FORMS[chosen["form"]]
                server.route = "/deskhand/" + secrets.token_hex(16)
                server.authority = "127.0.0.1:%d" % server.server_port
                page = "http://" + server.authority + server.route
                threading.Thread(target=server.serve_forever, daemon=True).start()
            # Never list other processes' arguments or kill anything on a timeout.
            launch = d.Launcher(t.APP, timeout=TIMEOUT, opener="/usr/bin/open", processes=lambda: ())
            report = launch(["--chrome-try", mode, page, str(profile),
                             str(chosen["page"]), str(chosen["settle"]), str(chosen["launch"]), chosen["ax"]])
        finally:
            if server:
                server.shutdown()
                server.server_close()
        ok, again, why = judge(report, mode, site)
        idle = t.agenda_idle()
        if again or ok:
            # Our Chrome is confirmed gone, so its empty-start profile is ours to delete.
            shutil.rmtree(profile, ignore_errors=True)
            if os.path.lexists(profile):
                again, why = False, why or "profile_left"
        row.update(ok=ok, next=again and n < MAX, reason=why, idle_after=idle, ended=time.time(), report=report)
        store(result, row)
    marks, at = report.get("marks"), report.get("at")
    return {"try": n, "mode": mode, "site": site, "ok": ok, "next": row["next"], "reason": why, "stage": report.get("stage"),
            "setter": report.get("setter"), "fields": told(report, site), "at": at if at in SITES[site]["labels"] else None, "by_hand": SITES[site]["by_hand"], "quit": report.get("quit"), "marks": marks if isinstance(marks, dict) else None,
            "result": str(result)}


def main(argv):
    os.umask(0o077)
    try:
        row = attempt(Path(argv[0]), argv[1], argv[2:])
    except Stop as exc:
        row = dict(ok=False, used=False, reason=str(exc))
    except Exception as exc:
        # A try file without a finished result ends the kit.
        row = dict(ok=False, reason="error", kind=type(exc).__name__)
    print(json.dumps(row), flush=True)
    return 0 if row["ok"] else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
