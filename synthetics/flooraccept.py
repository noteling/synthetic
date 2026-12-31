"""MTG Floor F3: the gate (docs/floor.md F3). `floor_accept` turns an issued meeting promise into a work;
`floor verify RUN` reports what a wrap session recorded about a meeting without going through it.

P0 §3: only a promise the meeting session issued itself (a `commit` line, speaker floor-issued, with a cid) may
become work. floor_accept is the one path to a work with origin "meeting" (work_put refuses that origin), it
copies the promise text verbatim, and it is refused unless the meeting has ended and its journal chain matches
the head anchored in the wrap event.

verify makes a violation visible; it does not prevent it (P0 honest limit). Its matching rules are exact and
documented here and in docs/floor.md:

- A work_put receipt *cites the meeting* when any of its title, description, note, waiting_for or evidence
  ref/note contains the meeting ID as a whole token (not inside a longer run of ID characters [A-Za-z0-9_.:-]),
  the journal path segment ``meetings/<id>``, or the wrap event ID (in full, or ``event-`` plus 8 or more of its
  hex characters).
- The wrap event is the one whose auth stamp names the ``stand`` channel (F3-lows L2): a ``floor:<id>:wrap`` row
  written by any other channel is ignored, never taken as the wrap. #172: or an imported transcript's wrap, source
  exactly ``import:meeting`` with the engine stamp ``floor-import`` (a reserved channel name no channel can hold).
- A work that such a work_put wrote to is judged once, by its state when the session ended (Codex event-48a3f4b7),
  not at each work_put: how it stood at the run's last audit row (for a run that hasn't ended, how it stands now).
  What is done to the work or its questions after the session changes nothing. It is *attributed* (no violation) when:
  (a) floor_accept created or extended it for this meeting (audit rows ``floor.accepted``); or
  (b) its evidence cites a question that is answered (status ``answered``, not proxy, not withdrawn), was addressed to
  this home's default human, whose answer event has a non-null auth (Codex Q2), and that was created at or after the
  meeting's journal ``begin`` line (F3-lows L1: an older answered question is not about this meeting). #172 (Q3): for
  an imported transcript the question must go to whoever handed it over (the wrap stamp's ``actor``); an owner
  import's confirmer is the default human, as for a live meeting; or
  (c) #172 r1: it ended ``waiting`` and one of its waiting questions went to that confirmer, is open or answered (not
  withdrawn, not proxy) and was created at or after the journal ``begin`` line. Its waiting questions are the question
  IDs (or unique 8+ hex prefixes) in its ``waiting_for``, its ``waiting_question_ids`` and the questions asked with
  the work linked (``work_id``/``work_ids``). An answer or message that arrives during the session makes a waiting
  work ready by itself; that is not the session's doing, so the work still counts as ``waiting`` unless the session
  sets a status after it.
  Any other such work is one ``unattributed_meeting_work``, with the work's ID, its status and the line of the last
  receipt that cites the meeting. So a work left ``ready`` or ``done`` (or any other status) must cite the answered
  question, whatever it waited for earlier.
- F4 (R4) meeting summary: a successful memory_put receipt whose predicate is ``meeting summary`` (case and
  surrounding space ignored) and whose source or value cites the meeting (as above) is a summary of it. Per meeting
  verify reports ``summary``: ``present`` when exactly one memory is *anchored*, ``missing`` (none), ``duplicate`` (more than
  one; idempotent retries of the same memory count once) or ``unanchored`` (one, but its source does not cite the wrap event ID, or its value lacks the journal path
  ``meetings/<id>/journal.jsonl`` (a sentence-ending ``.`` right after it is fine; ``.bak`` or ``.x`` is not, #172
  r1) or the first 12+ hex characters of the wrap head's sha256). Anything but
  ``present`` is a ``summary`` violation. verify only reports it; the wrap is never refused for it.
- A memory_put receipt with ``replaces`` whose source cites the meeting and names ``line N`` (or ``lines N``,
  ``line #N``) where journal line N is ``room-unidentified`` is ``room_correction_replaces``.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from . import floorjournal as fj
from . import ledgerline

ORIGIN = "meeting"
WRAP_SOURCE_SUFFIX = ":meeting"
WRAP_CHANNEL = "stand"      # floor.CHANNEL: only the provisioned stand channel writes a meeting's wrap (L2)
IMPORT_CHANNEL = "floor-import"     # #172 floorimport.CHANNEL: the engine's stamp on an imported transcript's wrap
IMPORT_SOURCE = "import:meeting"    # floorimport.SOURCE
CODES = ("unknown_cid", "declined", "meeting_running", "chain_broken", "no_wrap", "unknown_work", "work_closed",
         "bad_meeting")
_ID_CHARS = "A-Za-z0-9_.:-"
LINE_REF = re.compile(r"\blines?\s*#?\s*(\d+)", re.IGNORECASE)


class AcceptRefused(ValueError):
    def __init__(self, code, message):
        super().__init__("%s: %s" % (code, message))
        self.code = code


def wrap_external_id(meeting):
    return "floor:%s:wrap" % meeting


def wrap_event(rows, meeting):
    """The wrap event for `meeting` among event rows (dicts): external_id floor:<id>:wrap, source <prefix>:meeting,
    an auth stamp from the stand channel, and a JSON body naming the meeting with a chain head. None otherwise.
    F3-lows L2: a row stamped by any other channel is skipped (ignored), so an impostor planted before the real
    wrap neither stands in for it nor breaks the chain check."""
    for event in rows:
        if event.get("external_id") != wrap_external_id(meeting):
            continue
        if not str(event.get("source") or "").endswith(WRAP_SOURCE_SUFFIX):
            continue
        auth = event.get("auth")
        if not isinstance(auth, dict) or not (
                auth.get("channel") == WRAP_CHANNEL
                or auth.get("channel") == IMPORT_CHANNEL and event.get("source") == IMPORT_SOURCE):
            continue
        try:
            body = json.loads(event.get("body") or "")
        except ValueError:
            continue
        if isinstance(body, dict) and body.get("meeting") == meeting and isinstance(body.get("head"), dict):
            return event, body
    return None


def wrap_rows(db, meeting):
    """Event rows whose data mentions the wrap external_id (prefilter; wrap_event decides)."""
    needle = "%" + wrap_external_id(meeting) + "%"   # `_` is a LIKE wildcard: it only widens the prefilter
    out = []
    for row in db.execute("SELECT data FROM events WHERE data LIKE ? ORDER BY seq", (needle,)):
        try:
            out.append(json.loads(row["data"]))
        except ValueError:
            continue
    return out


def numbered(home, meeting):
    return list(enumerate(fj.lines(home, meeting), 1))


def commit_line(lines, cid):
    for number, line in lines:
        if line.get("op") == "commit" and line.get("cid") == cid:
            return number, line
    return None, None


def latest_confirm(lines, cid):
    found = None
    for number, line in lines:
        if line.get("op") == "confirm" and line.get("cid") == cid:
            found = (number, line.get("yes") is True)
    return found


def description(line):
    text = line.get("text") or ""
    due = line.get("due")
    return text + ("\n\nDue (as said): %s" % due if isinstance(due, str) and due.strip() else "")


# -- verify ------------------------------------------------------------------------------------------------------

def _cites(meeting, wrap_id):
    token = re.compile(r"(?<![%s])%s(?![%s])" % (_ID_CHARS, re.escape(meeting), _ID_CHARS))
    path = "meetings/" + meeting
    prefix = None
    if isinstance(wrap_id, str) and wrap_id.startswith("event-"):
        prefix = re.compile(r"event-([0-9a-f]{8,})")

    def cites(text):
        if not isinstance(text, str) or not text:
            return False
        if token.search(text) or path in text:
            return True
        if prefix is not None:
            hexpart = wrap_id[len("event-"):]
            return any(hexpart.startswith(m.group(1)) for m in prefix.finditer(text))
        return False
    return cites


def _work_texts(arguments):
    out = [arguments.get(k) for k in ("title", "description", "note", "waiting_for")]
    for item in arguments.get("evidence") or []:
        if isinstance(item, dict):
            out += [item.get("ref"), item.get("note")]
    return out


def _instant(value):
    """An ISO timestamp (trailing Z allowed, Python 3.9 too) as an aware datetime, or None. Compared as instants,
    never as strings: '...:00Z' sorts after '...:00.5Z' as text."""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def is_import(event):
    """#172: the wrap of an imported transcript (engine stamp floor-import, source import:meeting)."""
    auth = event.get("auth") if isinstance(event, dict) else None
    return isinstance(auth, dict) and auth.get("channel") == IMPORT_CHANNEL and event.get("source") == IMPORT_SOURCE


