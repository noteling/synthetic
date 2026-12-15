"""Formhand (browser forms f2, P0 r0 GO event-9241eaf1, rulings Q1-Q5): fill the text fields of a web page the human
already opened and signed into, by each field's visible label, through Deskhand.app. See docs/forms.md.

    form_fill_request {browser, fields: [{label, value}], why, submit?, out?, work_id?}
        Reads the front page's editable fields once (Deskhand ``--fields``: read-only, under the screen lock) and
        refuses, asking nothing, unless every label names exactly one visible, enabled, non-secure field and the page
        shows no password field. The act policy then decides (docs/act-policy.md): it classifies the submit name and
        where each value goes (label and role), never the values themselves (d11, Codex event-19918938).
    form_fill {request}
        Runs once, under the screen lock and the idle rule (as Deskhand plans): one ``--fill`` launch for the whole
        plan (the helper re-finds each label, types, reads the value back), then a ``--capture`` of the browser's
        front window into the private workspace (Q5). It never presses Submit: a named submit is handed back as the
        next step for ``screen_click_request`` (Noteling's guard), or refused in plain words when clicks aren't set
        up on this home (Q3).

Records live in Deskhand's ``app_acts`` table under Countersign kind ``app`` (IDs ``formfill-<hex>``), so one
screen act at a time holds for app plans and form fills together. Values are kept only in that private record and
in the approval's args digest: the action line, the question and the tool results carry labels and lengths only.
"""
from __future__ import annotations

from contextvars import ContextVar
import hashlib
import re
import time
import unicodedata
import uuid

from . import actpolicy, countersign, deskhand

KIND = deskhand.KIND
TABLE = deskhand.TABLE
PREFIX = "formfill-"
MAX_FIELDS = 20
LABEL_MAX = 120
VALUE_MAX = 2000
SUBMIT_MAX = 120
TEXT_AREA = "AXTextArea"
ROLES = ("AXTextField", "AXTextArea", "AXComboBox")
FIELDS_TIMEOUT = 20.0
FILL_BASE_S, FILL_PER_CHAR_S, FILL_PER_FIELD_S = 20.0, 0.03, 3.0   # helper types ~16 ms per character (f1 d12)
BIDI = set("؜‎‏‪‫‬‭‮⁦⁧⁨⁩")
ID = re.compile(r"formfill-[0-9a-f]{32}\Z")

SENTENCES = dict(deskhand.SENTENCES, **{
    "no_such_field": "No visible, enabled text field on the page has that exact label. Nothing was asked or done.",
    "not_unique_field": "More than one field on the page has that label. Nothing was asked or done.",
    "secure_field": "That label names a password field. Formhand never types into one. Nothing was asked or done.",
    "password_page": "The page shows a password field, so it looks like a sign-in page. Formhand never signs in. "
                      "Nothing was asked or done.",
    "role_not_text_area": "A value with a line break can only go into a multi-line text area. Nothing was asked "
                          "or done.",
    "unsupported_role": "That field isn't a plain text field, text area or combo box. Nothing was asked or done.",
    "host_changed": "The front page changed (another site) after the request, so nothing more was typed.",
    "value_mismatch": "A field didn't read back the typed value, so the plan stopped there; later fields were not "
                      "touched.",
    "no_click_path": "Submit wasn't pressed: clicks aren't set up on this home (click.json, Noteling). The fields "
                     "stay filled; ask the human to press Submit.",
    "policy_auto": "This home's act policy allows this fill without a question. Call form_fill with the request "
                   "within 10 minutes to run it.",
    "stop_pay": "The submit control looks like a payment, which is a hard stop. Nothing was done, and the human was "
                "told in one line.",
    "stop_credentials": "This home refuses sign-in and password fields. Nothing was done, and the human was told.",
    "stop_send": "This home refuses submits that send or commit something. Nothing was done, and the human was told.",
    "stop_destructive": "This home refuses submits that delete or remove something. Nothing was done, and the human "
                        "was told.",
})


def _norm_label(text):
    """The helper's label rule (docs/forms.md, f1 d3): whitespace runs -> one space, then one trailing ':' and one
    required-mark '*' dropped. Case and every other character must match exactly."""
    text = " ".join(unicodedata.normalize("NFC", text).split())   # Swift compares Strings canonically, as NFC here
    for _ in range(2):
        if text.endswith(("*", ":")):
            text = text[:-1].strip()
    return text


