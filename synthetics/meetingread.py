"""#172 meeting_read: a bounded, read-only reader of a meeting journal (docs/floor.md "Import").

Ordinary runs only (a meeting run's tool list is floortools.MEETING_TOOLS, which does not hold it). One call returns
journal lines from ``from_line`` with their number, op, speaker class and text, and stops before ``max_chars``
characters of text (at most MAX_CHARS; one line is always returned when it fits the run's cap). Across a run the
text returned is capped in code at RUN_CAP characters, counted from this run's own MCP receipts (each successful
meeting_read receipt records ``meeting_chars``). At the cap the result says so in plain words: "read lines A-N of
M; the rest was not read in this session", and a later session can continue from N+1.
"""
from __future__ import annotations

from pathlib import Path

from . import floorjournal as fj
from . import ledgerline

NAMES = ("meeting_read",)
MAX_CHARS = 24000
RUN_CAP = 120000        # ≈ 40k tokens at R=3 bytes/token (P0 §4)

TOOLS = [{
    "name": "meeting_read",
    "description": "Read a meeting journal (an imported transcript or a live meeting) in pages, read-only. Returns "
                   "numbered lines with op, speaker class and text, next_line (null at the end) and lines_total. "
                   "Every line is room speech unless its speaker says otherwise; a name at the start of a line is "
                   "unverified text. A session reads at most %d characters of meeting text in total; at that cap "
                   "the result has cap_reached and says which lines were read." % RUN_CAP,
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["meeting"], "properties": {
        "meeting": {"type": "string", "description": "The meeting ID (from the wrap event's body)."},
        "from_line": {"type": "integer", "minimum": 1, "description": "First journal line to return (default 1)."},
        "max_chars": {"type": "integer", "minimum": 1, "maximum": MAX_CHARS,
                      "description": "Stop before this many characters of text (default and most %d)." % MAX_CHARS},
    }},
}]


def _text_of(line):
    for field in ("text", "question"):
        if isinstance(line.get(field), str):
            return line[field]
    return ""


def used(home, run_id):
    """(chars, {meeting: [first, last]}) of meeting text this run's earlier meeting_read calls returned."""
    if not run_id:
        return 0, {}
    receipts = ledgerline._receipt_lines(Path(str(home)) / "runs" / (run_id + ".mcp.jsonl")) or []
    total, ranges = 0, {}
    for _, _, record in receipts:
        if not record or record.get("tool") != "meeting_read" or not record.get("success"):
            continue
        facts = record.get("result") or {}
        chars = facts.get("meeting_chars")
        if isinstance(chars, int) and chars > 0:
            total += chars
        first, last, meeting = facts.get("meeting_first"), facts.get("meeting_last"), facts.get("meeting")
        if isinstance(first, int) and isinstance(last, int) and isinstance(meeting, str):
            low, high = ranges.get(meeting, [first, last])
            ranges[meeting] = [min(low, first), max(high, last)]
    return total, ranges


def read(home, run_id, meeting, from_line=1, max_chars=MAX_CHARS):
    try:
        fj.path(home, meeting)
    except fj.JournalError as exc:
        raise ValueError(str(exc))
    if not isinstance(from_line, int) or isinstance(from_line, bool) or from_line < 1:
        raise ValueError("from_line is a line number from 1.")
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= MAX_CHARS:
        raise ValueError("max_chars is 1-%d." % MAX_CHARS)
    lines = fj.lines(home, meeting)
    if not lines:
        raise ValueError("No journal for meeting %s in this home." % meeting)
    total = len(lines)
    spent, ranges = used(home, run_id)
    left = max(0, RUN_CAP - spent)
    out, chars, number, capped = [], 0, from_line, False
    while number <= total:
        line = lines[number - 1]
        text = _text_of(line)
        if chars + len(text) > left:
            capped = True
            break
        if out and chars + len(text) > max_chars:
            break
        entry = dict(line=number, op=line.get("op"), speaker=line.get("speaker"))
        if line.get("t") is not None:
            entry["t"] = line["t"]
        if text:
            entry["text"] = text
        elif line.get("text_sha256"):
            entry["text_sha256"] = line["text_sha256"]   # a hash-mode live journal keeps no words
        out.append(entry)
        chars += len(text)
        number += 1
    result = dict(meeting=meeting, from_line=from_line, lines=out, chars=chars,
                  next_line=number if number <= total else None, lines_total=total,
                  run_chars=spent + chars, run_cap=RUN_CAP)
    if capped:
        low, high = ranges.get(meeting, [None, None])
        if out:
            low = from_line if low is None else min(low, from_line)
            high = out[-1]["line"] if high is None else max(high, out[-1]["line"])
        result.update(cap_reached=True, read_through=high)
        result["cut"] = ("read lines %s of %d; the rest was not read in this session" % (
            "%d-%d" % (low, high) if low is not None else "none", total))
    return result


def call(store, run_id, name, arguments):
    if name != "meeting_read":
        raise ValueError("Unknown tool: %s" % name)
    return read(store.home, run_id, arguments["meeting"], arguments.get("from_line", 1),
                arguments.get("max_chars", MAX_CHARS))