def confirmer(event, human):
    """Q3: who must answer before meeting words become work: the default human for a live meeting or an owner
    import; the delegate who handed an imported transcript over otherwise (its stamp's actor)."""
    if is_import(event):
        actor = (event.get("auth") or {}).get("actor")
        if isinstance(actor, str) and actor and actor != "owner":
            return actor
    return human


def begun_at(lines):
    """The meeting's start: the `at` of its journal `begin` line, or None."""
    for _, line in lines:
        if line.get("op") == "begin":
            return line.get("at") if isinstance(line.get("at"), str) else None
    return None


def _run_span(conn, run_id):
    """The audit seqs at which the run started and ended (end None while it is running)."""
    seq = "SELECT MIN(seq) AS seq FROM audit WHERE record_id=? AND action IN (%s)"
    start = conn.execute(seq % "'run.started'", (run_id,)).fetchone()["seq"]
    return start or 0, conn.execute(seq % "'run.finished','run.failed','run.interrupted'", (run_id,)).fetchone()["seq"]


def _history(conn, record_id, end):
    """[(seq, at, action, record)] of a work or question up to audit seq `end` (every save writes the full record)."""
    rows = conn.execute("SELECT seq, at, action, data FROM audit WHERE record_id=? AND (? IS NULL OR seq<=?) ORDER BY seq",
                        (record_id, end, end))
    return [(row["seq"], row["at"], row["action"], json.loads(row["data"])) for row in rows]


