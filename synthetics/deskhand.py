"""Deskhand (slice B): open one allow-listed Mac app, press its buttons, type into it, read its display back and
capture its one window, as ONE plan the home's human approves once. See docs/deskhand.md.

    app_act_request {app, steps, why, work_id?}
        Checks every step against the app's policy (reviewed code, APPS below), then asks the default human one
        engine-made question listing the whole plan ("... send: yes Calculator"), through Countersign kind ``app``.
        An owner-written standing grant (countersign.json kinds app_press / app_type, ``app`` key) approves it at
        ask time instead. Nothing on screen is touched.
    app_act {request}
        Runs the approved plan once, in order, under the host-wide glance lock and only when the human has not
        touched keyboard or mouse for MIN_IDLE seconds. Stops at the first step that fails. A ``read`` step must
        show its expected value (by default the last typed text) or the plan stops before any capture.

Every step is done by Deskhand.app, a small helper launched through LaunchServices (``open -n -g -W -a``) so that
TCC attributes it to Deskhand.app, which alone holds Accessibility and Screen Recording (ruling B2). The worker's
Python is never granted anything. The engine launches only the helper binary whose SHA-256 the home's opt-in file
records (ruling B3: a rebuild needs a new grant and a new recorded hash).

Opt-in: a home is offered these tools only when ``deskhand.json`` is
{"enabled": true, "helper": "/abs/path/Deskhand.app", "sha256": "<64 hex of Contents/MacOS/Deskhand>"}.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone

from . import actpolicy, countersign, glance

OPT_IN = "deskhand.json"
TABLE = "app_acts"
KIND = "app"
BINARY = os.path.join("Contents", "MacOS", "Deskhand")
TIMEOUT = 20.0                 # one helper launch (open waits up to 10 s for the app's window)
LOCK_WAIT = 30.0
MIN_IDLE = 60                  # seconds without human input. Ruling B4 as changed by Codex event-2cbdd443 and
                               # event-ac298e47 (12-07): the laptop is the team's by default (David event-9091e5b0),
                               # 600 -> 120 -> 60 s. A backstop: when David wants the Mac, Codex holds screen.lock.
IDLE_WORDS = (("1 minute" if MIN_IDLE == 60 else "%d minutes" % (MIN_IDLE // 60)) if MIN_IDLE % 60 == 0
              else "%d seconds" % MIN_IDLE)
RUN_STALE = timedelta(minutes=5)
WHY_MAX = 200
MAX_STEPS = 12
EXPECT_MAX = 64

# The apps an employee may drive, and what it may do in each. Reviewed code, never a home file: a new app or a new
# label takes a change here.
APPS = {
    "calculator": dict(
        bundle="com.apple.calculator", name="Calculator",
        labels=("0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "All Clear", "Clear", "AC", "C"),
        type_chars="0123456789.+-*/=%", type_max=16, allow_return=False),
}
# Browsers Formhand may fill forms in (browser forms f2, synthetics/formhand.py). Never valid for app_act_request.
BROWSERS = {
    "safari": dict(bundle="com.apple.Safari", name="Safari"),
    "chrome": dict(bundle="com.google.Chrome", name="Chrome"),
}
ACTIONS = ("open", "press", "type", "read", "capture")
STEP_KEYS = {"open": (), "press": ("label",), "type": ("text",), "read": ("expect",), "capture": ("out",)}
REASON = re.compile(r"[a-z][a-z0-9_]{0,40}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
PNG = b"\x89PNG\r\n\x1a\n"

SENTENCES = {
    "disabled": "Acting in Mac apps isn't enabled for this home.",
    "no_human": "This home has no default human (humans.json), so nobody can approve the plan.",
    "request_open": "Another app plan of this home is still open; run it or let it expire first.",
    "helper_missing": "Deskhand.app isn't at the path deskhand.json names, so nothing was asked or done.",
    "helper_changed": "Deskhand.app's binary isn't the one recorded in deskhand.json (its grant belongs to that "
                      "build), so nothing was asked or done. Tell your manager.",
    "waiting": "The human hasn't answered yet. Nothing was done; call app_act again after the answer.",
    "declined": "The human didn't approve this plan. It is closed; nothing was done.",
    "not_approved": "The answer doesn't count as the human's own approval. Nothing was done.",
    "expired": "The approval window passed (4 hours to answer, then 10 minutes to run). Nothing was done.",
    "args_changed": "The plan no longer matches what the human approved, so nothing was done.",
    "already_used": "This plan was already run. A new run needs a new request and a new answer.",
    "not_idle": "Someone used this Mac's keyboard or mouse in the last " + IDLE_WORDS + ", so nothing was done. "
                "Try again later (the approval stays good for 10 minutes after the answer).",
    "busy": "Another screen action is running on this Mac, so nothing was done.",
    "lock_failed": "The screen lock couldn't be opened safely, so nothing was done. Tell your manager.",
    "display_mismatch": "The app's display didn't show the expected value, so the plan stopped before any capture.",
    "capture_mismatch": "The captured file isn't the PNG the helper reported, so it is not offered for sending.",
    "unknown": "A run started but its outcome was never recorded (crash or timeout). It is never retried; tell the "
               "human.",
    # Act policy (docs/act-policy.md)
    "policy_auto": "This home's act policy allows this plan without a question. Call app_act with the request "
                   "within 10 minutes to run it.",
    "stop_pay": "Payments are a hard stop, so this plan is refused whatever anyone answers. Nothing was done, and "
                "the human was told in one line.",
    "stop_credentials": "This home refuses sign-in and password steps. Nothing was done, and the human was told.",
    "stop_send": "This home refuses steps that send or commit something. Nothing was done, and the human was told.",
    "stop_destructive": "This home refuses steps that delete or remove something. Nothing was done, and the human "
                        "was told.",
}


class Refused(Exception):
    def __init__(self, reason):
        super().__init__(SENTENCES.get(reason, reason))
        self.reason = reason


# --- opt-in and helper ------------------------------------------------------------------------------------------

def config(home):
    """The opt-in file as a dict when it is valid ({"enabled": true, "helper": abs path, "sha256": hex}), else None."""
    try:
        with open(os.path.join(str(home), OPT_IN), encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return None
    if (not isinstance(value, dict) or value.get("enabled") is not True or not isinstance(value.get("helper"), str)
            or not os.path.isabs(value["helper"]) or not isinstance(value.get("sha256"), str)
            or not SHA.match(value["sha256"])):
        return None
    return value


def enabled(home):
    return config(home) is not None


def helper_check(cfg):
    """None when the helper's binary is a regular file whose sha256 equals the recorded one; else a reason."""
    path = os.path.join(cfg["helper"], BINARY)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return "helper_missing"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "helper_missing"
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            digest.update(chunk)
    finally:
        os.close(fd)
    return None if digest.hexdigest() == cfg["sha256"] else "helper_changed"


