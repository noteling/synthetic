"""Owner-coordinated Deskhand worker self-test only. No general browser action API."""
import ctypes
import hashlib
import math
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace

from . import deskhand as d

# Protocol codes from v4b refuse/stop and Python Launcher. Never copy arbitrary text.
STOP_CODES = frozenset("""
    timeout launch_failed no_answer bad_arguments no_command not_fixture out_not_allowed
    no_accessibility no_post_event no_screen_recording not_running not_unique_app
    no_focused_window not_frontmost no_page bad_tree no_url fixture_changed press_uncertain
    target_changed event_failed no_host host_changed password_page no_such_field
    not_unique_field role_changed focus_failed focus_moved secure_field value_mismatch
    not_idle display_not_unique capture_failed window_not_unique no_window_number
    not_settable not_empty write_uncertain app_not_allowed bad_fill text_not_allowed
""".split())

FIXTURE_INPUTS = ("url", "window", "web_area", "prior_target", "hardware_idle", "missing_web_area")
FIXTURE_POINTS = {
    "--fixture-click": ("initial", "before_press", "after_press"),
    "--fixture-fill": ("initial", "before_focus", "after_focus", "after_cmd_a", "before_key", "readback"),
}

PAGE = b"""<!doctype html><title>Deskhand</title>
<button onclick="this.remove();const field=document.querySelector('input');field.hidden=false;field.focus()">Reveal sample</button>
<input hidden type="text" aria-label="Sample note" placeholder="Sample note" autocomplete="off">"""


APP = "/Users/david/projects/synthetics/.synthetics/management/screen-guard/deskhand/Deskhand.app"
DR_SHA = "102b7f2bf78ce4102bf69d0f25a03eb7bd523298a6e92f88b07ff2a3d6243ea3"


def receipt():
    """(helper, viewer) SHA-256 from the last completed release, or None. The log is release.py's own record.

    A private, complete receipt for our team identity only. An unfinished release, a shared or replaced
    log, or any unexpected record means None: never fall back to an earlier line.
    """
    folder = os.path.dirname(APP)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        if os.path.realpath(folder) != folder or stat.S_IMODE(os.lstat(folder).st_mode) != 0o700:
            return None
        with os.fdopen(os.open(os.path.join(folder, "release.log"), flags), "rb") as log:
            info = os.fstat(log.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                    or info.st_mode & 0o077):
                return None
            raw = log.read()
        # After the read: release.py removes this only once its record is written.
        if os.path.lexists(os.path.join(folder, "in-progress")) or not raw.endswith(b"\n"):
            return None
        last = json.loads(raw.splitlines()[-1])
        if last["notarized"] != "yes" or hashlib.sha256(last["dr"].encode() + b"\n").hexdigest() != DR_SHA:
            return None
        pair = last["binary"], last["viewer"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return pair if all(type(x) is str and re.fullmatch("[0-9a-f]{64}", x) for x in pair) else None


def child_signed(child):
    app = APP + "/Contents/Helpers/AgendaViewer.app"
    binary = app + "/Contents/MacOS/AgendaViewer"
    if (not child or os.path.realpath(binary) != binary or
            hashlib.sha256(Path(binary).read_bytes()).hexdigest() != child):
        return False
    rule = ('identifier "local.synthetics.deskhand4.viewer" and anchor apple generic and '
            'certificate 1[field.1.2.840.113635.100.6.2.6] exists and '
            'certificate leaf[field.1.2.840.113635.100.6.1.13] exists and '
            'certificate leaf[subject.OU] = "99DTFK53X4"')
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "-R", "=" + rule, app],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   check=True, timeout=10)
    return True


def signed():
    binary = os.path.join(APP, d.BINARY)
    if os.path.realpath(binary) != binary:
        return False
    opts = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                check=True, timeout=10)
    tool = "/usr/bin/codesign"
    lines = subprocess.run([tool, "-dr-", APP], **opts).stdout.splitlines()
    prefix = b"designated => "
    if len(lines) != 2 or not lines[0].startswith(b"Executable=") or not lines[1].startswith(prefix):
        return False
    dr = lines[1][len(prefix):]
    if hashlib.sha256(dr + b"\n").hexdigest() != DR_SHA:
        return False
    subprocess.run([tool, "--verify", "--strict", "-R", "=" + dr.decode("ascii"), APP], **opts)
    return True