def _question_at(conn, ref, end):
    """The question as it stood when the run ended, or None."""
    if not isinstance(ref, str) or not ref.startswith("question-"):
        return None
    saves = _history(conn, ref, end)
    return saves[-1][3] if saves else None


WAKES = ("work.awakened", "work.awakened_by_ref")     # the engine making a waiting work ready, not the session


def _work_at(conn, work_id, span, status_set_at):
    """The work as it stood when the run ended (see the module docstring). A wake that arrived during the session is
    undone unless the session set a status after it (status_set_at: when its last work_put with a status returned)."""
    before = last = None
    start, end = span
    for seq, at, action, record in _history(conn, work_id, end):
        if action in WAKES:
            if seq > start and last is not None and last.get("status") == "waiting":
                before = (_instant(at), last)
        last = record
    if before is None or status_set_at is not None and status_set_at > before[0]:
        return last or {}
    waited = before[1]
    return dict(last, status="waiting", waiting_for=waited.get("waiting_for"),
                waiting_question_ids=waited.get("waiting_question_ids"))


def _asked_confirmer(question, who, since):
    """Whether the question went to `who` at or after `since` (the meeting's begin; F3-lows L1). No `since` -> no."""
    created, start = _instant(question.get("created_at")), _instant(since)
    return bool(who) and (question.get("to_id") or question.get("to")) == who and (
        created is not None and start is not None and created >= start)


def _answered_by_human(conn, ref, human, since, end):
    """Codex Q2: an answered (not proxy, not withdrawn) question to the confirmer with an authenticated answer."""
    question = _question_at(conn, ref, end)
    if question is None or question.get("status") != "answered" or not question.get("answer_event_id"):
        return False
    if not _asked_confirmer(question, human, since):
        return False
    answer = conn.execute("SELECT data FROM events WHERE id=?", (question["answer_event_id"],)).fetchone()
    return bool(answer and json.loads(answer["data"]).get("auth"))


_QUESTION_REF = re.compile(r"question-[0-9a-f]{8,}")
WAIT_OK = ("open", "answered")


