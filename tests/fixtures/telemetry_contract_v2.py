"""Ingest contract v1 and v2: strict envelope and per-type data schemas (docs/contract.md).

v2 = v1 + the type employee.health + run.ended data.failure (Now v2). The server accepts both side by side;
a field or type of v2 under "v": 1 is rejected like any unknown field.

Unknown fields are rejected at every level: this is the server half of the "no bodies" rule.
Over-cap text is rejected, never truncated. Timestamps are normalised to fixed-width UTC
(YYYY-MM-DDTHH:MM:SS.ffffffZ) so they compare correctly as strings.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone

VERSION = 1  # the first contract; VERSIONS lists every one the server accepts
VERSIONS = (1, 2)
ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|\+00:00)$")
MAX_LIST = 50


class ContractError(ValueError):
    """A permanent reject: the client logs it and moves past the line."""

    retry = False

    def __init__(self, message, event_id=None):
        ValueError.__init__(self, message)
        self.event_id = event_id


def normalize_ts(value):
    """RFC 3339 UTC string -> fixed-width form; raises ValueError."""
    if not isinstance(value, str) or not TS_RE.match(value):
        raise ValueError("not RFC 3339 UTC")
    text = value[:-1] if value.endswith("Z") else value[:-6]
    fmt = "%Y-%m-%dT%H:%M:%S.%f" if "." in text else "%Y-%m-%dT%H:%M:%S"
    parsed = datetime.strptime(text, fmt)
    return parsed.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def format_ts(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_ts(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


# Field specs. kind: id | ts | text | int | number | bool | enum | list | object | data
def F(kind, required=True, **opts):
    spec = dict(opts)
    spec["kind"] = kind
    spec["required"] = required
    return spec


def opt(kind, **opts):
    return F(kind, required=False, **opts)


EVIDENCE_ITEM = {
    "level": F("enum", values=("attempted", "observed", "verified", "override")),
    "kind": F("enum", values=("pr", "commit", "check", "answer", "file", "url", "other")),
    "ref": F("text", max=300),
    "note": opt("text", max=200, min=0),
}

DATA_SCHEMAS = {
    "employee.seen": {
        "name": F("text", max=120),
        "role": opt("text", max=120, min=0),
        "kind": F("enum", values=("employee", "human")),
    },
    "work.upsert": {
        "work_id": F("id"),
        "title": F("text", max=200),
        "status": F("enum", values=("ready", "waiting", "done", "cancelled")),
        "kind": F("enum", values=("assignment", "routine")),
        "priority": opt("int"),
        "waiting_for": opt("text", max=300, min=0),
        "wake_at": opt("ts"),
        "waiting_on": opt("list", item=F("id")),
        "assigned_by": opt("id"),
        "updated_at": F("ts"),
    },
    "work.evidence": {
        "work_id": F("id"),
        "items": F("list", item=F("object", fields=EVIDENCE_ITEM), min=1),
    },
    "run.started": {
        "run_id": F("id"),
        "started_at": F("ts"),
        "work_ids": opt("list", item=F("id")),
    },
    "run.ended": {
        "run_id": F("id"),
        "started_at": F("ts"),
        "ended_at": F("ts"),
        "outcome": F("enum", values=("finished", "failed", "interrupted")),
        "cost_usd": opt("number", min=0),
        "work_ids": F("list", item=F("id")),
        "attribution": F("enum", values=("recorded", "inferred", "none")),
    },
    "question.opened": {
        "question_id": F("id"),
        "to": F("id"),
        "to_kind": F("enum", values=("human", "employee", "system")),
        "work_id": opt("id"),
        "asked_at": F("ts"),
    },
    "question.closed": {
        "question_id": F("id"),
        "outcome": F("enum", values=("answered", "closed", "withdrawn")),
        "closed_at": F("ts"),
    },
}

FAILURES = ("provider_quota", "provider_outage", "provider_auth", "host_slept", "timeout", "error")
PAUSED = {
    "reason": F("enum", values=("daily_limit", "provider", "recent_failures", "host_slept", "other")),
    "kind": opt("enum", values=("quota", "outage", "auth", "slept")),
    "until": opt("ts"),
}

# v2: every v1 type unchanged, run.ended gains `failure`, and the new type employee.health (counts, enums and
# timestamps only: no text field, so no body can travel in it).
DATA_SCHEMAS_V2 = dict(DATA_SCHEMAS)
DATA_SCHEMAS_V2["run.ended"] = dict(DATA_SCHEMAS["run.ended"], failure=opt("enum", values=FAILURES))
DATA_SCHEMAS_V2["employee.health"] = {
    "alive": opt("bool"),
    "alive_how": F("enum", values=("pid", "none")),
    "paused": opt("object", fields=PAUSED),
    "inbox_pending": F("int", min=0),
    "inbox_oldest_at": opt("ts"),
    "observed_at": F("ts"),
}
SCHEMAS = {1: DATA_SCHEMAS, 2: DATA_SCHEMAS_V2}


def _envelope(schemas):
    return {
        "v": F("int"),
        "id": F("id"),
        "type": F("enum", values=tuple(sorted(schemas))),
        "occurred_at": F("ts"),
        "source": F("id"),
        "seq": opt("int", min=0),
        "employee": F("id"),
        "data": F("data"),
    }


ENVELOPE = _envelope(DATA_SCHEMAS)
ENVELOPES = {v: _envelope(schemas) for v, schemas in SCHEMAS.items()}


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _check(value, spec, path):
    kind = spec["kind"]
    if kind == "id":
        if not isinstance(value, str) or not ID_RE.match(value):
            raise ContractError("schema: %s has a bad format" % path)
        return value
    if kind == "ts":
        try:
            return normalize_ts(value)
        except ValueError:
            raise ContractError("schema: %s is not an RFC 3339 UTC timestamp" % path)
    if kind == "text":
        if not isinstance(value, str):
            raise ContractError("schema: %s must be string" % path)
        low = spec.get("min", 1)
        if len(value) < low:
            raise ContractError("schema: %s shorter than %d" % (path, low))
        if len(value) > spec["max"]:
            raise ContractError("schema: %s longer than %d" % (path, spec["max"]))
        return value
    if kind == "int":
        if not _is_int(value):
            raise ContractError("schema: %s must be integer" % path)
        if "min" in spec and value < spec["min"]:
            raise ContractError("schema: %s below %s" % (path, spec["min"]))
        return value
    if kind == "number":
        if not (_is_int(value) or isinstance(value, float)):
            raise ContractError("schema: %s must be number" % path)
        if not math.isfinite(value):
            raise ContractError("schema: %s must be finite" % path)
        if "min" in spec and value < spec["min"]:
            raise ContractError("schema: %s below %s" % (path, spec["min"]))
        return float(value)
    if kind == "bool":
        if not isinstance(value, bool):
            raise ContractError("schema: %s must be true or false" % path)
        return value
    if kind == "enum":
        if value not in spec["values"]:
            raise ContractError("schema: %s not in %s" % (path, "|".join(spec["values"])))
        return value
    if kind == "list":
        if not isinstance(value, list):
            raise ContractError("schema: %s must be a list" % path)
        if len(value) > MAX_LIST:
            raise ContractError("schema: %s has more than %d items" % (path, MAX_LIST))
        if len(value) < spec.get("min", 0):
            raise ContractError("schema: %s has fewer than %d items" % (path, spec["min"]))
        return [_check(item, spec["item"], "%s[%d]" % (path, i)) for i, item in enumerate(value)]
    if kind == "data":
        if not isinstance(value, dict):
            raise ContractError("schema: %s must be an object" % path)
        return value  # checked against the type's schema next
    if kind == "object":
        if not isinstance(value, dict):
            raise ContractError("schema: %s must be an object" % path)
        return _check_fields(value, spec["fields"], path + ".")
    raise AssertionError(kind)


def _check_fields(obj, fields, prefix):
    for key in obj:
        if key not in fields:
            raise ContractError("schema: unknown field %s%s" % (prefix, key))
    out = {}
    for key, spec in fields.items():
        if key not in obj:
            if spec["required"]:
                raise ContractError("schema: missing %s%s" % (prefix, key))
            out[key] = None  # absent == null: one canonical payload, and every reader may index the key
            continue
        value = obj[key]
        if value is None:
            if spec["required"]:
                raise ContractError("schema: missing %s%s" % (prefix, key))
            out[key] = None
            continue
        out[key] = _check(value, spec, prefix + key)
    return out


def validate_line(text):
    """Parse and validate one NDJSON line. Returns the normalised envelope or raises ContractError."""
    try:
        obj = json.loads(text)
    except ValueError as exc:
        raise ContractError("json: %s" % exc)
    if not isinstance(obj, dict):
        raise ContractError("schema: envelope must be an object")
    event_id = obj.get("id") if isinstance(obj.get("id"), str) else None
    version = obj.get("v")
    if not (_is_int(version) and version in VERSIONS):
        raise ContractError("unsupported version", event_id)
    try:
        env = _check_fields(obj, ENVELOPES[version], "")
        env["data"] = _check_fields(obj["data"], SCHEMAS[version][env["type"]], "data.")
    except ContractError as exc:
        exc.event_id = event_id
        raise
    return env


def canonical(event):
    return json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def payload_sha256(event):
    return hashlib.sha256(canonical(event).encode("utf-8")).hexdigest()