def _clean(text, newline_ok=False):
    for c in text:
        if c in BIDI:
            return False
        if c == "\n" and newline_ok:
            continue
        if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn"):
            return False
    return True


def check(store, browser, fields, why, submit=None, out=None):
    """The normalized request or ValueError: every rule that needs no screen is checked before anything is read."""
    if browser not in deskhand.BROWSERS:
        raise ValueError("browser must be one of: %s." % ", ".join(sorted(deskhand.BROWSERS)))
    if not isinstance(why, str) or not why.strip() or len(why) > deskhand.WHY_MAX or not deskhand._printable(why):
        raise ValueError("why is one printable line of at most %d characters." % deskhand.WHY_MAX)
    if not isinstance(fields, list) or not 1 <= len(fields) <= MAX_FIELDS:
        raise ValueError("fields is a list of 1 to %d {label, value} items." % MAX_FIELDS)
    plan, seen = [], set()
    for n, field in enumerate(fields, 1):
        if not isinstance(field, dict) or set(field) != {"label", "value"}:
            raise ValueError("field %d: give exactly label and value." % n)
        label, value = field["label"], field["value"]
        if not isinstance(label, str) or not 1 <= len(label) <= LABEL_MAX or not _clean(label) \
                or not _norm_label(label):
            raise ValueError("field %d: label is 1 to %d printable characters." % (n, LABEL_MAX))
        if not isinstance(value, str) or len(value) > VALUE_MAX or not _clean(value, newline_ok=True):
            raise ValueError("field %d: value is 0 to %d characters, with no control characters other than a line "
                             "break." % (n, VALUE_MAX))
        key = _norm_label(label)
        if key in seen:
            raise ValueError("field %d: each label once." % n)
        seen.add(key)
        plan.append({"label": label, "value": value})
    if submit is not None and (not isinstance(submit, str) or not 1 <= len(submit) <= SUBMIT_MAX
                               or not _clean(submit) or not submit.strip()):
        raise ValueError("submit is the exact name of the submit control, 1 to %d printable characters." % SUBMIT_MAX)
    if out is not None:
        deskhand._out_path(store, out)
    return plan


def _has_label(labels, key):
    # Deskhand labelSources maps AX source names to text. Count each element once,
    # even when several sources agree. Also accept the original flat list shape.
    if isinstance(labels, dict):
        labels = labels.values()
    elif not isinstance(labels, list):
        return False
    return any(isinstance(text, str) and _norm_label(text) == key for text in labels)


def match(report, plan):
    """(None, matched) with each field's role, or (refusal dict, None). Read-only: report is ``--fields``."""
    if not isinstance(report.get("fields"), list) or not isinstance(report.get("host"), str):
        return {"reason": "helper_failed"}, None
    if isinstance(report.get("secure_visible"), int) and report["secure_visible"] > 0:
        return {"reason": "password_page"}, None
    matched = []
    for n, field in enumerate(plan, 1):
        key = _norm_label(field["label"])
        hits = [e for e in report["fields"] if isinstance(e, dict) and e.get("visible") is True
                and e.get("enabled") is True and _has_label(e.get("labels"), key)]
        if not hits:
            return {"reason": "no_such_field", "field": n, "label": field["label"]}, None
        if len(hits) > 1:
            return {"reason": "not_unique_field", "field": n, "label": field["label"]}, None
        role, subrole = hits[0].get("role"), hits[0].get("subrole")
        if role in actpolicy.SECURE_ROLES or subrole in actpolicy.SECURE_ROLES:
            return {"reason": "secure_field", "field": n, "label": field["label"]}, None
        if role not in ROLES:
            return {"reason": "unsupported_role", "field": n, "label": field["label"]}, None
        if "\n" in field["value"] and role != TEXT_AREA:
            return {"reason": "role_not_text_area", "field": n, "label": field["label"]}, None
        matched.append(dict(field, role=role))
    return None, matched