def _waiting_questions(conn, work):
    """#172 r1 (c): the questions a work waits on: each question ID (or unique 8+ hex prefix) in its waiting_for, its
    waiting_question_ids, and the questions asked with it linked (question work_id / work_ids)."""
    out = []
    waiting_for = work.get("waiting_for")
    for match in _QUESTION_REF.finditer(waiting_for if isinstance(waiting_for, str) else ""):
        rows = conn.execute("SELECT id FROM questions WHERE id LIKE ?", (match.group(0) + "%",)).fetchall()
        if len(rows) == 1:
            out.append(rows[0]["id"])
    out += [q for q in work.get("waiting_question_ids") or [] if isinstance(q, str)]
    for row in conn.execute("SELECT id, data FROM questions"):
        question = json.loads(row["data"])
        if work.get("id") and (question.get("work_id") == work["id"] or work["id"] in (question.get("work_ids") or [])):
            out.append(row["id"])
    return list(dict.fromkeys(out))


def _attributed(conn, work, who, since, end):
    """Rules (b) and (c) of the module docstring, for a work as _work_at returns it."""
    refs = [item.get("ref") for item in work.get("evidence") or [] if isinstance(item, dict)]
    if any(_answered_by_human(conn, ref, who, since, end) for ref in refs):
        return True
    if work.get("status") != "waiting":
        return False
    asked = [_question_at(conn, ref, end) for ref in _waiting_questions(conn, work)]
    return any(q is not None and q.get("status") in WAIT_OK and _asked_confirmer(q, who, since) for q in asked)


SUMMARY_PREDICATE = "meeting summary"
_HEX = re.compile(r"[0-9a-f]{12,}")


def _summary_state(meeting, wrap_id, head, cites, records):
    """F4: (state, receipt lines) of this meeting's summary memory_put receipts; see the module docstring."""
    found = []
    seen = set()
    lines = []
    for number, record in records:
        args = record.get("arguments") if isinstance(record.get("arguments"), dict) else {}
        if record.get("tool") != "memory_put":
            continue
        if str(args.get("predicate") or "").strip().lower() != SUMMARY_PREDICATE:
            continue
        if cites(args.get("source")) or cites(args.get("value")):
            lines.append(number)
            # A retry returns the original durable memory ID. Count memories, not attempts.
            result = record.get("result")
            memory_id = result.get("id") if isinstance(result, dict) else None
            if isinstance(memory_id, str) and memory_id:
                if memory_id in seen:
                    continue
                seen.add(memory_id)
            found.append((number, args))
    if not found:
        return "missing", lines
    if len(found) > 1:
        return "duplicate", lines
    args = found[0][1]
    source, value = str(args.get("source") or ""), str(args.get("value") or "")
    sha = str((head or {}).get("head_sha256") or "")
    wrap_hex = wrap_id[len("event-"):] if isinstance(wrap_id, str) and wrap_id.startswith("event-") else None
    cites_wrap = wrap_hex is not None and any(
        wrap_hex.startswith(m.group(1)) for m in re.finditer(r"event-([0-9a-f]{8,})", source))
    journal = re.escape("meetings/%s/journal.jsonl" % meeting)
    # #172 r1 (b): a sentence-ending "." right after the path still anchors; ".bak" or ".x" does not.
    has_path = re.search(r"(?<![A-Za-z0-9_.:-])" + journal + r"(?![A-Za-z0-9_/:-]|\.[A-Za-z0-9_])", value) is not None
    has_head = bool(sha) and any(sha.startswith(m.group(0)) for m in _HEX.finditer(value))
    return ("present" if cites_wrap and has_path and has_head else "unanchored"), lines


def _accepted(conn, meeting):
    """{cid: work_id} from this home's floor.accepted audit rows for the meeting."""
    out = {}
    for row in conn.execute("SELECT data FROM audit WHERE action='floor.accepted' ORDER BY seq"):
        data = json.loads(row["data"])
        if data.get("meeting") == meeting:
            out[data.get("cid")] = data.get("work")
    return out


