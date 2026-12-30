"""Act policy ("Free hand", P0 r1, Codex GO event-217a14cc + O1 ruling event-ba9bf3f8): an employee's clicks and app
acts need no question by default; a short list of stops refuses or asks. See docs/act-policy.md.

Per home, in ``act-policy.json`` (owner-only CLI ``synthetics act-policy``; absent = DEFAULTS):

    {"mode": "auto", "stops": {"pay": "refuse", "credentials": "ask", "send": "off", "destructive": "off"},
     "excluded_hosts": []}

mode ``auto``: a request makes no question unless a stop matches. mode ``ask``: every act asks, exactly as before
this policy (the revoke). An unreadable or invalid file fails closed: mode ``ask``, and ``doctor`` names it.

``classify`` decides one act on its names and press labels (never on typed text, d11), in this order: excluded host (refuse) -> pay -> credentials -> send -> destructive ->
Noteling's guard said "confirm" with no word above (ask) -> auto. A stop set to "off" lets its words through.

Scope (David's constraint, event-61c231c5 via Codex): the policy covers only acts the ENGINE performs
(screen_click, app_act, form_fill, form_prepare). It reads nothing but its own act-policy.json; it never reads, blocks or inspects the owner's
channel adapter, brain-config, Keychain or SSO.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata

FILE = "act-policy.json"
MODES = ("auto", "ask")
ACTIONS = ("refuse", "ask", "off")
STOP_NAMES = ("pay", "credentials", "send", "destructive")
DEFAULTS = {"mode": "auto", "stops": {"pay": "refuse", "credentials": "ask", "send": "off", "destructive": "off"},
            "excluded_hosts": []}
HOST_MAX = 50
HOST = re.compile(r"(\[[0-9a-f:]+\]|[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*)(:[0-9]{1,5})?\Z")

# Whole words (case-insensitive, any whitespace inside phrases), matched on NFKC text.
# O3 (memory-42b0b6fa): pay refuses on these; book/reserve ask once (same path as credentials).
PAY_WORDS = ("pay", "purchase", "buy", "checkout", "check out", "order", "place order", "donate", "subscribe",
             "transfer")
PAY_ASK_WORDS = ("book", "reserve")
CREDENTIAL_WORDS = ("log in", "login", "sign in", "signin", "sign up", "signup", "sign", "password", "passcode",
                    "forgot", "continue with", "create account", "verify", "2fa")
# O1: send/reply/post/submit. Departure (named in the freeze): the other pre-policy refuse words approve, accept,
# agree, confirm and place go here (they commit a choice, like submit), and reject goes to destructive.
SEND_WORDS = ("send", "reply", "reply all", "post", "publish", "submit", "share", "comment", "tweet", "approve",
              "accept", "agree", "confirm", "place")
DESTRUCTIVE_WORDS = ("delete", "remove", "discard", "unsubscribe", "reject")
SECURE_ROLES = ("AXSecureTextField",)

REASONS = {
    "unmute": "unmuting can share your microphone audio with other participants",
    "pay": "payments are a hard stop",
    "pay_ask": "it looks like booking or reserving something",
    "credentials": "it looks like signing in or a password",
    "send": "it sends or commits something, and this home asks for those",
    "destructive": "it deletes or removes something, and this home asks for those",
    "confirm": "Noteling marks this control as one that needs confirmation",
    "excluded_host": "this site is on the owner's excluded list",
}


def _pattern(words):
    return re.compile(r"(?<![A-Za-z0-9])(%s)(?![A-Za-z0-9])"
                      % "|".join(r"\s+".join(re.escape(p) for p in w.split()) for w in words), re.IGNORECASE)


PATTERNS = (("pay", _pattern(PAY_WORDS)), ("pay_ask", _pattern(PAY_ASK_WORDS)),
            ("credentials", _pattern(CREDENTIAL_WORDS)), ("send", _pattern(SEND_WORDS)),
            ("destructive", _pattern(DESTRUCTIVE_WORDS)))


class PolicyError(ValueError):
    """act-policy.json is not a valid policy. Reading fails closed (mode ask)."""


def path(home):
    return os.path.join(str(home), FILE)


def validate(data):
    """The full policy (defaults filled in) from a parsed file, or PolicyError. Unknown keys and values are errors."""
    if not isinstance(data, dict) or set(data) - {"mode", "stops", "excluded_hosts"}:
        raise PolicyError("act-policy.json is an object with only mode, stops and excluded_hosts.")
    mode = data.get("mode", DEFAULTS["mode"])
    if mode not in MODES:
        raise PolicyError("mode is one of %s." % ", ".join(MODES))
    stops = data.get("stops", {})
    if not isinstance(stops, dict) or set(stops) - set(STOP_NAMES):
        raise PolicyError("stops names only %s." % ", ".join(STOP_NAMES))
    if any(v not in ACTIONS for v in stops.values()):
        raise PolicyError("each stop is one of %s." % ", ".join(ACTIONS))
    hosts = data.get("excluded_hosts", [])
    if (not isinstance(hosts, list) or len(hosts) > HOST_MAX
            or not all(isinstance(h, str) and HOST.match(h) for h in hosts)):
        raise PolicyError("excluded_hosts is a list of at most %d lowercase host names." % HOST_MAX)
    return {"mode": mode, "stops": dict(DEFAULTS["stops"], **stops), "excluded_hosts": sorted(set(hosts))}


def read(home):
    """(policy, error). No file: (DEFAULTS, None). Unreadable or invalid: (mode ask, reason) - fails closed."""
    try:
        with open(path(home), encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return validate({}), None
    except (OSError, ValueError) as exc:
        return dict(validate({}), mode="ask"), "unreadable: %s" % type(exc).__name__
    try:
        return validate(data), None
    except PolicyError as exc:
        return dict(validate({}), mode="ask"), str(exc)


def write(home, policy):
    """Owner-only (the CLI calls authority.owner_only first). Validates, then writes 0600 atomically."""
    from pathlib import Path
    from .byline import _atomic_write
    policy = validate(policy)
    _atomic_write(Path(path(home)), json.dumps(policy, indent=2, sort_keys=True) + "\n", 0o600)
    return policy


def category(text):
    """The first word category a name or press label falls in (pay, pay_ask, credentials, send, destructive), or
    None. Never called on typed text (d11)."""
    text = unicodedata.normalize("NFKC", text or "")
    for name, pattern in PATTERNS:
        if pattern.search(text):
            return name
    return None


def classify(policy, texts, host=None, guard=None, role=None, typed_into=()):
    """One act's decision: (action, stop). action is auto | ask | refuse; stop names why (None for auto).

    texts: every name and press label the act involves, never typed text (d11, Codex event-19918938: ticket text
    like "please order more paper" must not refuse or ask). host: the web page's host (clicks). guard: Noteling's
    class of the control (safe | confirm). role: the target's AX role, when known. typed_into: (label, role) of each
    field text is typed into, when known; only the credentials stop looks at it (a secure field, or a label with a
    credentials word, asks). Every engine path that presses or types MUST call this before acting (a test pins
    each call)."""
    if policy["mode"] == "ask":
        return "ask", "mode"
    if host and host.lower() in policy["excluded_hosts"]:
        return "refuse", "excluded_host"
    found = [category(t) for t in texts]
    stops = policy["stops"]
    if "pay" in found and stops["pay"] != "off":
        return stops["pay"], "pay"
    if "pay_ask" in found and stops["pay"] != "off":
        return "ask", "pay_ask"
    secret = role in SECURE_ROLES or "credentials" in found or any(
        r in SECURE_ROLES or category(label) == "credentials" for label, r in typed_into)
    if secret and stops["credentials"] != "off":
        return stops["credentials"], "credentials"
    for name in ("send", "destructive"):
        if name in found and stops[name] != "off":
            return stops[name], name
    if guard == "confirm" and not any(found):
        return "ask", "confirm"     # O1: any other confirm-class control asks once
    return "auto", None


def summary(policy, error=None):
    """`act-policy show` and doctor: the effective policy and whether the file is valid."""
    return dict(policy, valid=error is None, error=error)