def _digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def shown(record):
    """The record's plan as anyone may see it: labels, roles and lengths, never a value."""
    return [{"label": f["label"], "role": f["role"], "length": len(f["value"])} for f in record["plan"]]


def action_line(record):
    browser = deskhand.BROWSERS[record["app"]]
    parts = ['"%s" (%d characters)' % (f["label"], len(f["value"])) for f in record["plan"]]
    return "fill in %s on %s: %s" % (browser["name"], record["host"], "; ".join(parts))


def question_body(identity, record):
    browser = deskhand.BROWSERS[record["app"]]
    lines = "\n".join("%d) type %d characters into \"%s\"" % (n, len(f["value"]), f["label"])
                      for n, f in enumerate(record["plan"], 1))
    return ("%s asks to fill a form in %s on %s, once:\n%s\nWhy: %s\n"
            "To allow it, tap Reply on this message and send: %s\n"
            "Anything else declines. The ask expires 4 hours after it was sent, and an approval is good for "
            "10 minutes after your answer. Nothing is pressed or submitted."
            % (identity.get("name") or identity["id"], browser["name"], record["host"], lines, record["why"],
               deskhand.approve_text(record)))


def fire_args(record):
    """What the approval's digest binds: browser, host, each label and role, and each value's sha256."""
    return {"app": record["app"], "bundle": deskhand.BROWSERS[record["app"]]["bundle"], "host": record["host"],
            "fields": [{"label": f["label"], "role": f["role"], "sha256": _digest(f["value"])}
                       for f in record["plan"]], "out": record["out"]}


def _result(record, reason=None, **extra):
    out = dict(request=record["id"], state=record["state"], reason=reason or record.get("reason"),
               question_id=record.get("question_id"))
    out.update(extra)
    if SENTENCES.get(out["reason"]):
        out["explanation"] = SENTENCES[out["reason"]]
    return out


def _stop_line(store, record, stop, work_id=None):
    identity = store.identity()
    body = ("%s was stopped before filling a form in %s on %s: %s. Nothing was done."
            % (identity.get("name") or identity["id"], deskhand.BROWSERS[record["app"]]["name"], record["host"],
               actpolicy.REASONS.get(stop, stop)))
    try:
        return store._send(countersign.approver(store), body, work_id, "act-stop-" + record["id"], False).get("id")
    except Exception:  # noqa: BLE001 - the refusal stands either way
        return None


def _launcher(cfg, timeout):
    if deskhand.launcher is not None:
        return deskhand.launcher(cfg)
    return deskhand.Launcher(cfg["helper"], timeout=timeout)


# One trace per MCP call; never persist it in the act or approval.
_steps = ContextVar("form_steps", default=None)


def _ms():
    return time.monotonic_ns() // 1_000_000


def _launch(cfg, timeout, args):
    launcher = _launcher(cfg, timeout)
    start = _ms()
    report = launcher(args)
    wall = _ms() - start
    steps = _steps.get()
    if steps is not None:
        step = {"step": args[0][2:], "wall_ms": wall}
        raw = report.get("timing")
        if isinstance(raw, dict):
            native, typing, sleep = (raw.get(k) for k in ("native_ms", "typing_ms", "sleep_ms"))
            if (all(type(v) is int and v >= 0 for v in (native, typing, sleep))
                    and typing + sleep <= native <= wall):
                step.update(native_ms=native, typing_ms=typing, sleep_ms=sleep, launch_overhead_ms=wall - native)
        steps.append(step)
    return report


def _read_fields(cfg, bundle):
    """One read-only ``--fields`` launch under the screen lock (it types nothing, so no idle rule)."""
    held = deskhand._lock()
    try:
        return _launch(cfg, FIELDS_TIMEOUT, ["--fields", bundle])
    finally:
        held.close()