def sample():
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    seconds = cg.CGEventSourceSecondsSinceLastEventType
    seconds.argtypes = (ctypes.c_int32, ctypes.c_uint32)
    seconds.restype = ctypes.c_double
    flags = cg.CGEventSourceFlagsState
    flags.argtypes = (ctypes.c_int32,)
    flags.restype = ctypes.c_uint64
    # kCGEventSourceStateHIDSystemState=1, CombinedSessionState=0, AnyInputEvent.
    return seconds(1, 0xffffffff), flags(1), flags(0)


def reading():
    try:
        age, hid, combined = sample()
        if math.isfinite(age):
            return dict(hid_seconds=age, hid=hid, combined=combined)
    except Exception:
        pass
    return None


def quiet(value):
    return value is not None and value["hid_seconds"] >= 60 and not (value["hid"] | value["combined"])


class Fixture(BaseHTTPRequestHandler):
    page = PAGE

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != self.server.route or self.headers.get_all("Host") != [self.server.authority]:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(self.page)


def open_fixture(url):
    subprocess.run(["/usr/bin/open", "-b", "com.apple.Safari", url], check=True, timeout=10,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3)


def run(cfg, root, url, opener):
    """stdout goes to jobrun's exclusive log.txt. Never serialize a helper response."""
    path = str(root / "main.png")

    def idle():
        age = d._idle() or 0
        return math.isfinite(age) and age >= 60

    def invoke(args):
        fill = args[0] == "--fixture-fill"
        if fill:
            diagnostic.update(exit=-1, done=None, field=None, status="unknown")
        try:
            report = d._launch(cfg)(args)
        finally:
            if fill:
                readings["after"] = reading()
        if fill:
            # One field only: no completed prior fields on a stop.
            if report.get("done") == []:
                diagnostic["done"] = []
            if type(report.get("field")) is int and report["field"] == 0:
                diagnostic["field"] = 0
        code, why = report.get("exit"), report.get("reason")
        if type(code) is int and code in (-1, 0, 2, 3, 4, 5, 6):
            diagnostic["exit"] = code
            if code and isinstance(why, str) and why in STOP_CODES:
                diagnostic["reason"] = why
        if fill and "reason" in diagnostic:
            status = report.get("status")
            if ((code == 6 and status in ("write_uncertain", "acted_then_stopped")) or
                    (code in (2, 3, 4, 5) and status == "not_attempted")):
                diagnostic["status"] = status
        if diagnostic.get("reason") == "fixture_changed" and code in (5, 6):
            cause, point = report.get("fixture_input"), report.get("fixture_point")
            if cause in FIXTURE_INPUTS and point in FIXTURE_POINTS.get(args[0], ()):
                diagnostic.update(fixture_input=cause, fixture_point=point)
                index = report.get("key_index")
                if point == "before_key" and type(index) is int and 1 <= index <= 4:
                    diagnostic["key_index"] = index
        if args[0] == "--fixture-fill" and code == 5 and why == "fixture_changed":
            # A later observation only. Never resume or infer who generated input.
            diagnostic["idle_on_stop"] = "unknown"
            timing = report.get("timing")
            if isinstance(timing, dict):
                for key in ("sleep_ms", "typing_ms"):
                    value = timing.get(key)
                    if type(value) is int and 0 <= value <= 60000:
                        diagnostic[key] = value
            sample = d._idle()
            if sample is not None:
                diagnostic["idle_on_stop"] = "ready" if sample >= 60 else "below"
        if type(code) is not int or code != 0:
            raise ValueError
        return report

    def perform(action):
        if action == "preflight":
            r = invoke(["--preflight"])
            return all(r.get(k) is True for k in ("accessibility", "post_event", "screen_recording",
                                                   "fixture_value", "value_receipt"))
        if action == "open":
            opener(url)
            return True
        if action == "click":
            return invoke(["--fixture-click", url]).get("revealed") is True
        if action == "fill":
            r = invoke(["--fixture-fill", url])
            fields = r.get("fields")
            if (r.get("status") != "verified" or fields != [{"method": "AXValue", "read_back_ok": True}]
                    or fields[0]["read_back_ok"] is not True):
                return False
            # Used only if an after-check stops this step.
            diagnostic["status"] = "acted_then_stopped"
            return True
        if action == "capture":
            r = invoke(["--capture-display", "--out", path])
            return (r.get("display") == "main" and r.get("path") == path and
                    d._check_capture(SimpleNamespace(workspace=root), path, r)[0])
        return False

    def check_input(side):
        if action != "fill":
            return quiet(reading())
        if side == "before":
            readings[side] = reading()
        return quiet(readings[side])

    with closing(d._lock()):
        for action, target in (("preflight", "Deskhand"), ("open", "Safari fixture"),
                               ("click", "Reveal sample"), ("fill", "Sample note"), ("capture", "main")):
            start = time.monotonic()
            diagnostic = {}
            readings = {}
            stage = "helper_check"
            try:
                for stage, check in (("helper_check", lambda: d.helper_check(cfg) is None and signed()),
                                     ("idle_before", idle), ("input_before", lambda: check_input("before")),
                                     ("perform", lambda: perform(action)),
                                     ("input_after", lambda: check_input("after")), ("idle_after", idle)):
                    if not check():
                        break
                else:
                    stage = None
            except Exception:
                pass  # Stop at the current stage without serializing the exception.
            ok = stage is None
            row = dict(action=action, target=target, result="ok" if ok else "stopped",
                       ms=int((time.monotonic()-start)*1000),
                       capture_path=path if action == "capture" else None)
            row.update(readings)
            if not ok:
                row.update(stage=stage, **diagnostic)
            print(json.dumps(row), flush=True)
            if not ok:
                return False
    return True


