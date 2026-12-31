# Floor: an employee in a meeting (MTG)

Floor is the Synthetics side of an employee taking part in a meeting by voice. Stand is the real-time
interface (audio, speech, the human's panel); Synthetics is the brain. The design is the MTG P0
(Vesper, approved by Codex 2026-11-19, review `management/realworld/meeting/p0-review.md`). It is built in
four Synthetics-only slices:

- **F1 yield** (this document's first part): a meeting takes the idle boundary from ordinary work.
- **F2 attach + meeting session**: the meeting's Claude session, journal, persona and brief.
- **F3 gate**: `floor_accept` and `floor verify`, so no invented commitment enters the records.
- **F4 opt-in and summary**: meetings only for homes the owner enabled (`floor.json`), and one compact
  `meeting summary` memory per meeting that `floor verify` checks; the journal is kept.

There is still only one Claude process per employee home at a time. A meeting does not run beside a
coding session; the coding session yields.

## F1: the yield and the attach hold

### Who starts it

`floor attach` is started by Stand with the provisioned `stand` channel key:

```sh
python3 -m synthetics channel provision stand --source-prefix stand: --home HOME   # operator, once
python3 -m synthetics --home HOME floor attach --key-file ~/.config/synthetics-channels/stand.key
```

- Only a key registered as the channel named `stand` is accepted; any other key, or none, is refused with
  `auth_failed`.
- Inside an employee session (`SYNTHETICS_SESSION_RUN` set) `floor attach` is refused with `in_session`.
- A home that hasn't opted in is refused with `not_enabled` (F4, below), before the begin line is read.
- Every refusal is audited as `floor.refused` (the code only; never the key or a line's content).
- The meeting store calls (`meeting_begin`, `meeting_attach`, …) refuse a Store bound to a session run, so
  no tool path can start or hold a meeting.

### Lines (JSON, one object per line, each with `"v": 1`)

| direction | line | meaning |
|---|---|---|
| in | `{"type": "begin", "meeting": ID, "grace": S}` | first line. `grace` is optional (default 45 s, 0-600) |
| in | `{"type": "end"}` or EOF | the meeting is over |
| out | `{"type": "waiting", "meeting", "yield_run", "deadline"}` | a session is running and has been asked to yield |
| out | `{"type": "ready", "meeting", "hold_expires_at"}` | the idle boundary is held for the meeting |
| out | `{"type": "ended", "meeting", "reason"}` | `end`, `eof` or `hold_lost` |
| out | `{"type": "error", "code", "message"}` | `auth_failed`, `in_session`, `bad_line`, `refused`, `busy`, `unsupported` |

F1 accepts only `begin` and `end`; other lines get `unsupported`. F2 adds `heard`, `spoken`, `note`, `ask`,
`cancel` and `confirm`. In speech-enabled integration tests only, F2 also accepts
`say_done` from Stand (see below).

### What happens

1. **begin** writes a pending meeting (audited `floor.meeting_pending`: meeting, channel, grace, the running
   run if any, its deadline). While it is pending the worker starts no new session (`run_begin` refuses
   with `WorkerHeld`). One meeting at a time per home; repeating `begin` for the same meeting is a no-op.
2. **Yield.** If a session was running at `begin`, every dict result of its Synthetics tools carries
   `"yield": "a meeting is starting: start no new outbound action (message, question, push); save your next step with work_put and end now (stopped at <deadline>)"`.
   The field is added before the i17 receipt is written, so the receipt hashes what the session saw.
   List results get no field; the stop covers them.
3. **Stop.** The worker checks every second. Once the deadline passes it stops the session's process group
   (`ClaudeBrain.yield_stop`, the same `_stop_group` as a timeout). The run ends `failed` with error
   `yielded: meeting <id>` and field `yielded: <id>`, audited `floor.yield` with outcome `stopped`.
   A session that ends by itself first is recorded normally and audited `floor.yield` outcome `ended`. If the
   stop was already sent but the CLI still returns a successful result (the turn completed as the stop landed),
   the run is recorded finished and the audit outcome is `stopped_completed`.
4. A yielded run is **not a verdict**: `failure_streak` skips it (it neither fails nor resets the streak),
   it decides no runtime probation, the worker's serve loop neither counts it nor resets its failure
   counter (#101: real failure, yield, failure, failure stops the worker), and it quarantines no routine. Its inputs stay pending and go to the first session after the meeting.
5. **Attach.** As soon as no run is running, `floor attach` takes the idle hold as its own holder kind
   (`kind: floor`, audited `floor.attached`) and prints `ready`. It renews the hold every 60 s. The hold
   expires 5 min after the last renewal, so a killed attach frees the worker by itself.
6. **End.** `end` or EOF releases the hold (audited `floor.ended`); ordinary work resumes.

A pending meeting nobody attaches to lapses after its grace plus 5 min.
If the yield target isn't recorded as ended within grace + 60 s, attach exits with `busy` and drops the pending
meeting itself (audited `floor.ended`, reason `busy`), so ordinary work isn't held for nobody (#74 L3). The
worker's stop is retried every second until it reaches a running CLI process; a CLI not yet spawned when the
deadline passes is stopped as soon as it is (#74 L2).

### Without a meeting

Nothing changes: no tool result gains a field, no `floor.*` audit row is written, and run records keep
their shape (Codex C1, tested).

### Honest limits

- The yield is cooperative first, then a stop. A tool call in flight when the group is stopped may or may
  not have committed; as for a timeout, effects that exist stay recorded.
- A delegated worker op (`worker.manage`, D10c) that takes the hold while a meeting is pending makes the
  attach wait until that hold is released or expires.
- The `stand` key is a channel key like any other: a process running as the same OS user can read it
  (docs/channel-contract.md §7).

## F2: the meeting

A `begin` line with `goal` (the human's brief for this meeting) runs the meeting under the floor hold. Without
`goal` the attach only holds the idle boundary, as in F1.

    in:  {"type": "begin", "meeting", "goal", "started_by"?, "text_mode"?: "full"|"hash", "grace"?}
         {"type": "heard", "seq", "t"?, "text"}       room speech: speaker unidentified, never a verified person
         {"type": "spoken", "seq", "text", "played", "cut_at"?}
         {"type": "note", "seq", "text"}              the human's private panel note (a correction)
         {"type": "ask", "id", "rev", "question", "purpose"?}   rev = last seq Stand sent; purpose 1-32 bytes (#132)
         {"type": "cancel", "id"}   {"type": "confirm", "cid", "yes"}   {"type": "end"} or EOF
    out: {"type": "ready", "meeting", "run", "name", "role", "persona", "aliases", "brief_sha256", "appearance", ...}
         {"type": "answer", "id", "rev", "text", "commitments": [{"cid", "text"}]}
         {"type": "stale", "id", "reason"}             a panel note arrived after the ask's rev; not spoken
         {"type": "sheet_withdrawn", "meeting"}         the employee withdrew its sheet (#132, once, see below)
         {"type": "error", "code", "message", "id"?}   bad_line, conflict, invalid_state, no_answer, session_failed
         {"type": "ended", "meeting", "reason", "head", "wrap_event"}

- **Persona (G3).** `ready` carries only identity and the goal plus the works the goal names by ID.
- **Appearance.** `ready.appearance` is public drawing data, separate from the persona. Version 2 is
  `{"v": 2, "style": "human", "preset": "portrait-01", "accent": "#RRGGBB"}` (one of three bundled portrait
  presets); the frozen version-1 robot schema is `{"v": 1, "style": "robot", "accent": "#RRGGBB"}`.
  The owner sets `appearance.json`; absent or invalid files use a stable human preset and accent from the
  permanent employee ID without creating a file. An explicitly saved robot is never migrated. Invalid overrides are visible in `appearance show`
  and `doctor`. No path, image bytes or private memory crosses this field. Older Stand consumers may ignore
  it or use their built-in robot for an unsupported v2; a new consumer must accept both schemas and older Floor
  without appearance. Changes apply at the next attach; an active meeting's
  appearance stays fixed. See [appearance](appearance.md).
- **Run.** One run row of kind `meeting` (`store.meeting_run_begin`, needs this meeting's hold token), with
  `text_mode`. A worker restart doesn't recover it while its hold is live; it never counts toward failure_streak.
- **Session.** One persistent `claude --input-format stream-json --output-format stream-json` process
  (`floorsession.MeetingSession`) with `--tools ""` (no built-in tools) and `--allowedTools` limited to
  `floortools.MEETING_TOOLS` by default; its MCP server enforces that meeting subset (C5). If the
  server can't read the run row at the start it tries again; until it has, only that subset is listed
  and no tool runs. Asks are answered one at a time, in order. Cancelling the ask in flight restarts the process with the journal tail.
  Each ask's turn first quotes the `heard` lines and panel `note`s journaled since the previous ask (newest 40,
  400 characters each, as unverified room speech; never the employee's own `spoken` lines; hash mode says the room
  text wasn't kept), so a correction said in the room reaches the answer (#130).
- **Speech (integration tests only).** No CLI switch enables this. Attach needs both a trusted microphone controller
  (injected fixture or authenticated worker link) and `"say"` in the peer's `begin.accepts` array. Only then does the meeting MCP
  also offer `say(text)`. Each ordinary lookup gets one use; sheet and restart turns get none. No free
  microphone controls. The offline Zoom adapter accepts launch evidence only from a trusted observer:
  zero meeting windows immediately before our launch, exactly one new window promptly after, exclusive
  control throughout and a continuous process/window identity. Prefer a verified meeting number.
  Token-only binding requires an explicitly unreadable number, never a mismatch. Recheck the binding
  before each action and on readback; no silent downgrade. These are fixture checks, not live AX proof.
  Managed entry requires both ports before dispatch: arm the observer from Noteling's clear
  baseline before claiming the launch, then bind only after verified muted entry by number.
  The public-test observer compares the Zoom process and exactly one new window
  across all layers against the prior set, including before and after each successful
  mic action. Native identity (PID, kernel start and window ID) must match on every
  entry read, entry action and successful mic receipt. Older helpers without these fields cannot
  bind speech. The provisional 4 s mic budget includes startup and observation;
  Noteling gets --deadline 2 internally.
  Floor waits up to 5 s per receipt. These checks do not establish uninterrupted ownership
  between samples or permission to use real meetings. Both ports default to absent; the Stand sender remains disabled. Do not enable without independent continuity and
  readback evidence and a bounded guarantee that no native action remains outstanding.
  The worker listens before sending attend. Stand advertises speech **to Floor** on begin,
  not on the attend/end control socket. Missing advertisement on a yielded session leaves
  speech unavailable and records `say_not_advertised` in the private `floor.speech` audit.
  For worker-bound speech the worker retains native control. The private local socket binds
  the meeting, yielding run and Floor run to the current hold token. The worker rechecks the
  ready lease before unmute and throughout playback; attach checks grant freshness at the pipe write.
  Requests and grants expire after 500 ms at their respective action boundaries. Each request
  is limited to 100 words. Disconnect during playback triggers worker mute, not a retry.
  The private `floor.say` audit records binding strength (`verified number` or `token-only`),
  not the meeting number or session token. Stand and the model do not receive the binding.
  Attach requires verified unmute before writing a `say` line (meeting, id, text;
  maximum 8192 encoded bytes including newline). Stand replies with `say_done` and that id. `played`
  means local playback, not that anyone heard it. Never retry on missing or uncertain acknowledgement.
  Attach waits up to 10 seconds plus 0.2 seconds per word, then 600 ms after confirmed playback.
  On cancellation, timeout or output failure as well as success, attach attempts verified mute, then
  leave if mute cannot be confirmed (worker-bound: only the worker watcher owns Leave). It records a `floor.say` receipt without the phrase. If cleanup
  cannot be confirmed, check Zoom immediately (public error if connected, urgent meeting wrap
  with reason `speech_cleanup_failed`, exit 2). Neither signal proves a human saw it. A blocked or torn control
  frame ends the speech-enabled session with exit 2; the peer may not receive an `ended` line.
- **Sheet withdrawal (#132, stand#9).** An ask's `purpose` is journaled on its ask line (kept in hash mode). Once
  this meeting's `purpose: "sheet"` ask was answered, each turn says the sheet is in force, and the meeting tool
  `floor_sheet_withdraw(reason)` may withdraw it, only if the meeting shows something on it is wrong or out of
  date. The gate is in code, under the journal lock: an answered sheet ask, no earlier withdrawal, no `end` line;
  otherwise `invalid_state`. The journal gets one `sheet_withdrawn {reason}` line (speaker `floor`); attach emits
  `{"type": "sheet_withdrawn", "meeting"}` once, before that turn's answer or within 0.5 s, never after `end`. The
  reason stays in the journal. A Stand that sends no purpose never sees the line or an offer (an older Stand ends
  the meeting on a line type it doesn't know). The tool is listed in every meeting run, never in ordinary runs.
- **Sheet ask (#135).** The turn for a `purpose: "sheet"` ask carries one fixed instruction before the question:
  the voice may read sheet lines out as answers to other questions, so write only positive facts the records
  support, no line saying something is absent, empty or zero, nothing about work when there is none on record, and
  `NONE` if nothing is left. Every other ask's turn is unchanged. The text is the employee's own; Floor never edits it.
- **Demo page (A1-lite, `floor_show(ask, step)`).** For a demo walk on our own page: the prompt tells the employee to
  call it with the step number immediately before speaking that step's part. It reads, never spends, the owner's
  demo grant: exactly one unexpired `click` grant on `127.0.0.1` whose id starts `demo-` in this home's
  `countersign.json` (the demo kit's `owner-grants.py` writes it); its `names` count the steps. Under the journal
  lock, with the ask open and no `end` line, only step shown+1 (shown = highest earlier `show` step, 0 at the top)
  writes one `show {id, step, grant}` line (speaker `floor`, never room speech). A step already shown is a
  `repeat` (no line, the page never goes back); a skip or a step past the grant's names is `out_of_order`. Every
  refusal (`no_grant` with reason none / expired / many_demo / grants_file_invalid, `no_open_ask`, `ended`,
  `out_of_order`) is a result, not an error, with a `say` line telling the employee to keep talking. One audit row
  `floor.show {meeting, ask, step, result, reason, grant}` per call, never text. The engine clicks nothing: a kit
  watcher outside the session reads the journal and moves the page. The wrap, `floor_accept`, the meeting summary
  and `floor verify` ignore `show` lines; a restarted session's tail says "you showed step k". No new home file.
- **Journal.** `HOME/meetings/<id>/journal.jsonl`, hash-chained, speaker class fixed by the line type.
  `text_mode: hash` stores only the size and sha256 of room words: a `heard` line's text and an `ask` line's
  question (C8). Panel notes and the employee's own answers are kept. The session itself still sees the question in
  memory while it answers, and a restarted session's journal tail then has no question text.
- **Stale (§4).** Only a panel `note` journaled after an ask makes that ask's answer `stale`. A `floor_note` the
  session writes never does: it answers asks in order, so the answer already accounts for its own correction, which
  the prompt asks it to say aloud (#76 r1 L4).
- **Memory (E3).** `memory_search` is one of the read-only meeting tools, so anything in the employee's memory can
  be spoken in the room. That is approved (E3); keep it in mind when a meeting has outside guests.
- **End.** `end`, EOF, the 90 min cap, a lost hold or a dead session: stop emitting, stop the session, journal
  still-open asks as `late`, close the journal, finish the run (with its cost), feed one wrap event through the
  stand channel (source `stand:meeting`, sender `stand`, body = pointer facts and the chain head, no text, no
  `question_id`), release the hold.
- **Provider failure.** A CLI-declared error stops the meeting request queue. Known usage-limit and login
  failures reach the adapter as safe operational messages; a provider reset clock/timezone is included when
  recognized. Arbitrary error-result text is not forwarded. The failed ask produces no spoken answer, the
  normal close still anchors the journal and releases the hold, and any reported usage remains recorded.
- **Panel lines (G4).** `note` and `confirm` live only in the journal (`human-panel`). They never become store
  events, so they can't answer a question, approve a click or stand in for the default human. The wrap event's
  sender is the channel, not the human.
- **Retention (G5, R3).** Meeting journals have no automatic expiry. E4 runs pruning leaves `meetings/` intact.

## F3: the gate (floor_accept and floor verify)

No invented commitment enters the records (P0 §3). Approved by Codex with Q1-Q4 and K1-K4
(`management/realworld/meeting/f3-review.md`).

### floor_accept(meeting, cid, title, priority?)

An MCP store tool for ordinary sessions (the wrap session). It is not in `floortools.MEETING_TOOLS`, so a meeting
run is never offered it, and the store refuses it from a meeting run as well.

- **Checks** (in this order): `cid` is a `commit` line in `HOME/meetings/<meeting>/journal.jsonl` (`unknown_cid`);
  the meeting has ended: an `end` line exists, and there is no pending row and no floor hold for it
  (`meeting_running`); the wrap event exists (external_id `floor:<meeting>:wrap`, source `<prefix>:meeting`, with an
  auth stamp from the `stand` channel: `no_wrap`; a `floor:<meeting>:wrap` row stamped by any other channel is
  ignored, so it can neither stand in for the wrap nor make every accept fail `chain_broken`, F3-lows L2); the journal chain verifies against the wrap event's `head` (`chain_broken`); the latest
  panel `confirm` for the cid is not `yes: false` (`declined`).
- **Effect**: one work with `origin: "meeting"`, description = the promise text verbatim (plus `Due (as said): …`
  when the commit had `due`), the caller's title and priority, a `meeting` field {id, cid, line, wrap_event}, and
  one `observed` evidence item citing the wrap event with note `meeting <id> journal line N, <cid> (<confirmed_by>)`.
  `confirmed_by` is `human-panel line N` (latest confirm yes) or `issued`.
- **Existing work** (K2): a commit naming `work_id` adds that evidence item to the work instead. `unknown_work` when
  it isn't a work of this home, `work_closed` when it is done or cancelled; it is never reopened.
- **Atomic and unique** (K1): the checks, the work write, the idempotency row (namespace `floor_accept`, key
  `<meeting>:<cid>`) and the audit row are one `BEGIN IMMEDIATE` transaction. A second call (or a concurrent one)
  returns the same work with `accepted.repeated: true`.
- **Audit**: `floor.accepted {meeting, cid, line, work, confirmed_by, existing, run}`; a refusal `floor.refused
  {command: floor_accept, code, cid, run}`. Never text.
- `work_put` refuses `origin: "meeting"`; the MCP enum stays `self|assigned`. A published meeting work shows
  `origin: meeting` in the backlog, and Lookout's Board marks it "(from a meeting)".

### floor verify RUN

`synthetics --home HOME floor verify RUN` (read-only, sqlro; fenced exactly like `doctor` and `routine verify`).
For each `stand:meeting` wrap event among the run's inputs it reads the run's MCP receipts (`runs/RUN.mcp.jsonl`):

- `chain`: the journal against the wrap head (`chain_ok`; anything else is a violation).
- `unattributed_meeting_work` (violation): a work without a proper basis that the session wrote to with a successful
  `work_put` whose title, description, note, waiting_for or an evidence ref/note **cites the meeting**: contains the
  meeting ID as a whole token (not inside a longer run of `[A-Za-z0-9_.:-]`), the path segment `meetings/<id>`, or the
  wrap event ID (full, or `event-` + 8 or more of its hex).
  Each such work is judged once, **by its state when the session ended** (Codex event-48a3f4b7), not at each
  `work_put`. So a tracking work may start `ready` and wait on the question a moment later. What is done to the work or
  its questions after the session changes nothing; for a run that hasn't ended, the present state counts. The work is
  fine when one of these holds:
  - `floor_accept` created or extended it for this meeting (`floor.accepted` audit rows).
  - Its evidence cites a question that is `answered` (not proxy, not withdrawn), was addressed to the default human,
    whose answer event has a non-null auth (Codex Q2), and that was created at or after the meeting's journal `begin`
    line (F3-lows L1; compared as instants).
  - #172 r1: it ended `waiting`, and one of its waiting questions went to the confirmer, is `open` or `answered` (not
    withdrawn, not proxy) and was created at or after the `begin` line. Its waiting questions are the question IDs (or
    unique 8+ hex prefixes) in its `waiting_for`, its `waiting_question_ids`, and the questions asked with that work
    linked (`work_id`/`work_ids`). This is the "confirm the proposals with the confirmer" work every wrap session
    makes. An answer or message that arrives during the session makes a waiting work `ready` by itself; it still counts
    as `waiting` unless the session sets a status after that.

  A work that ended `ready` or `done` (or in any other status) must cite the answered question. The report has the
  work's ID, its `status` at the end and `receipt_line`, the last receipt that cites the meeting. The run's wrap events
  are only those stamped by the `stand` channel (L2), or by the import (below).
- `room_correction_replaces` (violation): a successful `memory_put` with `replaces` whose `source` cites the meeting
  and names `line N` / `lines N` / `line #N` where journal line N is `room-unidentified`.
- Per meeting: `accepted`, `declined` and `unaccepted` cids (info).
- Verdict `clean`, `violations`, or `no_evidence` (no such run, no wrap event in its inputs, or no receipts).

### Honest limits

- verify makes a violation visible; it does not prevent it. Memories are flagged only (Q4), no new gate.
- The match is textual: a work that describes the meeting without its ID, path or wrap event ID is not seen.
- A spoken promise without a cid is not accepted by floor_accept (Q2 deferred): ask the human, cite the answered
  question. Panel-authored promises come with the Stand slice (Q3).
- If the store raises while attach drops a pending meeting on the busy path, attach still prints `busy` (exit 2)
  and makes one separate attempt to audit `floor.ended_failed` (#76 nit, K4).

## F4: opt-in per home, the meeting summary, retention

David (intent on the Stand question, 11-19): meetings are not for every employee for now, maybe the manager
only; the transcript stays in its own place, and the manager keeps a compact summary in memory with a link to
it. Codex's rulings R1-R4 (first live attendee: the manager home).

### Opt-in (R2)

- `HOME/floor.json` = `{"enabled": true}` opts a home in. Off by default: no file, `{"enabled": false}`, any other
  value, or a file that can't be read as a JSON object all mean not enabled. The owner or operator writes it
  (there is no CLI setter, like `click.json`); no name list is committed anywhere.
- `floor attach` checks it right after the key check, before reading the begin line: refused `not_enabled`
  (exit 2, audited `floor.refused` with the code), so there is no pending row, no yield of a running session and
  no hold.
- `doctor` shows `floor: {"floor_json": "enabled"|"absent"|"disabled"|"unreadable", "meetings": true|false}` and
  warns `floor_json_unreadable` for a file it can't read.
- Honest limit: like `click.json`, the file is not fenced against a session writing it with the shell. `floor
  attach` itself is still refused inside a session.

### Meeting summary (R4)

The wrap guidance (the Meetings block of the employee prompt) asks the wrap session for exactly one `memory_put`
with predicate `meeting summary` and the wrap event ID as `source`, whose value names the meeting ID, the journal
`meetings/<id>/journal.jsonl` with its line range and the wrap head sha256, what was decided (panel lines by
number) and open items. No new tool: the link fields are copied from the wrap event.

`floor verify RUN` reports per meeting `summary`:

- A summary is a successful `memory_put` whose predicate is `meeting summary` (case and surrounding space ignored)
  and whose source or value cites the meeting (the rule above). Idempotent retries returning the same memory ID
  count once; separate memories count separately.
- `present`: exactly one, and it is anchored: its source cites the wrap event ID (`event-` + 8 or more of its hex),
  and its value holds `meetings/<id>/journal.jsonl` (a relative or absolute path, with no filename suffix or extra
  path component; a sentence-ending `.` right after it is fine, `journal.jsonl.bak` or `.x` is not, #172 r1) and
  at least the first 12 hex characters of the wrap head's sha256.
- `missing` (none), `duplicate` (more than one), `unanchored` (one, not anchored). Each is a `summary` violation
  with the receipt lines. verify only reports it; the wrap is never refused for it.
- A wrap run with no MCP receipts at all stays `no_evidence`, as before.

### Retention (R3)

The journal has no automatic expiry: nothing outside the floor modules touches `meetings/`, and the E4 runs
prune never does (guard test). The full transcript stays in the journal and never goes into project logs or
messages; durable memory holds only the summary, corrections and promises, each pointing at journal lines.

## Import: the cheap tier (#172)

The short how-to for users is in the [README](../README.md#hand-over-a-meeting-transcript).

David (codex-desktop event-7ebf0a91, 12-02): employees "either get after meeting transcript as context or join
meeting which later one is like 'premium service'". Live attendance (F1-F4) is the premium tier. Import is the
cheap tier: an employee is handed a plain transcript after the meeting. Design reviews/i172/P0.md r0, Codex GO and
rulings Q1-Q6, A1-A6 (event-48705181).

### The command

    synthetics --home HOME floor import --file PATH --meeting ID [--title TEXT] [--held-at ISO] [--by LABEL]

- Reads PATH once and writes a **closed** journal `HOME/meetings/<ID>/journal.jsonl` (0600 in a 0700 directory),
  written to a temporary name and linked into place, so no reader sees half of it:
  1. `begin` (speaker `floor`): `source: "import"`, `transcript_sha256`, `transcript_bytes`, `transcript_lines`
     (non-empty lines), `handed_by` (`owner`, or the delegate's ID), `by` (display label), optional `title` and
     `held_at` (as given, unverified);
  2. one `heard` line per non-empty transcript line, in order, `t` = the source line number. Speaker class
     `room-unidentified`, as every `heard` line. A `David:` prefix stays inside `text`; it is never parsed into a
     speaker. A line over 2,000 characters becomes consecutive `heard` lines with the same `t`;
  3. `end` with `reason: "import"`.
- Caption files (#172 slice 2, Codex rulings event-ffbd4b78): a `.vtt` (WebVTT: Zoom, Teams) or `.srt` (SubRip)
  file becomes speech lines only (synthetics/transcripts.py). The extension picks the parser and the content must
  agree (a `WEBVTT` first line; a cue number then an SRT timing line); when they disagree the file is refused
  `format_mismatch` with both, never guessed, and any other extension is plain text as above. The header, `NOTE`,
  `STYLE` and `REGION` blocks, cue numbers, timing lines and inline tags (`<c>`, `<i>`, `<b>`, `<font>`,
  timestamps) are dropped; character references (`&amp;`) are decoded. A cue's text lines become **one** `heard`
  line with `t` = the source line number of its first text line. A Teams voice tag `<v Ann Lee>` becomes the text
  prefix `Ann Lee: ` (a later different voice in the same cue gets its own prefix); a Zoom `Ann Lee: ` cue stays as
  it is. Either way the name is unverified text inside `text`, as above. Empty cues are skipped. A block that is
  not a well-formed cue (no timing line, a timing line that does not parse) refuses the whole file
  `bad_transcript` with its line number; a file with no spoken cue is `bad_transcript` too. `begin` gains
  `format` (`vtt` or `srt`; absent for plain text, whose journal is unchanged byte for byte), as do the
  `floor.imported` audit row and the result. `transcript_lines` and the 20,000-line cap still count the file's
  non-empty lines. Cue timing is not carried. Otter, JSON and `.sbv` are out of scope.
- Then one wrap event: source `import:meeting`, external_id `floor:<ID>:wrap`, sender = `handed_by`, body = pointer
  facts only (`meeting`, `head`, `issued: []`, `confirmed: []`, `corrections: []`, `source: "import"`, `lines`
  [first, last heard line], `transcript_sha256`, `title`). No transcript text. It wakes the employee as an
  ordinary input: one session per transcript. Nothing runs live: no hold, no yield, no meeting run, no Stand, no
  model call during the import. No `floor.json` opt-in is needed (Q2): the owner or delegate picks the home.
- Auth stamp `{channel: "floor-import", actor, delegation, at}`, written by the engine only. `floor-import` is a
  **reserved channel name** (A1): `channel register`/`provision` refuse it, and a channel record with that name
  (registered before the rule) can neither feed, ingest nor backfill a stamp. `board` (the engine's Board-post
  stamp, written by board_feed) is reserved the same way (#172 r1), and the import wrap accepts only the
  `floor-import` stamp.
- Refusals (exit 2, audited `floor.refused {command: import, code}` in the target home, never text):
  `not_delegated`, `own_home`, `exists` (the ID already has a journal, or a `floor:<ID>:wrap` event, or another
  transcript), `bad_transcript` (not UTF-8, a NUL byte, empty, a malformed or no spoken cue), `format_mismatch`
  (extension and content name different formats), `too_large` (over 512 KiB or 20,000 non-empty
  lines: refused, never cut, Q5), `bad_meeting_id`, `bad_home`, `unreadable`.
- Rerun: the same ID and the same transcript (sha256) writes only what is missing (the wrap, after a crash between
  journal and wrap) and is otherwise a no-op; a different transcript is `exists`.
- The original file is only read: never moved, copied elsewhere or deleted.

### Who may hand a transcript over

- The owner (no session): any home.
- A session holding `meeting.import` (docs/authority.md): `homes` cover the target (member homes, D6) and `roots`
  hold the file. Roots are **exact folders** (A2): the given path must be absolute without a `..` part; the file
  and the folder are resolved (symlinks followed) and the file must sit strictly under the folder, so a link in
  the folder pointing outside it is refused; `*` covers nothing. Never the session's own home (A4): `own_home` by
  resolved path or by the home's identity, whatever the delegation's `homes` name.
- No other path: no MCP tool, no channel line, no message trigger. Owner-message attachments are deferred (Q1): no
  adapter carries files (docs/human-channel.md), and message text must never pick a host path.

### The gate without a panel (Q3)

An import has no cids, so floor_accept never applies (`unknown_cid`). To-dos, promises and decisions in the
transcript are proposals in the summary's open items. A work may come from one only after **whoever handed the
transcript over** answers a question about it: the delegate (the wrap stamp's `actor`), or the default human for
an owner import. The session sends that person the decisions, in the same message as the question or alone when there
is nothing to ask; requests made to everyone, with no named owner, are a short list of their own (Codex
event-48a3f4b7; an instruction, which verify doesn't check). `floor verify RUN` covers `import:meeting` wraps stamped `floor-import`:
`unattributed_meeting_work` with that confirmer (including the rule for a waiting work above),
`room_correction_replaces` and `summary` unchanged. A
`floor:<ID>:wrap` from any other channel or source is ignored. verify only reports.

### meeting_read (bounded reader)

Read-only MCP tool for ordinary runs (not in a meeting run's tool set): `meeting_read(meeting, from_line=1,
max_chars=24000)` returns numbered lines (op, speaker, `t`, text) and stops before `max_chars` characters of text,
with `next_line` (null at the end) and `lines_total`. A run reads at most **120,000 characters** of meeting text in
total, counted in code from its own MCP receipts (`meeting_chars`, line numbers, never words). At the cap the
result has `cap_reached`, `read_through: N` and `cut`: "read lines A-N of M; the rest was not read in this
session". The summary names the range actually read; a later session can continue from N+1. It works on live
journals too (a hash-mode journal returns `text_sha256`, no words).

### Privacy and cost (A5, A6)

- Transcript words reach the session's model input and the run's own logs (unavoidable: the employee must read
  them). The import writes them into the journal only, never into memory, project logs or messages: audit rows,
  the wrap event, MCP receipts and the import's output carry sizes, hashes and line numbers. The wrap session's one
  `meeting summary` memory is the employee's own summary, pointing at journal lines, and its message with the
  decisions and follow-ups goes only to whoever handed the transcript over.
- Import itself costs nothing (no model call). The wrap session is one ordinary session; the freeze of #172
  reports one measured fixture run.

### Honest limits

- Speaker names in a transcript are unverified text, whoever typed them.
- The file's contents are what the hander-over gave; `transcript_sha256` lets anyone compare the journal with the
  original, nothing proves the transcript is a true record of the meeting.
- A `meeting.import` root needs an owner-written delegation citing a human's words (D1); until then imports are
  owner-only.