def form_fill_request(store, browser, fields, why, submit=None, out=None, work_id=None):
    cfg = deskhand.config(store.home)
    if cfg is None:
        raise ValueError("Unknown tool: form_fill_request")
    plan = check(store, browser, fields, why, submit, out)
    policy, _ = actpolicy.read(store.home)
    from .store import timestamp
    rid = PREFIX + uuid.uuid4().hex
    record = dict(id=rid, run_id=store.run_id, app=browser, plan=plan, why=why, submit=submit,
                  out=out or "form-%s.png" % rid[len(PREFIX):len(PREFIX) + 8], host=None, state="refused",
                  reason=None, created_at=timestamp())
    try:
        countersign.approver(store)
        reason = deskhand.helper_check(cfg)
    except countersign.NoApprover:
        reason = "no_human"
    if reason is None and deskhand._open_record(store, deskhand._now()) is not None:
        reason = "request_open"
    refusal = {"reason": reason} if reason else None
    if refusal is None:
        try:
            report = _read_fields(cfg, deskhand.BROWSERS[browser]["bundle"])
        except deskhand.Refused as exc:
            refusal = {"reason": exc.reason}
        else:
            if report.get("exit") != 0:
                refusal = {"reason": deskhand._report_reason(report)}
            else:
                refusal, matched = match(report, plan)
                if refusal is None:
                    record.update(plan=matched, host=report["host"])
    if refusal is not None:
        record["plan"] = [{"label": f["label"], "role": None, "value": ""} for f in plan]   # no value kept
        record.update(reason=refusal["reason"], refusal=refusal)
        with store._tx():
            deskhand._save(store, record, "appact.refused")
        return _result(record, **{k: v for k, v in refusal.items() if k != "reason"})
    with store._tx():
        if deskhand._open_record(store, deskhand._now()) is not None:
            record.update(reason="request_open", plan=[dict(f, value="") for f in record["plan"]])
            deskhand._save(store, record, "appact.refused")
            return _result(record)
        record["state"] = "asked"
        owned = work_id if store._find("works", work_id or "") else None
        decision, stop = actpolicy.classify(policy, [submit] if submit else [], host=record["host"],
                                            typed_into=[(f["label"], f["role"]) for f in record["plan"]])
        record["policy"] = {"mode": policy["mode"], "decision": decision, "stop": stop}
        if decision == "refuse":
            approval = countersign.by_policy(store, KIND, rid, action_line(record), fire_args(record), stop, owned)
            record.update(state="refused", reason="stop_" + stop, approval_id=approval["id"],
                          plan=[dict(f, value="") for f in record["plan"]])
            deskhand._save(store, record, "appact.refused")
        elif decision == "auto":
            approval = countersign.by_policy(store, KIND, rid, action_line(record), fire_args(record), None, owned)
            record.update(question_id=None, asked_at=approval["asked_at"], approval_id=approval["id"])
            deskhand._save(store, record, "appact.asked")
            return _result(record, reason="policy_auto", policy="auto", host=record["host"], fields=shown(record))
    if record["state"] == "refused":
        line = _stop_line(store, record, stop, owned)
        return _result(record, policy="stopped", stop=stop, told_human=line is not None)
    body = question_body(store.identity(), record)
    if stop not in (None, "mode"):
        body += "\nIt asks because %s." % actpolicy.REASONS.get(stop, stop)
    approval, question = countersign.ask(store, KIND, rid, action_line(record), fire_args(record), body,
                                         "appact-question-" + rid, work_id,
                                         policy={"mode": policy["mode"], "stop": stop})
    record.update(question_id=question["id"], asked_at=question["created_at"], approval_id=approval["id"])
    with store._tx():
        if deskhand._open_record(store, deskhand._now()) is not None:
            q = store._get("questions", question["id"])
            q.update(status="withdrawn", withdrawn_at=timestamp(), close_reason="form fill request_open")
            store._save("questions", q, "question.withdrawn")
            record.update(state="refused", reason="request_open", plan=[dict(f, value="") for f in record["plan"]])
            deskhand._save(store, record, "appact.refused")
            return _result(record)
        countersign.save(store, approval, "approval.asked")
        deskhand._save(store, record, "appact.asked")
    return _result(record, host=record["host"], fields=shown(record), routed_by=question.get("routed_by"),
                   warning=question.get("warning"))


def _fill_args(record):
    args = ["--fill", deskhand.BROWSERS[record["app"]]["bundle"], "--host", record["host"]]
    for f in record["plan"]:
        args += ["--label", f["label"], "--role", f["role"], "--text", f["value"]]
    return args


def fill_timeout(record):
    return FILL_BASE_S + FILL_PER_CHAR_S * sum(len(f["value"]) for f in record["plan"]) \
        + FILL_PER_FIELD_S * len(record["plan"])