OPEN_FAILURES = frozenset("""
foreground idle existing seal marker spawn dead signature challenge
missing extra path bundle pid relaunch exit live
initialActive initialMissing initialDifferent
recheckActive recheckMissing recheckDifferent
windowActive windowMissing windowDifferent
trust timeout windows count owner changed subrole identifier minimized
tabsPresent tabsEmpty tabsError documentPresent documentEmpty documentError
""".split()).union(
    site + cause
    for site in ("preReserve", "preSpawn", "settle", "firstWindow", "confirmWindow")
    for cause in ("Nested Stopped Count Budget NonMain Finished CFStopped Handled Unknown "
                  "PreQuiet Pump PostQuiet Combined Cumulative Trace Clock").split()
)


# Site or site:value from the helper's node checks. Never window text.
_DETAIL = re.compile(r"(?:window|node|query):(?:AX(?:StandardWindow|Dialog|SystemDialog|FloatingWindow"
                     r"|SystemFloatingWindow|Unknown|TabButton|SearchField)|other|unsupported|noValue|error-?[0-9]{1,6})"
                     r"|(?:windows|windowOwner|identifier|minimized):(?:other|unsupported|noValue|error-?[0-9]{1,6})"
                     r"|(?:children|press):(?:unsupported|noValue|error-?[0-9]{1,6})"
                     r"|repeated|nodeOwner|role|bound|parent|closeControl|nodeIdentifier|layout|childCount|noClose"
                     r"|closeChanged|nodeChanged|value|fieldEnabled|fieldInside|fieldSettable|fieldFocused"
                     r"|pending|confirm")

_CF = {0: "Unknown", 1: "Finished", 2: "CFStopped", 3: "ok", 4: "Handled"}
_GUARDS = set(_CF.values()) | {"Nested", "idle", "Trace", "Clock", "PreQuiet",
                               "Pump", "PostQuiet", "Combined", "Cumulative"}
_TERMINALS = _GUARDS | {"NonMain", "Budget", "Count", "window", "dead"}
_CHILD = re.compile(r"none|running|unknown|(exit|signal):(0|[1-9][0-9]{0,2})")


