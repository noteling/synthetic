"""Background read and fill in a separate Chrome with an empty profile: on our own loopback page, on the one practice
form that the helper knows, or on one https page that the GO names (docs/deskhand4.md).

    python -m synthetics.deskhand_chrome RUN_FOLDER probe|fill [page=20] [settle=5] [launch=20] [ax=attribute|switch]
                                          [form=plain|password|twice|missing] [window=close|keep]

RUN_FOLDER holds go.json, the manager's GO. It is for our own page unless it says "site": "httpbin", or "site": "form"
with "url": the page's exact address ("ours" for our own page). For a form, fields.json beside it says what to fill in:
[{"label": ..., "kind": "line|lines|tick|choose", "text": ...}]. The helper never sees a "choose": the note asks the person
to do it. A probe needs no fields.json and lists what the page has. One GO covers at most MAX tries. Each try takes and drops the screen lock,
keeps its own result file and starts only when the one before it ended cleanly. No retry inside a try, and nothing here
kills a process; the helper sends its own Chrome at most one SIGTERM (docs/deskhand4.md). With window=keep a filled form
stays open for a person, and the helper waits for its end after this program has gone.
"""
import json
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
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
CHROME = "/Applications/Google Chrome.app"      # the only place where the helper looks
HOME = re.compile("/[A-Za-z0-9._/-]{1,230}")    # a run folder that the helper takes. No blanks
SETTINGS = {"page": (20, 5, 40), "settle": (5, 1, 15), "launch": (20, 5, 30)}
AX = ("attribute", "switch")
LABELS = ("Name", "Email", "Phone", "Message", "Send me a copy")
BY_HAND = ["Topic"]  # The helper has no way to choose in a drop-down without opening its menu. A person must.
# What the helper fills on each site, what it leaves to a person, and its word for a filled field. A real page confirms nothing
# by itself, so there a field is only "readBack". The helper has its own copy of all this, and of the address.
SITES = {"ours": dict(labels=LABELS, by_hand=BY_HAND, proof="verified"),
         "httpbin": dict(labels=("Customer name", "Telephone", "E-mail address", "Delivery instructions", "Extra Cheese"),
                         by_hand=["Pizza Size", "Preferred delivery time"], proof="readBack")}
KINDS = ("line", "lines", "tick")
CHOOSE = "choose"       # for a person: the helper can't choose in a drop-down
FORM = "form"           # a page that only the GO and fields.json name
# The helper checks the address, the labels and the texts for itself, and what it refuses ends the kit. So the same rules stand
# here, where a refusal costs nothing. tests/deskhand_plans.json holds both to them.
HTTPS = re.compile(r"https://((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9])/[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*")
# form_prepare's trial page: ours, but served by the trial and not by this worker. Only a GO that says "trial": true may name it.
TRIAL = re.compile(r"http://127\.0\.0\.1:[1-9][0-9]{3,4}/deskhand/[0-9a-f]{32}")
OWN_NET = (".local", ".internal", ".localhost", ".lan", ".arpa")
FIELDS_MAX, LABEL_MAX, TEXT_MAX = 12, 120, 2000
LABEL_SEEN = 240        # how much of a label the helper reports. Longer than one we can fill by, so that nothing it reports is hidden
PLAN_MAX = 64000        # bytes of the fields as we store them. The helper takes 65536 with the address
KEPT = ("Nothing was sent on purpose. The Chrome window belongs to the helper: check it, send it and close it by hand. "
        "What is filled in is lost if the helper stops or the Mac restarts. Lists and file uploads aren't in by_hand: look for "
        "them on the page.")
CLOSED = "Nothing was sent on purpose. The Chrome window is closed and what was filled in is gone."
FRAMES = (" Embedded parts of the page that we didn't read: %d. Parts from other websites, such as maps or captchas, can't load in this "
          "window, so sending may not work here.")