class Launcher:
    """`open -n -g -W -a Deskhand.app -o OUT --stderr ERR --args ARGS`; the report is the last JSON line of OUT with
    an integer ``exit``. A timeout kills the Deskhand instances that appeared since this launch began."""

    def __init__(self, app, timeout=TIMEOUT, opener="open", processes=glance.processes, kill=os.kill):
        self.app, self.timeout, self.opener, self.processes, self.kill = app, timeout, opener, processes, kill

    def instances(self):
        binary = os.path.join(self.app, BINARY)
        return {pid for pid, args in self.processes() if args.startswith(binary + " ")}

    def __call__(self, args):
        before = self.instances()
        folder = tempfile.mkdtemp(prefix="deskhand-")
        os.chmod(folder, 0o700)
        out, err = os.path.join(folder, "out.json"), os.path.join(folder, "err.txt")
        try:
            try:
                subprocess.run([self.opener, "-n", "-g", "-W", "-a", self.app, "-o", out, "--stderr", err,
                                "--args"] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=self.timeout, check=False)
            except subprocess.TimeoutExpired:
                for pid in self.instances() - before:
                    try:
                        self.kill(pid, 9)
                    except OSError:
                        pass
                return {"exit": -1, "reason": "timeout"}
            except OSError:
                return {"exit": -1, "reason": "launch_failed"}
            try:
                with open(out, encoding="utf-8") as handle:
                    text = handle.read()
            except OSError:
                text = ""
            return parse(text)
        finally:
            shutil.rmtree(folder, ignore_errors=True)


