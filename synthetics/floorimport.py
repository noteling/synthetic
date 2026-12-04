"""#172 Floor import: the cheap meeting tier (docs/floor.md "Import"). An employee is handed a transcript after the
meeting; live Floor attendance stays the premium tier.

    synthetics --home HOME floor import --file PATH --meeting ID [--title TEXT] [--held-at ISO] [--by LABEL]

One command writes a closed meeting journal (`begin` source import, one `heard` line per transcript line, `end`)
and then one wrap event, source ``import:meeting``, stamped by the engine with the reserved channel name
``floor-import`` (store.RESERVED_CHANNELS). Nothing runs live: no hold, no yield, no meeting run, no Stand, no
model call. The wrap event wakes the employee once; that session reads the words with meeting_read.

Who may hand a transcript over (Codex rulings event-48705181):
- the owner (no session): any home;
- a session holding ``meeting.import`` whose ``homes`` cover the target (member homes, D6) and whose ``roots``
  hold the file (A2: an exact folder; the given path may not contain ``..``; symlinks are resolved and the file
  must sit strictly under a resolved root; ``*`` covers nothing here). Never the session's own home (A4:
  ``own_home``, by resolved path or by the home's identity), so an employee cannot feed itself meeting words.
There is no other input path: no tool, no channel line, no message trigger.

The transcript's words are copied into the target home's journal only. The original file is read once and never
moved, copied elsewhere or deleted; audit rows, the wrap event and the result carry sizes, hashes and line
numbers, never words.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from . import authority
from . import floorjournal as fj
from . import transcripts

ACTION = "meeting.import"
CHANNEL = "floor-import"        # store.RESERVED_CHANNELS
SOURCE = "import:meeting"
MAX_BYTES = 512 * 1024          # P0 §4 / Q5: over either limit the file is refused, never cut
MAX_LINES = 20000               # non-empty transcript lines
SPLIT_CHARS = 2000              # a longer line becomes consecutive `heard` lines with the same `t`
CODES = ("not_delegated", "own_home", "exists", "bad_transcript", "too_large", "bad_meeting_id", "bad_home",
         "unreadable", "format_mismatch")


class ImportRefused(ValueError):
    def __init__(self, code, message):
        super().__init__("%s: %s" % (code, message))
        self.code = code


def _audit_refusal(home, code, actor=None):
    """floor.refused {command: import, code} in the target home (when it is a home): the code only, never text."""
    if not (Path(str(home)) / "state.sqlite3").is_file():
        return
    from .store import Store
    try:
        with Store(Path(str(home))) as store:
            store.audit_note("floor.refused", "import", dict(code=code, command="import", actor=actor))
    except Exception:  # noqa: BLE001 - the refusal itself still stands
        pass


def file_in_roots(file, roots) -> bool:
    """A2: True when `file` sits strictly under one of `roots`, each an exact folder. The given path may not hold a
    ``..`` part (checked before anything resolves it); the file and the roots are resolved (symlinks followed),
    so a link inside the folder pointing outside it escapes and is refused; ``*`` covers nothing."""
    raw = str(file)
    if not os.path.isabs(raw) or ".." in Path(raw).parts:
        return False
    try:
        resolved = Path(raw).resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    for root in roots or []:
        if not isinstance(root, str) or root == "*" or not os.path.isabs(root) or ".." in Path(root).parts:
            continue
        try:
            folder = Path(root).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if folder.is_dir() and folder in resolved.parents:
            return True
    return False


def read_transcript(file):
    """(data, [(t, text), ...]) for a plain-text transcript: UTF-8, no NUL byte, at most MAX_BYTES and MAX_LINES
    non-empty lines, at least one. t is the source line number; a line over SPLIT_CHARS characters is split."""
    try:
        with open(str(file), "rb") as handle:
            data = handle.read(MAX_BYTES + 1)
    except OSError as exc:
        raise ImportRefused("unreadable", "cannot read the transcript file (%s)" % type(exc).__name__)
    if len(data) > MAX_BYTES:
        raise ImportRefused("too_large", "the transcript is over %d bytes; split it into several meetings" % MAX_BYTES)
    if b"\x00" in data:
        raise ImportRefused("bad_transcript", "the transcript holds a NUL byte (not plain text)")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ImportRefused("bad_transcript", "the transcript is not UTF-8 text")
    if text.startswith("﻿"):
        text = text[1:]
    try:
        fmt = transcripts.choose(file, text)
    except transcripts.TranscriptError as exc:
        raise ImportRefused(exc.code, str(exc).split(": ", 1)[-1])
    if fmt != transcripts.TXT:
        return (data,) + _read_captions(text, fmt) + (fmt,)
    out = []
    count = 0
    for number, line in enumerate(text.split("\n"), 1):
        line = line.rstrip("\r")
        if not line.strip():
            continue
        count += 1
        if count > MAX_LINES:
            raise ImportRefused("too_large", "the transcript has over %d non-empty lines" % MAX_LINES)
        for start in range(0, len(line), SPLIT_CHARS):
            out.append((number, line[start:start + SPLIT_CHARS]))
    if not out:
        raise ImportRefused("bad_transcript", "the transcript is empty")
    return data, out, count, fmt


def _read_captions(text, fmt):
    """#172 slice 2: (speech lines, non-empty source lines) for a .vtt or .srt file. The same caps as plain text
    (MAX_LINES counts the file's non-empty lines); one line per cue, t = the line number of its first text line."""
    count = sum(1 for line in text.split("\n") if line.rstrip("\r").strip())
    if count > MAX_LINES:
        raise ImportRefused("too_large", "the transcript has over %d non-empty lines" % MAX_LINES)
    try:
        cues = transcripts.PARSERS[fmt](text)
    except transcripts.TranscriptError as exc:
        raise ImportRefused(exc.code, str(exc).split(": ", 1)[-1])
    out = [(t, line[start:start + SPLIT_CHARS]) for t, line in cues for start in range(0, len(line), SPLIT_CHARS)]
    if not out:
        raise ImportRefused("bad_transcript", "the %s file holds no spoken cue" % fmt)
    return out, count


def _begin_of(home, meeting):
    lines = fj.lines(home, meeting)
    return lines[0] if lines and lines[0].get("op") == "begin" else None


def _wrap_body(meeting, head, begin, heard):
    """Pointer facts only, as a live wrap (no transcript text): heard lines are journal lines 2..1+len(heard)."""
    return json.dumps(dict(meeting=meeting, head=head, issued=[], confirmed=[], corrections=[], source="import",
                           handed_by=begin.get("handed_by"),
                           lines=[2, 1 + heard] if heard else [], title=begin.get("title"),
                           transcript_sha256=begin.get("transcript_sha256"), reason="import"), sort_keys=True)


def import_transcript(home, file, meeting, title=None, held_at=None, by=None, env=None):
    """Write the closed journal and its wrap event. Returns the result dict; raises ImportRefused or
    authority.AuthorityError (audited). A rerun with the same meeting ID and the same transcript (sha256) writes only
    what is missing (the wrap after a crash) and is otherwise a no-op; a different transcript is ``exists``."""
    from .store import Store
    target = Path(str(home)).expanduser()

    def refuse(code, message, actor=None):
        _audit_refusal(target, code, actor)
        raise ImportRefused(code, message)

    try:
        fj.path(target, meeting)
    except fj.JournalError as exc:
        refuse("bad_meeting_id", str(exc))
    a = authority.actor(env)
    warrant, delegation = None, None
    if a["owner"]:
        handed_by = "owner"     # becomes the home's default human below (Q3: the person who confirms)
        label = authority.check_by(a, by)
    else:
        own = authority.same_home(target, a["home"]) or authority.home_identity(target) == a["id"]
        if own:
            authority.audit(a["home"], "authority.refused", {"action": ACTION, "what": "floor import %s" % meeting,
                                                             "actor": a["id"], "run": a["run"], "code": "own_home"})
            refuse("own_home", "a session never imports a meeting into its own home", actor=a["id"])
        try:
            res = authority.require(ACTION, home=a["home"], target_home=target, what="floor import %s" % meeting, env=env,
                                    check=lambda sc: authority.homes_cover(sc.get("homes") or [], target, a["home"])
                                    and file_in_roots(file, sc.get("roots") or []))
        except authority.AuthorityError as exc:
            _audit_refusal(target, exc.code, a["id"])
            raise
        warrant, delegation = res["warrant"], res["delegation"]
        handed_by = a["id"]
        label = authority.check_by(a, by)
    target = target.resolve()
    if not (target / "state.sqlite3").is_file():
        raise ImportRefused("bad_home", "%s is not an employee home" % target)
    actor_id = handed_by      # the stamp's actor: who ran the import ("owner" or the delegate)
    if a["owner"]:
        # A6 real run: a session told "owner" addressed its question to "owner", which no channel routes and verify
        # does not accept. The owner's confirmer is the home's default human, so name that person.
        from .capture import default_human
        try:
            handed_by = default_human(target) or "owner"
        except Exception:  # noqa: BLE001 - an unreadable humans.json leaves the generic name
            handed_by = "owner"
    try:
        data, heard, count, fmt = read_transcript(file)
    except ImportRefused as exc:
        refuse(exc.code, str(exc).split(": ", 1)[-1], actor=a.get("id"))
    sha = hashlib.sha256(data).hexdigest()
    begin = dict(source="import", transcript_sha256=sha, transcript_bytes=len(data), transcript_lines=count,
                 handed_by=handed_by, by=label)
    if fmt != transcripts.TXT:
        begin["format"] = fmt     # slice 2: vtt or srt; plain text keeps the slice-1 begin line unchanged
    if isinstance(title, str) and title.strip():
        begin["title"] = title.strip()[:200]
    if isinstance(held_at, str) and held_at.strip():
        begin["held_at"] = held_at.strip()[:64]   # as given, unverified
    from . import flooraccept
    existing = _begin_of(target, meeting)
    journal = fj.path(target, meeting)
    with Store(target) as store:
        rows = flooraccept.wrap_rows(store.db, meeting)
    wrapped = flooraccept.wrap_event(rows, meeting)
    foreign = [r for r in rows if r.get("external_id") == flooraccept.wrap_external_id(meeting)]
    if journal.exists():
        if existing is None or existing.get("source") != "import" or existing.get("transcript_sha256") != sha:
            refuse("exists", "meeting %s already has a journal (another meeting or another transcript)" % meeting,
                   actor=a.get("id"))
        resumed = True
    else:
        if foreign:
            refuse("exists", "meeting %s already has a wrap event" % meeting, actor=a.get("id"))
        resumed = False

    def write():
        if not resumed:
            entries = [("begin", begin)] + [("heard", dict(t=t, text=text)) for t, text in heard] + \
                      [("end", dict(reason="import"))]
            fj.write_closed(target, meeting, entries)
        head = fj.head(target, meeting)
        first = _begin_of(target, meeting)
        body = _wrap_body(meeting, head, first, sum(1 for l in fj.lines(target, meeting) if l.get("op") == "heard"))
        # The sender is who to answer (the session replies to it): handed_by. The stamp keeps who ran it.
        stamp = dict(channel=CHANNEL, actor=actor_id, delegation=delegation)
        with Store(target) as store:
            event = store.floor_import_wrap(meeting, handed_by, body, stamp)
            if not (resumed and wrapped):
                store.audit_note("floor.imported", meeting, dict(
                    meeting=meeting, transcript_sha256=sha, transcript_bytes=len(data), lines=head["lines"],
                    handed_by=handed_by, by=label, delegation=delegation, wrap_event=event["id"], resumed=resumed,
                    receipt=authority.receipt(warrant, key=sha) if warrant else None,
                    **({"format": fmt} if fmt != transcripts.TXT else {})))
        return head, event

    try:
        head, event = authority.fenced_file(warrant, write) if warrant else write()
    except fj.JournalError as exc:
        refuse("exists", str(exc), actor=a.get("id"))
    return dict(meeting=meeting, journal=str(journal), head=head, heard_lines=len(heard), transcript_lines=count,
                transcript_sha256=sha, handed_by=handed_by, delegation=delegation, wrap_event=event["id"],
                resumed=resumed, already_done=bool(resumed and wrapped),
                **({"format": fmt} if fmt != transcripts.TXT else {}))