def _pumps(value, complete):
    """Validate a bounded prefix of the viewer schedule; never copy raw JSON."""
    if type(value) is not list or len(value) != 2:
        return
    terminal, rows = value
    if (type(terminal) is not str or terminal not in _TERMINALS or
            type(rows) is not list or len(rows) > 240):
        return
    budget, previous, veto = 3500000000, 0, False
    clean, sites = [], []
    for i, row in enumerate(rows):
        if (type(row) is not list or len(row) != 23 or
                any(type(x) is not int or not -1 <= x < 2**64
                    for j, x in enumerate(row) if j != 8)):
            return
        (index, site, request, start, before, after, end, cf, guard, debit, flags, cpu,
         entry, timers, sources, sleep, wake, leave, gap, left, right, wait, nested) = row
        if (index != i or not 0 <= site <= 7 or request != (10000000 if site == 2 else 2000000)
                or request > budget or not previous <= start <= before <= after
                or cf not in _CF or type(guard) is not str or guard not in _GUARDS
                or nested not in (0, 1) or not 0 <= gap <= after-before
                or not 0 <= left <= 6 or not 1 <= right <= 7 or not 0 <= wait <= after-before
                or not all(0 <= n <= 1000000 for n in row[12:18])
                or (not nested and (not entry or entry != leave or sleep != wake
                                    or (site != 2 and entry != 1)))
                or (wait and not (sleep and wake))
                or (left and not row[11+left]) or (right < 7 and not row[11+right])):
            return
        # The longest interval is one of N+1 disjoint gaps. Only adjacent
        # beforeWaiting -> afterWaiting intervals contribute to wait.
        duration = after - before
        intervals = sum(row[12:18]) + 1
        if (duration > intervals * gap or wait > min(sleep, wake) * gap
                or gap > (wait if (left, right) == (4, 5) else duration - wait)
                or (not duration and (left, right) != (0, 7))
                or (left == right and row[11+left] < 2)):
            return
        if not nested:
            # Exactly sleep intervals are waits; 0->7 is the untouched
            # default when no positive delta ever selected a longest gap.
            if duration - wait > (intervals - sleep) * gap:
                return
            # Swift checks each pass. Only its exit -> next entry can
            # be an interior boundary, never a wait.
            between = site == 2 and entry >= 2 and (left, right) == (6, 1)
            if duration and (left == 4) != (right == 5):
                return
            if duration and not between and (
                    (left == 0) != (right == 1) or (left == 6) != (right == 7)):
                return
        if end == -1:
            if guard != "Nested" and (cf == 3 or guard != _CF[cf]):
                return
            previous = after
        elif end >= after and cf == 3:
            previous = end
        else:
            return
        elapsed = previous - start
        cap = 80000000
        bits = (int(before-start > cap) + 2*(after-before > cap) + 4*(previous-after > cap))
        if not bits and elapsed > cap:
            bits = 8
        if elapsed > budget:
            bits |= 16
        budget = max(0, budget-elapsed)
        if flags != bits or debit != budget:
            return
        if end != -1 and guard not in ("Nested", "idle", "Clock"):
            reason = ("PreQuiet" if bits & 1 else "Pump" if bits & 2 and site != 2
                      else "PostQuiet" if bits & 4 else "Combined" if bits & 8
                      else "Cumulative" if bits & 16 else "Trace" if nested
                      else "Pump" if bits & 2 else "ok")
            if guard != reason:
                return
        if guard == "Pump" and site == 2:
            veto = True
        elif guard != "ok" and (i != len(rows)-1 or terminal != guard):
            return
        if veto and site != 2:
            return
        clean.append(list(row))
        sites.append(site)

    # 2 absence checks, settle, window pair, 5..10 refresh pairs, reap.
    schedule = [0, 1]+[2]*max(1, sites.count(2))+[3, 4]+[5, 6]*10
    if sites[-1:] == [7]:
        if not 10 <= sites.count(5)*2 <= 20 or sites.count(5) != sites.count(6):
            return
        schedule = schedule[:len(sites)-1]+[7]
    if sites != schedule[:len(sites)] or (terminal == "Count" and len(rows) != 240):
        return
    turns = sites.count(2)
    if turns > 1 and rows[turns][6] - rows[2][3] >= 2000000000:
        return  # another settle turn after the window
    if 3 in sites and rows[2+turns][3] - rows[1][6] < 2000000000:
        return  # not even the entire intervening interval covers settle
    if terminal == "dead" and sites[-1:] != [2]:
        return  # only the settle loop stops on child death
    if (terminal == "window" and not veto) or (veto and terminal == "ok"):
        return
    if complete and (terminal != "ok" or sites[-1:] != [7]):
        return
    return [terminal, clean]