def _field_lines(report):
    """Per filled field, only what the helper may report: label, typed count, replaced, prior length, read-back."""
    lines = []
    for item in report if isinstance(report, list) else []:
        if not isinstance(item, dict):
            continue
        line = {"label": item.get("label") if isinstance(item.get("label"), str) else None}
        for key in ("typed", "prior_len"):
            value = item.get(key)
            line[key] = value if isinstance(value, int) and not isinstance(value, bool) else None
        for key in ("replaced", "read_back_ok"):
            line[key] = item.get(key) is True
        lines.append(line)
    return lines


def _submit(store, record):
    if not record.get("submit"):
        return None
    from . import click
    if not click.enabled(store.home):
        return {"name": record["submit"], "pressed": False, "reason": "no_click_path",
                "explanation": SENTENCES["no_click_path"]}
    return {"name": record["submit"], "pressed": False, "next": "screen_click_request",
            "explanation": "Fields are filled and checked. To submit, call screen_click_request with name \"%s\" "
                           "(it goes through Noteling's guard and this home's act policy)." % record["submit"]}


def _finish(store, record_id, state, reason, extra):
    from .store import timestamp
    with store._tx():
        record = store._get(TABLE, record_id)
        record.update(state=state, reason=reason, finished_at=timestamp(), **extra)
        record["plan"] = [dict(f, value="") for f in record["plan"]]    # the typed values are not kept after a run
        deskhand._save(store, record, "appact." + state)
    return record


def form_fill(store, request):
    cfg = deskhand.config(store.home)
    if cfg is None:
        raise ValueError("Unknown tool: form_fill")
    if not isinstance(request, str) or not ID.match(request):
        raise ValueError("request is a form fill ID (formfill-<32 hex>) from form_fill_request.")
    from .store import timestamp
    with store._tx():
        record = store._find(TABLE, request)
        if record is None:
            raise ValueError("No form fill %s in this home." % request)
        now = deskhand._now()
        if record["state"] == "running":
            if now - deskhand._parse(record["running_at"]) > deskhand.RUN_STALE:
                record.update(state="unknown", reason="unknown", plan=[dict(f, value="") for f in record["plan"]])
                deskhand._save(store, record, "appact.unknown")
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
            record.update(state="expired" if reason == "expired" else "declined", reason=reason,
                          plan=[dict(f, value="") for f in record["plan"]])
            deskhand._save(store, record, "appact." + record["state"])
            return _result(record)
    reason = deskhand.helper_check(cfg)
    if reason is not None:
        return _result(record, reason=reason)
    seconds = deskhand._idle()
    if seconds is None or seconds < deskhand.MIN_IDLE:
        return _result(record, reason="not_idle", idle_s=None if seconds is None else int(seconds))
    try:
        held = deskhand._lock()
    except deskhand.Refused as exc:
        return _result(record, reason=exc.reason)
    try:
        with store._tx():
            record = store._get(TABLE, request)
            if record["state"] != "asked":
                return _result(record, reason="already_used")
            ok, why = countersign.use(store, countersign.get(store, record["approval_id"]), fire_args(record),
                                      deskhand._now())
            if not ok:
                record.update(state="expired" if why == "expired" else "refused", reason=why)
                deskhand._save(store, record, "appact." + record["state"])
                return _result(record)
            record.update(state="running", reason=None, running_at=timestamp(), running_run=store.run_id)
            deskhand._save(store, record, "appact.running")
        return _run(store, cfg, record)
    finally:
        held.close()