WANTED = " Choose by hand: %s. If a choice isn't in its list, don't pick a similar one and don't send the form: tell the employee."
INCOMPLETE = " Part of the form may be in one of them: compare the page with this list."
HOST = re.compile("[a-z0-9.-]{1,253}")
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
    """The approved helper SHA-256, the site and a form's address, while the GO's window is open."""
    try:
        value = load(folder / "go.json")
        site, url, trial = value.pop("site", "ours"), None, False
        if site == FORM:
            url, trial = value.pop("url"), value.pop("trial", False)
        good = (type(site) is str and (site in SITES or site == FORM and type(url) is str and
                                       (TRIAL.fullmatch(url) if trial is True else trial is False and (url == "ours" or address(url)))) and set(value) == {"event", "helper", "from", "until"} and
                re.fullmatch("event-[0-9a-f]{32}", value["event"]) and SHA.fullmatch(value["helper"]) and
                number(value["from"]) and number(value["until"]) and
                0 < value["until"] - value["from"] <= WINDOW_MAX)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        good = False
    if not good:
        raise Stop("no_go")
    if not value["from"] <= now <= value["until"] - TIMEOUT:
        raise Stop("outside_window")
    return value["helper"], site, url


def address(url):
    found = HTTPS.fullmatch(url)
    return found is not None and len(url) <= 1000 and not found[1].endswith(OWN_NET)


