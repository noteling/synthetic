"""Calendar decisions on visible rows and one opened event, never page instructions."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timezone, datetime
from zoneinfo import ZoneInfo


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
_ROUTE = re.compile(r"zoom\.us/(?:j|my|wc|s|w|webinar)/", re.I | re.ASCII)
_NAMES = {"join", "join meeting", "join zoom meeting", "join with zoom", "join zoom"}


def zoom_target(text, anchors):
    """Only worker-internal. Caller supplies visible detail text and (name, href)."""
    targets = set()
    # A second route may lack a token boundary (e.g. "Backup:https:...")
    # or use a personal room. Never silently prefer the supported URL.
    routes = len(_ROUTE.findall(text))
    for token in _TOKEN.findall(text):
        url = token.rstrip(".,;)")
        match = _JOIN.fullmatch(url)
        if match:
            targets.add(ZoomTarget(*match.groups()))
            routes -= 1
    if routes:
        return "unsupported", None
    for name, href in anchors:
        label = " ".join(name.split())
        match = _JOIN.fullmatch(href)
        if label.casefold() in _NAMES or _ROUTE.search(label):
            if not match or (label.casefold() not in _NAMES and label != href):
                return "unsupported", None
            targets.add(ZoomTarget(*match.groups()))
        elif _ROUTE.search(href):
            return "unsupported", None
    if not targets:
        return "missing", None
    if len(targets) != 1:
        return "ambiguous", None
    return "found", targets.pop()


# English Google Calendar Schedule candidate grammar. Use the configured
# display zone (not the host default) and never infer missing years or AM/PM.
_MONTHS = ("January February March April May June July August September "
           "October November December").split()
_DAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
_DATE = re.compile(r"\b(?:(" + "|".join(_DAYS) + r"),? )?(" + "|".join(_MONTHS)
                   + r") ([0-9]{1,2}), ([0-9]{4})\b")
_CLOCK = r"([0-9]{1,2})(?::([0-9]{2}))? *(am|pm)?"
_RANGE = re.compile(r"^(cancell?ed: )?" + _CLOCK +
                    r" *(?:to|[-–]) *" + _CLOCK + r" *,", re.I | re.ASCII)


def _clock(hour, minute, period):
    h, m = int(hour), int(minute or 0)
    if period and 1 <= h <= 12 and m < 60:
        return h % 12 + (12 if period.lower() == "pm" else 0), m
    if not period and minute and h < 24 and m < 60:
        return h, m
    raise ValueError("Unsupported calendar clock.")


def schedule(labels, zone_name):
    """Parse every visible chip or refuse the batch. Never return event text."""
    zone = ZoneInfo(zone_name)
    rows = []
    for index, raw in enumerate(labels):
        label = " ".join(raw.split())
        if label.lower().startswith("all day,"):
            continue
        times = _RANGE.match(label)
        dates = _DATE.findall(label)
        if (not times or len(dates) != 1 or bool(times[4]) != bool(times[7])
                or re.search(r"\bcancell?ed\b", label[times.end():], re.I)):
            raise ValueError("Unsupported schedule label.")
        weekday, month, day, year = dates[0]
        h, m = _clock(*times.groups()[1:4])
        _clock(*times.groups()[4:])
        local = datetime(int(year), _MONTHS.index(month) + 1, int(day), h, m)
        if weekday and _DAYS[local.weekday()] != weekday:
            raise ValueError("Inconsistent calendar date.")
        rows.append(Appointment(wall_time(local, zone), index, bool(times[1])))
    return rows