def verify(home, run_id):
    """floor verify RUN (read-only: sqlro, never a Store). See the module docstring for the exact rules."""
    from pathlib import Path
    from .capture import default_human
    conn = ledgerline._connect(home)
    try:
        row = conn.execute("SELECT data FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return dict(run=run_id, verdict="no_evidence", reason="no such run in this home")
        run = json.loads(row["data"])
        wraps = []
        for event_id in run.get("event_ids") or []:
            erow = conn.execute("SELECT data FROM events WHERE id=?", (event_id,)).fetchone()
            event = json.loads(erow["data"]) if erow else {}
            if str(event.get("source") or "").endswith(WRAP_SOURCE_SUFFIX) and str(
                    event.get("external_id") or "").startswith("floor:"):
                try:
                    body = json.loads(event.get("body") or "")
                except ValueError:
                    body = None
                meeting = body.get("meeting") if isinstance(body, dict) else None
                if isinstance(meeting, str) and fj.MEETING_ID.match(meeting) and wrap_event([event], meeting):
                    wraps.append((event, body))
        receipts = ledgerline._receipt_lines(Path(str(home)) / "runs" / (run_id + ".mcp.jsonl"))
        if not wraps:
            return dict(run=run_id, verdict="no_evidence", reason="the run's inputs hold no meeting wrap event "
                                                                  "(stand:meeting or import:meeting)")
        if receipts is None:
            return dict(run=run_id, verdict="no_evidence", reason="the run has no MCP receipts",
                        meetings=[b["meeting"] for _, b in wraps])
        human = default_human(home)
        span = _run_span(conn, run_id)
        records = [(n, r) for n, _, r in receipts if r and r.get("success")]
        meetings, violations = [], []
        for event, body in wraps:
            meeting = body["meeting"]
            lines = numbered(home, meeting)
            begun = begun_at(lines)
            chain = fj.verify(home, meeting, anchor=body["head"]).get("chain")
            accepted = _accepted(conn, meeting)
            accepted_works = set(w for w in accepted.values() if w)
            cites = _cites(meeting, event["id"])
            declined = {c for c in {l.get("cid") for _, l in lines if l.get("op") == "confirm"}
                        if latest_confirm(lines, c)[1] is False}
            issued = [l.get("cid") for _, l in lines if l.get("op") == "commit"]
            cited, status_set_at = {}, {}       # work ID: the last receipt line citing the meeting; the last status set
            found = []
            for number, record in records:
                args = record.get("arguments") if isinstance(record.get("arguments"), dict) else {}
                if record.get("tool") == "work_put":
                    result = record.get("result") if isinstance(record.get("result"), dict) else {}
                    work_id = result.get("id") or args.get("id")    # the result has the full ID, also of a new work
                    if args.get("status"):
                        status_set_at[work_id] = _instant(record.get("at"))
                    if any(cites(t) for t in _work_texts(args)):
                        cited[work_id] = number
                if record.get("tool") == "memory_put" and args.get("replaces") and cites(args.get("source")):
                    speakers = {n: l.get("speaker") for n, l in lines}
                    room = [int(m) for m in LINE_REF.findall(args.get("source") or "")
                            if speakers.get(int(m)) == fj.ROOM]
                    if room:
                        found.append(dict(kind="room_correction_replaces", meeting=meeting,
                                          receipt_line=number, lines=room, replaces=args.get("replaces")))
            for work_id, number in cited.items():
                work = _work_at(conn, work_id, span, status_set_at.get(work_id))
                if work_id not in accepted_works and not _attributed(conn, work, confirmer(event, human), begun, span[1]):
                    found.append(dict(kind="unattributed_meeting_work", meeting=meeting, receipt_line=number,
                                      work=work_id, status=work.get("status")))
            violations += sorted(found, key=lambda v: v["receipt_line"])
            summary, summary_lines = _summary_state(meeting, event["id"], body.get("head"), cites, records)
            if summary != "present":
                violations.append(dict(kind="summary", meeting=meeting, summary=summary, receipt_lines=summary_lines))
            meetings.append(dict(meeting=meeting, wrap_event=event["id"], chain=chain, summary=summary,
                                 source="import" if is_import(event) else "live",
                                 accepted=sorted(c for c in accepted if c in issued),
                                 declined=sorted(c for c in declined if c in issued and c not in accepted),
                                 unaccepted=sorted(c for c in issued if c not in accepted and c not in declined)))
            if chain != "chain_ok":
                violations.append(dict(kind="chain", meeting=meeting, chain=chain))
        return dict(run=run_id, verdict="violations" if violations else "clean", meetings=meetings,
                    violations=violations, receipts=len(receipts),
                    limit="verify makes a violation visible; it does not prevent it")
    finally:
        conn.close()