def _run(store, cfg, record):
    bundle = deskhand.BROWSERS[record["app"]]["bundle"]
    try:
        seconds = deskhand._idle()
        if seconds is None or seconds < deskhand.MIN_IDLE:
            return _result(_finish(store, record["id"], "failed", "not_idle", {"fields": []}))
        report = _launch(cfg, fill_timeout(record), _fill_args(record))
        if report.get("exit") != 0:
            # f1 GO d1: the helper's refusal names the field index and the fields already filled; passed unchanged.
            reason = deskhand._report_reason(report)
            extra = {"fields": _field_lines(report.get("done"))}
            if isinstance(report.get("field"), int) and not isinstance(report.get("field"), bool):
                extra["field"] = report["field"]
            finished = _finish(store, record["id"], "failed", reason, extra)
            return _result(finished, **extra)
        lines = _field_lines(report.get("fields"))
        if len(lines) != len(record["plan"]) or not all(line["read_back_ok"] for line in lines):
            finished = _finish(store, record["id"], "failed", "value_mismatch", {"fields": lines})
            return _result(finished, fields=lines)
        path = deskhand._out_path(store, record["out"])
        shot = _launch(cfg, deskhand.TIMEOUT, ["--capture", bundle, "--out", path])
        capture, capture_reason = None, None
        if shot.get("exit") != 0:
            capture_reason = deskhand._report_reason(shot)
        else:
            ok, facts = deskhand._check_capture(store, path, shot)
            capture, capture_reason = (facts, None) if ok else (None, "capture_mismatch")
    except Exception as exc:  # noqa: BLE001 - any failure mid-run is final and never retried
        finished = _finish(store, record["id"], "unknown", "unknown", {"error": type(exc).__name__})
        return _result(finished)
    extra = {"fields": lines, "capture": capture}
    if capture_reason:
        extra["capture_reason"] = capture_reason
    finished = _finish(store, record["id"], "done", None, extra)
    return _result(finished, submit=_submit(store, finished), **extra)


def _text(description=""):
    return {"type": "string", "description": description}


TOOLS = [{
    "name": "form_fill_request",
    "description": "Ask to fill text fields on the web page the human already opened and signed into, in Safari or "
                   "Chrome (front window, front tab), by each field's visible label. "
                   f"Group independent, authorized fields on the same form in one request (up to {MAX_FIELDS}), "
                   f"then one approved form_fill: separate fills can each reset the {deskhand.MIN_IDLE}s idle gate. "
                   "Keep dependent edits separate; never split to evade policy. Reads the page's fields now "
                   "(nothing typed) and refuses unless every label names exactly one visible, enabled text field and "
                   "the page shows no password field. Never types into a password field and never signs in. This "
                   "home's act policy decides: by default no question (call form_fill next); a password or sign-in "
                   "field label asks the human; a payment-like submit refuses. What you type is never word-checked.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["browser", "fields", "why"],
                    "properties": {
                        "browser": {"type": "string", "enum": ["safari", "chrome"]},
                        "fields": {"type": "array", "minItems": 1, "maxItems": MAX_FIELDS, "items": {
                            "type": "object", "additionalProperties": False, "required": ["label", "value"],
                            "properties": {
                                "label": _text("The field's exact visible label, e.g. \"Short description\"."),
                                "value": _text("What to type (0-2000 characters; a line break only in a text "
                                               "area). An empty value clears the field."),
                            }}},
                        "why": _text("One line (≤200 chars) the human sees: why."),
                        "submit": _text("Optional: the submit control's exact name. form_fill doesn't press it; "
                                        "it tells you how (screen_click_request)."),
                        "out": _text("Optional: a new .png path in your workspace for the window capture."),
                        "work_id": _text("Optional: your work that waits on the human's answer."),
                    }},
}, {
    "name": "form_fill",
    "description": "Run an approved form_fill_request once, only when nobody has used this Mac's keyboard or mouse "
                   "for " + deskhand.IDLE_WORDS + ". Types each value, reads it back (a mismatch stops before the next "
                   "field), then captures the browser window into your workspace (path and sha256 in the result; "
                   "send it with message_send image=...). The result has, per field, the label, characters typed, "
                   "whether an old value was replaced (its length only) and the read-back. Never retried.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["request"], "properties": {
        "request": _text("The form fill ID from form_fill_request."),
    }},
}]
NAMES = {t["name"] for t in TOOLS}
MUTATIONS = set(NAMES)


def call(store, name, arguments):
    trace = {"start_ms": _ms(), "steps": []}
    token = _steps.set(trace["steps"])
    try:
        tool = form_fill_request if name == "form_fill_request" else form_fill
        result = tool(store, **arguments)
        trace["end_ms"] = _ms()
        return dict(result, timing=trace)
    finally:
        _steps.reset(token)
