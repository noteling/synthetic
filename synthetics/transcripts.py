"""#172 slice 2: the caption files real meeting tools export (WebVTT from Zoom and Teams, SubRip .srt), turned into
speech lines for floor import (docs/floor.md "Import"). Pure functions: text in, [(t, text)] out, no I/O.

Codex rulings (event-ffbd4b78, 12-04):
1. The parser is picked by the file's extension first and its content second. When the two disagree the file is
   refused with the reason; nothing guesses.
2. Speakers: a Teams ``<v Name>`` voice tag becomes ``Name: text``; a Zoom ``Name: text`` cue stays as it is.
   Either way the name is unverified text inside ``text``, never a journal speaker.
3. A cue's text lines are joined into one line; ``t`` is the source line number of the cue's first text line, so
   a citation still points into the original file.
4. Header, NOTE, STYLE and REGION blocks, cue numbers, timing lines, inline tags (``<c>``, ``<i>``, ``<b>``,
   ``<u>``, ``<lang>``, ``<ruby>``, ``<rt>``, ``<font>``, timestamps) are dropped; character references are
   decoded. Cue timing is not carried (no new journal field in v1).
5. Plain text is untouched: ``.txt`` and every other extension keep the slice-1 reader byte for byte.
A block that is not a well-formed cue (no timing line where one must be, a timing line that does not parse) makes
the whole file refused, never half imported.
"""
from __future__ import annotations

import html
import re

TXT, VTT, SRT = "txt", "vtt", "srt"
EXTENSIONS = {".vtt": VTT, ".srt": SRT}

_VTT_TIME = r"(?:\d{2,}:)?[0-5]\d:[0-5]\d\.\d{3}"
VTT_TIMING = re.compile(r"^%s[ \t]+-->[ \t]+%s(?:[ \t].*)?$" % (_VTT_TIME, _VTT_TIME))
_SRT_TIME = r"\d{1,3}:[0-5]?\d:[0-5]?\d[,.]\d{1,3}"
SRT_TIMING = re.compile(r"^[ \t]*%s[ \t]*-->[ \t]*%s(?:[ \t].*)?$" % (_SRT_TIME, _SRT_TIME))
_SRT_INDEX = re.compile(r"^[ \t]*\d+[ \t]*$")
_VTT_HEADER = re.compile(r"^WEBVTT(?:[ \t].*)?$")
_VTT_SKIP = re.compile(r"^(?:NOTE|STYLE|REGION)(?:[ \t].*)?$")
_TAG = re.compile(r"<[^>]*>")
_VOICE = re.compile(r"<v(?:\.[^ \t>]*)?[ \t]+([^>]*)>")
_SPACE = re.compile(r"[ \t]+")


class TranscriptError(ValueError):
    def __init__(self, code, message):
        super().__init__("%s: %s" % (code, message))
        self.code = code


def _lines(text):
    """[(number, line)] as the slice-1 reader numbers them: split on \\n, a trailing \\r removed."""
    return [(n, line.rstrip("\r")) for n, line in enumerate(text.split("\n"), 1)]


def sniff(text):
    """The format the content shows: vtt (a WEBVTT first line), srt (a cue number then an SRT timing line as the
    first two non-blank lines) or txt."""
    lines = [line for _, line in _lines(text) if line.strip()]
    if lines and _VTT_HEADER.match(lines[0]):
        return VTT
    if len(lines) >= 2 and _SRT_INDEX.match(lines[0]) and SRT_TIMING.match(lines[1]):
        return SRT
    return TXT


def choose(name, text):
    """Ruling 1: the format named by the extension (.vtt, .srt; anything else is plain text), checked against the
    content. A disagreement raises format_mismatch with both."""
    lower = str(name).lower()
    claimed = next((fmt for ext, fmt in EXTENSIONS.items() if lower.endswith(ext)), TXT)
    seen = sniff(text)
    if claimed != seen:
        what = {TXT: "plain text", VTT: "a WebVTT file", SRT: "an SRT file"}
        raise TranscriptError("format_mismatch", "the file name says %s but the content is %s; rename it to match "
                                                 "(.vtt, .srt, or .txt for plain text)" % (what[claimed], what[seen]))
    return claimed


def _blocks(numbered):
    """Blank-line separated blocks of [(number, line)]."""
    block = []
    for number, line in numbered:
        if line.strip():
            block.append((number, line))
        elif block:
            yield block
            block = []
    if block:
        yield block


def _clean(fragment):
    return _SPACE.sub(" ", html.unescape(_TAG.sub("", fragment))).strip()


def _vtt_payload(payload):
    """Ruling 2/3/4: one line from a cue's text lines. A voice tag opens ``Name: ``; a later, different voice in the
    same cue opens its own ``Name: ``."""
    parts, voice = [], None
    for _, line in payload:
        pos = 0
        for match in _VOICE.finditer(line):
            before = _clean(line[pos:match.start()])
            if before:
                parts.append(before)
            name = _clean(match.group(1))
            if name and name != voice:
                parts.append(name + ":")
                voice = name
            pos = match.end()
        rest = _clean(line[pos:])
        if rest:
            parts.append(rest)
    text = " ".join(parts)
    # A voice with no words after it says nothing.
    return "" if voice is not None and text == voice + ":" else text


def parse_vtt(text):
    """[(t, text)] for a WebVTT file: the header block, NOTE/STYLE/REGION blocks and empty cues are dropped."""
    blocks = list(_blocks(_lines(text)))
    if not blocks or not _VTT_HEADER.match(blocks[0][0][1]):
        raise TranscriptError("bad_transcript", "a WebVTT file must start with a WEBVTT line")
    blocks.pop(0)                                       # WEBVTT and its header lines (Kind:, Language:)
    out = []
    for block in blocks:
        first = block[0][1]
        if _VTT_SKIP.match(first):
            continue
        if "-->" in first:
            timing, payload = block[0], block[1:]
        elif len(block) > 1 and "-->" in block[1][1]:
            timing, payload = block[1], block[2:]       # a cue identifier (Zoom's number, Teams' GUID) dropped
        else:
            raise TranscriptError("bad_transcript", "line %d starts a block that is not a WebVTT cue (no timing line)"
                                  % block[0][0])
        if not VTT_TIMING.match(timing[1].strip()):
            raise TranscriptError("bad_transcript", "line %d is not a WebVTT timing line" % timing[0])
        line = _vtt_payload(payload)
        if line:
            out.append((payload[0][0], line))
    return out


def parse_srt(text):
    """[(t, text)] for a SubRip file: cue numbers and timing lines dropped, tags removed, empty cues skipped."""
    out = []
    for block in _blocks(_lines(text)):
        if len(block) < 2 or not _SRT_INDEX.match(block[0][1]) or not SRT_TIMING.match(block[1][1]):
            raise TranscriptError("bad_transcript", "line %d starts a block that is not an SRT cue (a number, then "
                                                    "a timing line)" % block[0][0])
        payload = block[2:]
        line = " ".join(part for part in (_clean(l) for _, l in payload) if part)
        if line:
            out.append((payload[0][0], line))
    return out


PARSERS = {VTT: parse_vtt, SRT: parse_srt}