def plain(text, lines=False):
    """No control character, nor one that makes a text read differently from what it is. A new line only where it belongs."""
    return all(unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp") or lines and c == "\n" for c in text)


def label_of(raw):
    """A label as the helper compares it: single blanks, no colon or star at its end."""
    text = " ".join(raw.split())
    for _ in range(2):
        if text.endswith(("*", ":")):
            text = text[:-1].strip()
    return text


def card(text):
    """Whether a text holds what could be a card's number (chromeCard in Deskhand.swift)."""
    def sums(digits):
        return sum(sum(divmod(n * 2, 10)) if i % 2 else n for i, n in enumerate(reversed(digits))) % 10 == 0

    def found(groups):
        for first in range(len(groups)):
            digits = []
            for group in groups[first:]:
                digits = digits + group
                if len(digits) > 19:
                    break
                if len(digits) >= 13 and sums(digits):
                    return True
        return False
    groups, gap = [], 1
    for c in text:
        digit = unicodedata.numeric(c, -1)
        if digit in range(10):
            if gap:
                groups.append([])
            groups[-1].append(int(digit))
            gap = 0
            continue
        gap += 1
        if gap == 1 and (c.isspace() or c in "-.\u2013/"):
            continue
        if found(groups):
            return True
        groups = []
    return found(groups)


def fits(row):
    """Whether the helper takes this field."""
    if not isinstance(row, dict) or set(row) != {"label", "kind", "text"} or not all(type(v) is str and v for v in row.values()):
        return False
    label, kind, text = row["label"], row["kind"], row["text"]
    if kind not in KINDS or len(label) > LABEL_MAX or label_of(label) != label or not plain(label):
        return False
    return text == "on" if kind == "tick" else len(text) <= TEXT_MAX and plain(text, kind == "lines") and not card(text)


def choice(row):
    """Whether this names what a person should choose. Nobody has compared it with the page's list."""
    return (isinstance(row, dict) and row.get("kind") == CHOOSE and fits(dict(row, kind="line")) and
            len(row["text"]) <= LABEL_MAX)


def fields(folder, mode):
    """What to fill in and what a person should choose, as the employee wrote it. A probe without the file only looks."""
    path = folder / "fields.json"
    if mode == "probe" and not os.path.lexists(path):
        return [], []
    try:
        rows = load(path)
        if (isinstance(rows, list) and 0 < len(rows) <= FIELDS_MAX and all(fits(row) or choice(row) for row in rows) and
                len({unicodedata.normalize("NFC", row["label"]) for row in rows}) == len(rows) and
                len(encoded(rows)) <= PLAN_MAX):
            chosen = [row for row in rows if row["kind"] == CHOOSE]
            if len(chosen) < len(rows):   # the helper needs something to fill
                return [row for row in rows if row["kind"] != CHOOSE], chosen
    except (OSError, ValueError, TypeError):
        pass
    raise Stop("bad_fields")


def settings(items):
    out = {name: spec[0] for name, spec in SETTINGS.items()}
    out.update(ax=AX[0], form="plain", window="close")
    seen = set()
    for item in items:
        name, _, text = item.partition("=")
        if name in seen:
            raise Stop("bad_settings")
        seen.add(name)
        if (name == "ax" and text in AX) or (name == "form" and text in FORMS) or (name == "window" and text in ("close", "keep")):
            out[name] = text
        elif name in SETTINGS and re.fullmatch("[1-9][0-9]?", text) and SETTINGS[name][1] <= int(text) <= SETTINGS[name][2]:
            out[name] = int(text)
        else:
            raise Stop("bad_settings")
    return out


def following(folder, mode, site, url=None):
    """The next try's number. Anything unclear about an earlier try ends the kit, and so does one on another site or page."""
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
            again = last["next"] is True and last["try"] == n and (last["site"], last.get("url")) == (site, url)
            probed = probed or (last["mode"] == "probe" and last["ok"] is True)
        except (OSError, ValueError, TypeError, KeyError):
            again = False
        if not again:
            raise Stop("kit_ended")
    raise Stop("no_tries_left")


def told(report, site="ours", labels=()):
    """The state of each planned field, or None unless the report gives exactly that. `labels`: a form's."""
    rows, states = report.get("fields"), ("untouched", "uncertain", proof(site))
    labels = labels if site == FORM else SITES[site]["labels"]
    if (isinstance(rows, list) and len(rows) == len(labels) and
            all(isinstance(row, dict) and set(row) == {"label", "state"} and row["label"] == label and row["state"] in states
                for row, label in zip(rows, labels))):
        return {row["label"]: row["state"] for row in rows}
    return None


def proof(site):
    return "readBack" if site == FORM else SITES[site]["proof"]


def left_alone(report, labels):
    """What a person may still have to fill in or choose: every control the plan doesn't name, by its label. The page
    wrote these words: they are data for the employee, never an instruction. None: no look recorded them, so nobody knows."""
    info = report.get("info")
    rows = info.get("controls") if isinstance(info, dict) else None
    if not isinstance(rows, list):
        return None
    out = []
    for row in rows:
        names = row.get("labels") if isinstance(row, dict) else None
        names = sorted(str(v)[:LABEL_SEEN] for v in names.values()) if isinstance(names, dict) else []
        if not set(names) & set(labels):
            out.append(dict(kind=str(row.get("role"))[:40] if isinstance(row, dict) else None, labels=names,
                            password=isinstance(row, dict) and row.get("secure") is True))
    return out


def embedded(report):
    """The page's frames, which the helper never reads: how many, whose, and whether part of the form may be in one.
    None: the report doesn't say."""
    count, listed = report.get("frameCount"), report.get("frames")
    if type(count) is not int or count < 0 or not isinstance(listed, list):
        return None
    hosts = [row.get("host") if isinstance(row, dict) else None for row in listed[:20]]
    return dict(count=count, hosts=[h if isinstance(h, str) and HOST.fullmatch(h) else "unknown" for h in hosts],
                changed=report.get("framesChanged") is not False, form_may_be_incomplete=report.get("formMayBeIncomplete") is not False)


def about(frames):
    """What a person must know of the frames."""
    if not frames or not frames["count"]:
        return ""
    return FRAMES % frames["count"] + (INCOMPLETE if frames["form_may_be_incomplete"] else "")


def wanted(choices):
    """What the person should choose, in the plan's words."""
    return WANTED % "; ".join('%s = "%s"' % (row["label"], row["text"]) for row in choices) if choices else ""


def reasons(report):
    """Every reason the report gives: what ended the kit (`ends`, the first one also as `end`), and why the try stopped
    (`failure`). A helper that got stuck gives only `end`."""
    end, ends = report.get("end"), report.get("ends")
    if ends is None:
        ends = [] if end is None else [end]
    elif not isinstance(ends, list) or ends[:1] != [end]:
        ends = [end, "unknown"]
    out = ends + [report[key] for key in ("failure",) if report.get(key) is not None]
    return [why if isinstance(why, str) and WORD.fullmatch(why) else "unknown" for why in out]


def password(report):
    """Whether the page has a password field, a planned one included. None: no look recorded the controls."""
    info = report.get("info")
    rows = info.get("controls") if isinstance(info, dict) else None
    return any(isinstance(row, dict) and row.get("secure") is True for row in rows) if isinstance(rows, list) else None


def judge(report, mode, site="ours", labels=(), keep=False):
    """(ok, next, reason) from the helper's report. Only a complete, clean report allows another try."""
    code = report.get("exit")
    if report.get("schema") != "chrome3" or report.get("mode") != mode or report.get("site") != site:
        # The helper refused before it could start Chrome, or gave no usable answer.
        why = report.get("reason")
        return False, False, why if isinstance(why, str) and d.REASON.match(why) else "no_answer"
    end, failure = report.get("end"), report.get("failure")
    why = next(iter(reasons(report)), None)
    kept = keep and mode == "fill" and report.get("kept") is True
    clean = end is None and report.get("ends") is None and report.get("quit") is (not kept)
    setter = {"probe": "untouched", "fill": proof(site)}[mode]
    states = told(report, site, labels)
    ok = (type(code) is int and code == 0 and clean and failure is None and report.get("done") is True
          and report.get("bound") is True and report.get("stage") == "complete" and report.get("setter") == setter
          and states is not None and set(states.values()) <= {setter}
          and (not keep or kept or mode == "probe"))
    if not ok and why is None:
        return False, False, "unclear"
    # A complete fill is the goal: nothing is left to try. A window that a person has isn't followed by another try either.
    return ok, clean and not kept and not (ok and mode == "fill"), why


def encoded(value):
    return json.dumps(value, indent=1, sort_keys=True).encode() + b"\n"


def store(path, value, create=False):
    data = encoded(value)
    flags = os.O_WRONLY | os.O_NOFOLLOW | (os.O_CREAT | os.O_EXCL if create else os.O_TRUNC)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def keeper(args):
    """Start the helper without waiting for its end: its report is the line that says a person has the window. It is started by
    macOS, not by us, so it stays when this program and the session go."""
    folder = tempfile.mkdtemp(prefix="deskhand-")
    out, err = os.path.join(folder, "out.json"), os.path.join(folder, "err.txt")
    try:
        try:
            subprocess.run(["/usr/bin/open", "-n", "-g", "-a", t.APP, "-o", out, "--stderr", err, "--args"] + list(args),
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError):
            return {"exit": -1, "reason": "launch_failed"}
        until = time.monotonic() + TIMEOUT
        while time.monotonic() < until:
            try:
                text = Path(out).read_text(encoding="utf-8")
            except (OSError, ValueError):
                text = ""
            report = d.parse(text)   # half a line is no answer yet
            if report.get("reason") != "no_answer":
                return report
            time.sleep(.25)
        return {"exit": -1, "reason": "timeout"}
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def ready(helper):
    """Raise Stop unless the installed helper is the approved one and can work on this Mac. Chrome isn't started, and nothing
    is on record yet, so whatever is missing here can be put right and the same request works."""
    if not os.path.isdir(CHROME):
        raise Stop("no_chrome")
    cfg = dict(helper=t.APP, sha256=helper)
    why = d.helper_check(cfg)
    if why == "helper_missing":
        raise Stop(why)
    try:
        whole = t.signed()
    except (OSError, ValueError, subprocess.SubprocessError):
        whole = False
    if not whole:
        raise Stop("helper_unsigned")
    if why is not None:
        raise Stop(why)
    # It answers for itself: macOS gives the permission to the app, not to this program.
    report = d.Launcher(t.APP, timeout=30, opener="/usr/bin/open", processes=lambda: ())(["--preflight", "--passive18"])
    if report.get("reason") == "parent_identity":
        raise Stop("helper_moved")
    if report.get("exit") != 0 or type(report.get("accessibility")) is not bool:
        raise Stop("helper_silent")
    if not report["accessibility"]:
        raise Stop("no_accessibility")


def check(helper):
    """The same for a caller that wants to know before it does anything else."""
    try:
        lock = d._lock()
    except d.Refused as exc:
        raise Stop(exc.reason)
    with closing(lock):
        ready(helper)


def attempt(folder, mode, chosen):
    if mode not in ("probe", "fill"):
        raise Stop("bad_mode")
    chosen = settings(chosen)
    if not folder.is_absolute() or os.path.realpath(folder) != str(folder) or not private(folder, 0o700, stat.S_ISDIR):
        raise Stop("bad_folder")
    if not HOME.fullmatch(str(folder)):
        raise Stop("folder_name")
    go(folder, time.time())
    try:
        lock = d._lock()
    except d.Refused as exc:
        raise Stop(exc.reason)
    with closing(lock):
        helper, site, url = go(folder, time.time())
        mine = "ours" in (site, url)
        keep = chosen["window"] == "keep"
        if not mine and chosen["form"] != "plain" or keep and (site != FORM or mode != "fill"):
            raise Stop("bad_settings")
        plan, choices = fields(folder, mode) if site == FORM else ([], [])
        labels = [row["label"] for row in plan]
        n = following(folder, mode, site, url)
        ready(helper)
        if not t.agenda_idle():
            raise Stop("not_idle")
        result = folder / ("try-%d.json" % n)
        row = dict(mode=mode, site=site, ok=False, next=False, reason="unfinished", settings=chosen, started=time.time())
        row["try"] = n
        if site == FORM:
            row["url"] = url
        store(result, row, create=True)  # From here the try is used, whatever happens.
        profile = folder / ("profile-%d" % n)
        os.mkdir(profile, 0o700)
        server, page = None, site   # The helper knows a real site's address. It takes the site's word only.
        try:
            if mine:
                server = Server(("127.0.0.1", 0), Page)
                server.page = FORMS[chosen["form"]]
                server.route = "/deskhand/" + secrets.token_hex(16)
                server.authority = "127.0.0.1:%d" % server.server_port
                page = "http://" + server.authority + server.route
                threading.Thread(target=server.serve_forever, daemon=True).start()
            if site == FORM:
                # A file, not arguments: any program can list those.
                target = folder / ("plan-%d.json" % n)
                store(target, dict(url=page if mine else url, fields=plan), create=True)
                page = str(target)
            # Never list other processes' arguments or kill anything on a timeout.
            launch = keeper if keep else d.Launcher(t.APP, timeout=TIMEOUT, opener="/usr/bin/open", processes=lambda: ())
            report = launch(["--chrome-try", mode, page, str(profile), str(chosen["page"]), str(chosen["settle"]),
                             str(chosen["launch"]), chosen["ax"]] + ["keep"] * keep)
        finally:
            if server:
                server.shutdown()
                server.server_close()
        ok, again, why = judge(report, mode, site, labels, keep)
        every = [why] * (why is not None) + [x for x in reasons(report) if x != why]
        kept = keep and report.get("kept") is True
        idle = t.agenda_idle()
        if (again or ok) and not kept:
            # Our Chrome is confirmed gone, so its empty-start profile is ours to delete.
            shutil.rmtree(profile, ignore_errors=True)
            if os.path.lexists(profile):
                again, why = False, why or "profile_left"
                every.append("profile_left")
        row.update(ok=ok, next=again and n < MAX, reason=why, idle_after=idle, ended=time.time(), report=report)
        store(result, row)
    marks, at = report.get("marks"), report.get("at")
    if site == FORM:
        other, frames = report.get("other"), embedded(report)
        return {"try": n, "mode": mode, "site": site, "url": url, "ok": ok, "next": row["next"], "reason": why, "reasons": every, "stage": report.get("stage"),
                "setter": report.get("setter"), "fields": told(report, site, labels), "at": at if at in labels else None,
                "changed": other[:120] if isinstance(other, str) else None, "by_hand": left_alone(report, labels), "embedded": frames, "password": password(report),
                "window": "open" if kept else "closed" if report.get("quit") is True else "unknown",
                "note": (KEPT + wanted(choices) if kept else CLOSED if report.get("quit") is True else "Nothing was sent on purpose. Whether the Chrome window is still open is unknown.") + about(frames),
                "marks": marks if isinstance(marks, dict) else None, "result": str(result)}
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
