"""Calendar decisions on visible rows and one opened event, never page instructions."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timezone, datetime


@dataclass(frozen=True)
class Appointment:
    start: datetime
    index: int
    cancelled: bool = False


def wall_time(local, zone):
    """Resolve only unique local times: neither a DST gap nor a repeated hour."""
    if local.tzinfo is not None:
        raise ValueError("Expected local wall clock.")
    candidates = {local.replace(tzinfo=zone, fold=i).astimezone(timezone.utc)
                  for i in (0, 1)}
    valid = [t for t in candidates if t.astimezone(zone).replace(tzinfo=None) == local]
    if len(valid) != 1:
        raise ValueError("Uncertain local time.")
    return valid[0]


def _utc(t):
    if t.utcoffset() is None:
        raise ValueError("Missing calendar timezone.")
    return t.astimezone(timezone.utc)


def next_event(rows, now):
    """Never skip a nearer meeting just because a later one has a link."""
    now = _utc(now)
    upcoming = {}
    for row in rows:
        if not row.cancelled:
            start = _utc(row.start)
            if start >= now:
                upcoming.setdefault(start, []).append(row)
    if not upcoming:
        return "none_visible", None
    first = upcoming[min(upcoming)]
    return ("found", first[0]) if len(first) == 1 else ("ambiguous", None)


@dataclass(frozen=True, repr=False)
class ZoomTarget:
    number: str
    password: str | None


# Narrow supported shape for the native handoff. No redirects, custom rooms,
# tracking/query extras or arbitrary URI components.
_JOIN = re.compile(
    r"(?i:https://(?:[a-z0-9][a-z0-9-]{0,62}\.)*zoom\.us)/j/"
    r"([0-9]{9,11})(?:\?pwd=([a-zA-Z0-9_-]{1,128}))?", re.ASCII)
_TOKEN = re.compile(r"""(?:^|[\s(<"'])((?i:https?://)[^\s<>"']+)""")
_NAMES = {"join", "join meeting", "join zoom meeting", "join with zoom", "join zoom"}


def zoom_target(text, anchors):
    """Only worker-internal. Caller supplies visible detail text and (name, href)."""
    targets = set()
    for token in _TOKEN.findall(text):
        url = token.rstrip(".,;)")
        match = _JOIN.fullmatch(url)
        if match:
            targets.add(ZoomTarget(*match.groups()))
        elif "zoom.us/j/" in url.lower():
            return "unsupported", None
    for name, href in anchors:
        label = " ".join(name.split())
        match = _JOIN.fullmatch(href)
        if label.casefold() in _NAMES or "zoom.us/j/" in label.lower():
            if not match or (label.casefold() not in _NAMES and label != href):
                return "unsupported", None
            targets.add(ZoomTarget(*match.groups()))
        elif "zoom.us/j/" in href.lower():
            return "unsupported", None
    if not targets:
        return "missing", None
    if len(targets) != 1:
        return "ambiguous", None
    return "found", targets.pop()