def agenda(cfg):
    """Fixed native trial. Missing response never proves a write did not occur."""
    with closing(d._lock()):
        for command in ("--preflight", "--passive18"):
            row = dict(action=command, ok=False, stage="guard", setter="unknown")
            try:
                if cfg.get("helper") != APP or d.helper_check(cfg) is not None or not signed() or not child_signed(cfg.get("child")) or not agenda_idle():
                    return False
                row["stage"] = "launch"
                # Never enumerate other argv or kill a process on uncertain timeout.
                parent = d.Launcher(APP, opener="/usr/bin/open", processes=lambda: ())
                r = parent([command, "--passive18"] if command == "--preflight" else
                           [command, cfg["child"], cfg["job"]])
                if r.get("schema") != "passive18":
                    return False
                row["schema"] = "passive18"
                code = r.get("exit")
                success = type(code) is int and code == 0
                if command == "--preflight":
                    success = success and all(r.get(k) is True for k in (
                        "accessibility", "screen_recording", "post_event",
                        "fixture_value", "value_receipt"))
                elif type(code) is int and code in (0, 6):
                    for key in ("launched", "slot", "result", "closed"):
                        if type(r.get(key)) is bool:
                            row[key] = r[key]
                    if r.get("setter") in ("untouched", "uncertain", "verified"):
                        row["setter"] = r["setter"]
                    if r.get("stage") in ("open", "document", "field", "write", "readback",
                                          "results", "close", "complete"):
                        row["stage"] = r["stage"]
                    reason = r.get("failure")
                    if (code == 6 and row["stage"] == "open" and type(reason) is str
                            and reason in OPEN_FAILURES):
                        row["failure"] = reason
                    detail = r.get("detail")
                    if code == 6 and type(detail) is str and (
                            _DETAIL.fullmatch(detail) or row["stage"] != "open" and
                            detail.startswith("check:") and detail[6:] in OPEN_FAILURES):
                        row["detail"] = detail
                    child = r.get("child")
                    if type(child) is str and _CHILD.fullmatch(child):
                        row["child"] = child
                    pumps = _pumps(r.get("pumps"), success)
                    if pumps is not None:
                        row["pumps"] = pumps
                    success = (success and pumps is not None and row["stage"] == "complete" and row["setter"] == "verified"
                               and row.get("child") == "exit:0"
                               and all(row.get(k) is True for k in ("launched", "slot", "result", "closed")))
                row["ok"] = agenda_idle() and success
                if not row["ok"]:
                    return False
            except Exception:
                return False
            finally:
                print(json.dumps(row), flush=True)
    return True


def agenda_idle():
    age = d._idle()
    value = reading()
    if value is not None:
        # Ignore only two bits that are no held key: non-coalesced (0x100) describes movement
        # events, and 0x20000000 is on every event that a program made.
        value.update(hid=value["hid"] & ~0x20000100, combined=value["combined"] & ~0x20000100)
    return age is not None and math.isfinite(age) and age >= 60 and quiet(value)


def main(app, sha, mode=None):
    # jobrun passes no job ID. Locate its already-open log, not the caller's cwd.
    raw = fcntl.fcntl(1, fcntl.F_GETPATH, bytes(1024))
    log = Path(os.fsdecode(raw.split(b"\0", 1)[0])).resolve(strict=True)
    root = log.parent
    if (not os.path.samestat(log.stat(), os.fstat(1)) or log.name != "log.txt" or not root.name.startswith("job-") or
            root.parent.name != "jobs" or root.stat().st_mode & 0o077 or
            app != APP or mode != "passive18"):
        return False
    # The caller names the approved release; the receipt says what is installed. Both must agree.
    placed = receipt()
    if placed is None or sha != placed[0]:
        return False
    return agenda(dict(helper=app, sha256=sha, child=placed[1], job=str(root)))


if __name__ == "__main__":
    try:
        success = main(*sys.argv[1:])
    except Exception:
        success = False
    sys.exit(0 if success else 3)