def parse(text):
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and isinstance(value.get("exit"), int) and not isinstance(value["exit"], bool):
                return value
    return {"exit": -1, "reason": "no_answer"}


def hid_idle_seconds():
    """Seconds since the last keyboard/mouse input (IOHIDSystem HIDIdleTime); None when it can't be read. Reading
    it needs no TCC grant."""
    try:
        text = subprocess.run(["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-d", "4", "-r", "-k", "HIDIdleTime"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', text or "")
    return int(found.group(1)) / 1e9 if found else None


# Seams (tests set fakes): launcher(cfg) -> callable(args) -> report; idle() -> seconds or None; lock() -> handle.
launcher = None
idle = None
lock = None


def _launch(cfg):
    return (launcher or (lambda c: Launcher(c["helper"])))(cfg)


def _idle():
    return (idle or hid_idle_seconds)()


def _lock():
    if lock is not None:
        return lock()
    try:
        return glance.LaunchReader(app=glance.DEFAULT_APP, timeout=LOCK_WAIT)._hold()
    except glance.GlanceError as exc:
        raise Refused(exc.reason if exc.reason in ("busy", "lock_failed") else "busy")


# --- the plan ----------------------------------------------------------------------------------------------------

def _printable(text):
    return all(unicodedata.category(c) not in glance.UNPRINTABLE for c in text)


def _out_path(store, out):
    """The capture's absolute path: relative to the workspace, a new .png whose folder is inside the workspace."""
    if not isinstance(out, str) or not out or os.path.isabs(out) or "\x00" in out or not out.endswith(".png"):
        raise ValueError("capture out is a new .png path relative to your workspace, e.g. shots/calc.png.")
    if any(part in ("", ".", "..") for part in out.split("/")) or not _printable(out) or out.startswith("-"):
        raise ValueError("capture out can't contain empty, '.' or '..' parts or invisible characters.")
    root = os.path.realpath(str(store.workspace))
    target = os.path.join(root, out)
    folder = os.path.realpath(os.path.dirname(target))
    if folder != root and not folder.startswith(root + os.sep):
        raise ValueError("capture out must stay inside your workspace.")
    if not os.path.isdir(folder):
        raise ValueError("capture out's folder doesn't exist in your workspace.")
    if os.path.lexists(os.path.join(folder, os.path.basename(target))):
        raise ValueError("capture out already exists; name a new file.")
    return os.path.join(folder, os.path.basename(target))


def check(store, app, steps, why):
    """The normalized plan [{action, ...}] or ValueError. Every rule is checked before anything is asked."""
    if app not in APPS:
        raise ValueError("app must be one of: %s." % ", ".join(sorted(APPS)))
    policy = APPS[app]
    if not isinstance(why, str) or not why.strip() or len(why) > WHY_MAX or not _printable(why):
        raise ValueError("why is one printable line of at most %d characters." % WHY_MAX)
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise ValueError("steps is a list of 1 to %d steps." % MAX_STEPS)
    plan, typed, read_ok = [], None, True
    for n, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("action") not in ACTIONS:
            raise ValueError("step %d: action is one of %s." % (n + 1, ", ".join(ACTIONS)))
        action = step["action"]
        extra = set(step) - {"action"} - set(STEP_KEYS[action])
        if extra:
            raise ValueError("step %d: %s takes no %s." % (n + 1, action, ", ".join(sorted(extra))))
        if (action == "open") != (n == 0):
            raise ValueError("the first step, and only the first, is open.")
        entry = {"action": action}
        if action == "press":
            label = step.get("label")
            if label not in policy["labels"]:
                raise ValueError("step %d: %s's pressable labels are: %s." % (n + 1, policy["name"],
                                                                              ", ".join(policy["labels"])))
            entry["label"] = label
            read_ok = False
        elif action == "type":
            text = step.get("text")
            if not isinstance(text, str) or not text or len(text) > policy["type_max"]:
                raise ValueError("step %d: text is 1 to %d characters." % (n + 1, policy["type_max"]))
            if ("\r" in text or "\n" in text) and not policy["allow_return"]:
                raise ValueError("step %d: Return can't be typed in %s." % (n + 1, policy["name"]))
            bad = sorted(set(c for c in text if c not in policy["type_chars"]))
            if bad:
                raise ValueError("step %d: %s accepts only these characters: %s."
                                 % (n + 1, policy["name"], policy["type_chars"]))
            entry["text"] = typed = text
            read_ok = False
        elif action == "read":
            expect = step.get("expect", typed)
            if expect is not None and (not isinstance(expect, str) or not expect or len(expect) > EXPECT_MAX
                                       or not _printable(expect)):
                raise ValueError("step %d: expect is one printable value of at most %d characters." % (n + 1,
                                                                                                        EXPECT_MAX))
            entry["expect"] = expect
            read_ok = expect is not None
        elif action == "capture":
            if n != len(steps) - 1:
                raise ValueError("capture is the last step.")
            if not read_ok:
                raise ValueError("a capture after press or type needs a read step (with its expected value) "
                                 "right before it, so the picture shows what was checked.")
            entry["out"] = step.get("out")
            _out_path(store, entry["out"])
        plan.append(entry)
    return plan


def _helper_args(policy, step, path=None):
    bundle = policy["bundle"]
    action = step["action"]
    if action == "press":
        return ["--press", bundle, "--label", step["label"]]
    if action == "type":
        return ["--type", bundle, "--text", step["text"]]
    if action == "capture":
        return ["--capture", bundle, "--out", path]
    return ["--" + action, bundle]


def _step_line(policy, step):
    action = step["action"]
    if action == "open":
        return "open %s" % policy["name"]
    if action == "press":
        return 'press the button "%s"' % step["label"]
    if action == "type":
        return "type %s" % step["text"]
    if action == "read":
        return ("read the display (must show %s)" % step["expect"]) if step.get("expect") else "read the display"
    return "capture the %s window to %s in my workspace" % (policy["name"], step["out"])


def action_line(record):
    policy = APPS[record["app"]]
    return "use %s: %s" % (policy["name"], "; ".join(_step_line(policy, s) for s in record["plan"]))


def known(app):
    """An app key whose records Countersign may approve: an APPS app or a Formhand browser."""
    return app in APPS or app in BROWSERS


def approve_text(record):
    return "yes " + (APPS.get(record["app"]) or BROWSERS[record["app"]])["name"]


def question_body(identity, record):
    policy = APPS[record["app"]]
    lines = "\n".join("%d) %s" % (n, _step_line(policy, s)) for n, s in enumerate(record["plan"], 1))
    return ("%s asks to use %s on this Mac, once, in this order:\n%s\nWhy: %s\n"
            "To allow it, tap Reply on this message and send: %s\n"
            "Anything else declines. The ask expires 4 hours after it was sent, and an approval is good for "
            "10 minutes after your answer. Nothing else is done in %s."
            % (identity.get("name") or identity["id"], policy["name"], lines, record["why"], approve_text(record),
               policy["name"]))


def fire_args(record):
    """What the approval's digest binds: the app, the bundle and the exact plan."""
    return {"app": record["app"], "bundle": APPS[record["app"]]["bundle"], "plan": record["plan"]}


def _now():
    return datetime.now(timezone.utc)


def _parse(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _save(store, record, action):
    from .store import timestamp
    record["updated_at"] = timestamp()
    store._save(TABLE, record, action)
    return record


def _open_record(store, now):
    for record in store._all(TABLE):
        if record.get("state") == "asked":
            approval = countersign.get(store, record.get("approval_id"))
            if approval is not None and countersign.decide(store, approval, now).get("state") in \
                    countersign.STATES_OPEN:
                return record
        if record.get("state") == "running" and now - _parse(record["running_at"]) <= RUN_STALE:
            return record
    return None


def _result(record, reason=None, **extra):
    out = dict(request=record["id"], state=record["state"], reason=reason or record.get("reason"),
               question_id=record.get("question_id"))
    out.update(extra)
    if SENTENCES.get(out["reason"]):
        out["explanation"] = SENTENCES[out["reason"]]
    return out


def plan_texts(record):
    """Every label the plan presses: what the act policy classifies (docs/act-policy.md). Typed text is never
    classified (d11, Codex event-19918938); an app's type step has no target field to check."""
    return [s["label"] for s in record["plan"] if s["action"] == "press"]


def _stop_line(store, record, stop, work_id=None):
    """Act policy: the one engine-made line to the default human when a stop refuses a plan (best effort)."""
    identity = store.identity()
    body = ("%s was stopped before using %s: %s. Nothing was done."
            % (identity.get("name") or identity["id"], APPS[record["app"]]["name"],
               actpolicy.REASONS.get(stop, stop)))
    try:
        return store._send(countersign.approver(store), body, work_id, "act-stop-" + record["id"], False).get("id")
    except Exception:  # noqa: BLE001 - the refusal stands either way
        return None


def app_act_request(store, app, steps, why, work_id=None):
    cfg = config(store.home)
    if cfg is None:
        raise ValueError("Unknown tool: app_act_request")
    plan = check(store, app, steps, why)
    policy, _ = actpolicy.read(store.home)
    from .store import timestamp
    record = dict(id="appact-" + uuid.uuid4().hex, run_id=store.run_id, app=app, plan=plan, why=why,
                  state="refused", reason=None, created_at=timestamp())
    try:
        countersign.approver(store)
        reason = helper_check(cfg)
    except countersign.NoApprover:
        reason = "no_human"
    with store._tx():
        if reason is None and _open_record(store, _now()) is not None:
            reason = "request_open"
        if reason is not None:
            record["reason"] = reason
            _save(store, record, "appact.refused")
            return _result(record)
        record["state"] = "asked"
        owned = work_id if store._find("works", work_id or "") else None
        decision, stop = actpolicy.classify(policy, plan_texts(record))
        if policy["mode"] == "auto":
            record["policy"] = {"mode": "auto", "decision": decision, "stop": stop}
        if decision == "refuse":
            approval = countersign.by_policy(store, KIND, record["id"], action_line(record), fire_args(record), stop,
                                             owned)
            record.update(state="refused", reason="stop_" + stop, approval_id=approval["id"])
            _save(store, record, "appact.refused")
        elif decision == "auto":
            approval = countersign.by_policy(store, KIND, record["id"], action_line(record), fire_args(record), None,
                                             owned)
            record.update(question_id=None, asked_at=approval["asked_at"], approval_id=approval["id"])
            _save(store, record, "appact.asked")
            return _result(record, reason="policy_auto", policy="auto")
        grants = countersign.app_grants_for(store, app, {s["action"] for s in plan}) \
            if policy["mode"] == "ask" else None
        if grants:
            approval = countersign.granted(store, KIND, record["id"], action_line(record), fire_args(record),
                                           grants, owned)
            record.update(question_id=None, asked_at=approval["asked_at"], approval_id=approval["id"],
                          granted=[g["id"] for g in grants])
            _save(store, record, "appact.asked")
            return _result(record, granted=record["granted"])
    if record["state"] == "refused":
        line = _stop_line(store, record, stop, owned)
        return _result(record, policy="stopped", stop=stop, told_human=line is not None)
    body = question_body(store.identity(), record)
    if stop not in (None, "mode"):
        body += "\nIt asks because %s." % actpolicy.REASONS.get(stop, stop)
    approval, question = countersign.ask(store, KIND, record["id"], action_line(record), fire_args(record), body,
                                         "appact-question-" + record["id"], work_id,
                                         policy={"mode": policy["mode"], "stop": stop})
    record.update(question_id=question["id"], asked_at=question["created_at"], approval_id=approval["id"])
    with store._tx():
        if _open_record(store, _now()) is not None:
            q = store._get("questions", question["id"])
            q.update(status="withdrawn", withdrawn_at=timestamp(), close_reason="app plan request_open")
            store._save("questions", q, "question.withdrawn")
            record.update(state="refused", reason="request_open")
            _save(store, record, "appact.refused")
            return _result(record)
        countersign.save(store, approval, "approval.asked")
        _save(store, record, "appact.asked")
    return _result(record, routed_by=question.get("routed_by"), warning=question.get("warning"))


def _finish(store, record_id, state, reason, steps, extra=None):
    from .store import timestamp
    with store._tx():
        record = store._get(TABLE, record_id)
        record.update(state=state, reason=reason, steps=steps, finished_at=timestamp(), **(extra or {}))
        _save(store, record, "appact." + state)
    return record


def _report_reason(report):
    reason = report.get("reason")
    return reason if isinstance(reason, str) and REASON.match(reason) else "helper_failed"


def _check_capture(store, path, report):
    """(ok, facts): the file is a regular PNG inside the workspace whose sha256 equals the helper's report."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return False, {}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False, {}
        data = b""
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    digest = hashlib.sha256(data).hexdigest()
    root = os.path.realpath(str(store.workspace))
    inside = os.path.realpath(path).startswith(root + os.sep)
    ok = inside and data.startswith(PNG) and report.get("sha256") == digest
    rel = os.path.relpath(path, root) if inside else None
    facts = dict(path=rel, sha256=digest, bytes=len(data))
    for key in ("width", "height", "window_id"):
        if isinstance(report.get(key), int) and not isinstance(report.get(key), bool):
            facts[key] = report[key]
    return ok, facts


def app_act(store, request):
    cfg = config(store.home)
    if cfg is None:
        raise ValueError("Unknown tool: app_act")
    if not isinstance(request, str) or not re.fullmatch(r"appact-[0-9a-f]{32}", request):
        raise ValueError("request is an app plan ID (appact-<32 hex>) from app_act_request.")
    from .store import timestamp
    with store._tx():
        record = store._find(TABLE, request)
        if record is None:
            raise ValueError("No app plan %s in this home." % request)
        now = _now()
        if record["state"] == "running":
            if now - _parse(record["running_at"]) > RUN_STALE:
                record.update(state="unknown", reason="unknown")
                _save(store, record, "appact.unknown")
                return _result(record)
            return _result(record, reason="already_used")
        if record["state"] in ("done", "failed", "unknown"):
            return _result(record, reason="already_used")
        if record["state"] != "asked":
            return _result(record)
        approval = countersign.decide(store, countersign.get(store, record["approval_id"]), now)
        state = approval.get("state")
        if state == "asked":
            return _result(record, reason="waiting")
        if state != "approved":
            reason = "expired" if state in ("expired", "lapsed") else (
                "declined" if approval.get("reason") in ("declined", "not_an_answer") else "not_approved")
            record.update(state="expired" if reason == "expired" else "declined", reason=reason)
            _save(store, record, "appact." + record["state"])
            return _result(record)
    # Checks that leave the approval unused when they fail (the human can't fix them by answering again).
    reason = helper_check(cfg)
    if reason is not None:
        return _result(record, reason=reason)
    seconds = _idle()
    if seconds is None or seconds < MIN_IDLE:
        return _result(record, reason="not_idle", idle_s=None if seconds is None else int(seconds))
    try:
        held = _lock()
    except Refused as exc:
        return _result(record, reason=exc.reason)
    try:
        with store._tx():
            record = store._get(TABLE, request)
            if record["state"] != "asked":
                return _result(record, reason="already_used")
            ok, why = countersign.use(store, countersign.get(store, record["approval_id"]), fire_args(record),
                                      _now())
            if not ok:
                record.update(state="expired" if why == "expired" else "refused", reason=why)
                _save(store, record, "appact." + record["state"])
                return _result(record)
            # Re-read and moved to running inside this BEGIN IMMEDIATE transaction: exactly one caller gets here.
            record.update(state="running", reason=None, running_at=timestamp(), running_run=store.run_id)
            _save(store, record, "appact.running")
        return _run(store, cfg, record)
    finally:
        held.close()


def _run(store, cfg, record):
    policy = APPS[record["app"]]
    done, run = [], _launch(cfg)
    capture = None
    try:
        # The idle check again under the lock: the human may have come back while we waited for it.
        seconds = _idle()
        if seconds is None or seconds < MIN_IDLE:
            return _result(_finish(store, record["id"], "failed", "not_idle", done))
        for step in record["plan"]:
            path = _out_path(store, step["out"]) if step["action"] == "capture" else None
            report = run(_helper_args(policy, step, path))
            line = dict(action=step["action"], exit=report.get("exit"))
            if report.get("exit") != 0:
                line["reason"] = _report_reason(report)
                done.append(line)
                return _result(_finish(store, record["id"], "failed", line["reason"], done), steps=done)
            if step["action"] == "read":
                value = report.get("value")
                line["value"] = value if isinstance(value, str) and len(value) <= EXPECT_MAX else None
                if step.get("expect") is not None and line["value"] != step["expect"]:
                    done.append(line)
                    return _result(_finish(store, record["id"], "failed", "display_mismatch", done), steps=done)
            if step["action"] == "capture":
                ok, capture = _check_capture(store, path, report)
                line.update(capture)
                if not ok:
                    done.append(line)
                    return _result(_finish(store, record["id"], "failed", "capture_mismatch", done), steps=done)
            done.append(line)
    except Exception as exc:  # noqa: BLE001 - any failure mid-plan is final and never retried
        done.append(dict(error=type(exc).__name__))
        return _result(_finish(store, record["id"], "unknown", "unknown", done), steps=done)
    finished = _finish(store, record["id"], "done", None, done, {"capture": capture} if capture else None)
    return _result(finished, steps=done, capture=capture)


def preflight(cfg):
    """The helper's own report of its grants (never prompts): Accessibility, Screen Recording, post-event."""
    reason = helper_check(cfg)
    if reason is not None:
        return {"ok": False, "reason": reason}
    report = _launch(cfg)(["--preflight"])
    keys = ("accessibility", "screen_recording", "post_event")
    out = {k: report.get(k) is True for k in keys}
    out["ok"] = report.get("exit") == 0 and all(out.values())
    return out


def _text(description=""):
    return {"type": "string", "description": description}


STEP_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["action"], "properties": {
    "action": {"type": "string", "enum": list(ACTIONS)},
    "label": _text("press: the button's exact name, e.g. \"7\" or \"All Clear\"."),
    "text": _text("type: the exact text (Calculator: digits and + - * / = . % only, no Return)."),
    "expect": _text("read: what the display must show; default the last typed text."),
    "out": _text("capture: a new .png path relative to your workspace, e.g. shots/calc.png."),
}}

TOOLS = [{
    "name": "app_act_request",
    "description": "Ask to use ONE allow-listed Mac app (v1: calculator) once, as a plan of steps: open first, then "
                   "press / type / read, and optionally capture the app's one window last (after a read that checks "
                   "the display). Nothing is done now. This home's act policy decides: by default the plan needs no "
                   "question (policy auto: call app_act next), a pay word refuses it and a sign-in or password step "
                   "asks. If the owner set the policy to ask, the human approves the whole plan with one reply "
                   "(\"yes Calculator\"), or an owner grant approves it. Returns a request ID for app_act.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["app", "steps", "why"],
                    "properties": {
                        "app": _text("The app key: calculator."),
                        "steps": {"type": "array", "items": STEP_SCHEMA},
                        "why": _text("One line (≤200 chars) the human sees: why."),
                        "work_id": _text("Optional: your work that waits on the human's answer."),
                    }},
}, {
    "name": "app_act",
    "description": "Run an approved app_act_request plan once, in order, only when nobody has used this Mac's "
                   "keyboard or mouse for " + IDLE_WORDS + ". Stops at the first failing step; a read that doesn't show its "
                   "expected value stops the plan before any capture. A capture's result carries the file's path "
                   "and sha256 (send it with message_send image=...). Never retried after a run started.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["request"], "properties": {
        "request": _text("The app plan ID from app_act_request."),
    }},
}]
NAMES = {t["name"] for t in TOOLS}
MUTATIONS = set(NAMES)


def call(store, name, arguments):
    if name == "app_act_request":
        return app_act_request(store, **arguments)
    return app_act(store, **arguments)
