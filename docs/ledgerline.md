# Ledgerline: checkable evidence of a run's tool calls (issue #17)

Reviewers could not establish what a session had actually read: an MCP receipt recorded the call's arguments
and `success`, but nothing about the result. A dream whose `event_search` page spilled out of the client's
display still showed `success: true` (Vesper's run-30546289). Ledgerline adds result facts to the receipts,
a JSON-lines export and a check of a dream's checkpoint. Everything is local, read-only and stdlib; there is no
continuous sink and no OTLP. Approved as P0 by Codex (event-5ced3aac, conditions C1-C5).

## E1: receipt result facts and the hash chain (`synthetics/mcp.py`, `synthetics/ledgerline.py`)

Each line of `<home>/runs/<run>.mcp.jsonl` keeps `{at, run_id, tool, arguments, success, error?}` (view_put and
self_note text still redacted) and gains:

- `result` (successful calls): `{bytes, sha256}` of the exact text `tools/call` sends back, plus, never bodies:
  - `event_search`, `memory_search`: `ids` (in order, at most 200, `ids_cut` beyond), `count`, `created_first`,
    `created_last`, and as returned `capped`, `since`, `unread_from`, `next_cursor`, `truncated_from`;
    `truncated` lists the items whose `body_truncated` is true with `created_at` and `body_len`.
  - `event_get`: `id`, `created_at`, `body_len`, `body_offset`, `returned_chars`.
  - `employee_context`: `bytes` and `sha256` only. Any other tool: the result's record `id` if it has one.
- `result_error`: the exception type, if computing the facts failed.
- `prev_sha256`: sha256 of the previous line's bytes (`null` on the first line), written under an exclusive
  `flock` together with the append.

A receipt failure (hashing, tail read, write, fsync) never fails or alters the tool result (C4); it is reported
on stderr as before. At run end (`run_finish`, `run_fail`, `recover_runs`) the run record gets
`receipt_chain {head_sha256, lines}` (`{null, 0}` when the run made no call), so the head is anchored outside
`runs/`, in the run row and its `run.finished` / `run.failed` / `run.interrupted` audit row.

## E2: `synthetics --home H export runs [--run R | --since T] [--audit] [--out FILE]`

Writes JSON lines (stdout, or `--out` with mode 0600). It opens `state.sqlite3` read-only (`sqlro`), never a
Store, and writes nothing in the home. Lines:

- `kind: run`: `{run_id, status, started_at, finished_at, cost, event_ids, receipt_chain}`. A run recorded since
  #177 also carries `work_ids` and `attribution {recorded: true, how: {work_id: [woke|wrote|sent]}}`: the works the
  run touched, recorded at write time in the home's `run_works` table and folded onto the run at its end (woke
  first). `work_ids: []` means recorded, none touched; a run from before #177 has neither field.
- `kind: mcp.call`: `{run_id, seq (line number), at, tool, success, args, args_sha256, line_sha256, prev_sha256,
  result, error_code | error}`. `args` is an **allow-list**: IDs, references, enums, numbers, timestamps and `key`
  (`ledgerline.ARG_KEEP`) are kept; free text (`body`, `value`, `note`, `description`, `text`, `reason`, `review`,
  `query`, `title`, ...) and any key not named becomes `{bytes, sha256}`; omissions keep only `from`.
  `args_sha256` covers the arguments as stored, so view_put/self_note are hashed only in their redacted form.
  An error exports its leading `code:` token, otherwise `{bytes, sha256}` of the text.
- `kind: audit` (with `--audit`): `{seq, at, action, record_id, data_sha256, fields}`; `fields` holds only the
  per-action allow-list in `ledgerline.AUDIT_FIELDS` (`authority.*`, `run.*`, `event.received`, `work.*` without
  title/description/note, `routine.*` checkpoint fields, `roster.view`/`roster.self`, `channel.registered` id).
  An action with no entry exports no `fields`. No allow-listed name matches a credential pattern (static test).

Query strings and work titles are hashed (Codex Q2); there is no clear-text flag.

## E3: `synthetics --home H routine verify RUN [--spill-bytes N]`

For a dream run, reads its `routine.rearmed` audit row (`coverage {run, cutoff, through, omissions}`), the
previous dream checkpoint (the preceding `routine.rearmed` row of the same routine; none means 1970, C3) and its
receipts, and builds the contiguous read chain per stream (events, memories):

1. A `since=` page continues the chain when its `since` ≤ the chain end, a `cursor=` page when its cursor is the
   previous page's `next_cursor`. Its end is `created_last`, or the cutoff when `capped` is false.
2. A page the client did not display whole stops the chain at its `created_first`. With an executor stream
   (E4 below) this is **observed**: the receipt's `tool_use_id` joins the stream's `displayed` fact, and the page
   counts as seen only when its shape is `full` and its sha256 equals the returned `result.sha256`; otherwise the
   break is `spilled` (`spill: observed`). A receipt without a join (a run before E4, a `stream_output: false`
   session, an `unknown` shape) falls back to the prediction: a page whose `result.bytes` exceeds the spill
   threshold (default 32000, F2's `max_bytes`) is `possibly_spilled`. **That is predicted, not observed** (C2);
   `spill_check` says which applied (`observed`, `mixed: N observed, M predicted`, or the predicted note).
   A smaller re-read of the same range (same `since`, or the same `cursor`, at a lower `max_bytes`, as the dream
   guidance says) heals the break: verify keeps scanning, and a spill counts only if no seen page carries the
   chain past its `chain_at` (where the spill stopped the chain: its `from`, unless the chain already stood further
   on); healed spills are listed under the stream's `healed` (B1, r2).
3. A `truncated` item is unread unless `event_get` receipts for its ID cover `0..body_len`; the chain stops at its
   `created_at`. An `event_get` receipt covers only when its `result.bytes` is at or under the spill threshold: a
   plain `event_get` of a large body can spill too (listed under `spilled_event_get`). For a plain `event_get`,
   `body_len` and `returned_chars` come from the returned body.

**Scope: a dream's own reads (G1).** Verify reads only this run's receipts. Reads made in another session (for
example an ordinary catch-up session) never support this dream's checkpoint, so a dream that advances
`covered_through` over material it did not read itself is `overclaimed`. The dream guidance says the same; the
output carries it as `scope`.

**What is verifiable (G3).** Only MCP reads leave receipts. Opening a spilled result's saved file with the
client's own file tool leaves none, so it can't support a checkpoint: re-read with a smaller `max_bytes`, or
read a large body with `event_get` chunks (`body_offset`). Each break and each stream also prints the page's
`unread_from` (G4), to match against an omission's `from`.

Verdict: `overclaimed` (with `first_unread`) when `through` is past the smaller chain end or an omission's `from`;
`spilled` (observed) / `possibly_spilled` (predicted) / `unread_truncated` when a break in the chain has no recorded omission at or before it;
`consistent` otherwise; `no_evidence` for an unknown run, no `routine.rearmed` row for a dream by this run (C3),
no receipt file, or `since=` receipts written before E1. `chain` reports `chain_ok`, `chain_broken`
(an edited line, or a head that differs from the anchored `receipt_chain`), `unanchored` (still running,
finished before E1, or lines without `prev_sha256`) or `no_receipts`.

## Access (C5)

`export runs` and `routine verify` use doctor's G4 fence (`cli._doctor_gate`): the owner on any home; a session
on its own home, or on another home only with an active `worker.manage` / `adapter.manage` / `runtime.request`
delegation covering it (`adapter.manage` is scoped by labels, so today it covers no home)
(audited `authority.used`); otherwise `own_home_only`, audited `authority.refused` with `what` naming the command.

## Honest limits

- A receipt proves what the MCP server returned, not what the model attended to.
- A session can rewrite its own `runs/` files and, by stripping its environment (it then looks like the owner), the run record too
  (`docs/authority.md` §0). The chain and anchor make an edit visible; they are not a sandbox.
- `covered_through` is one timestamp for both streams, so the verdict uses the smaller chain end.
- A capped page's chain end is its `created_last`, though items tied on that timestamp may sit on the next page.
  A `through` equal to it is accepted because `since=` is inclusive: the next dream re-reads every item at that
  timestamp, so nothing is skipped (L1).
- Verify judges one run (G1): a catch-up read in another session doesn't count for this dream (L3).
- E4's `displayed` facts are what the client reported in its stream, not what the model attended to; a session
  can rewrite `stream.jsonl` like its receipts (the `stream_chain` anchor makes that visible). The join needs the
  client to pass `claudecode/toolUseId`; a client that stops sending it leaves receipts unjoined, and verify
  falls back to the prediction. A receipt whose `tool_use_id` has no matching `displayed` line (a run that timed
  out mid-stream, a reducer failure on that line) is judged by the prediction too: a missing join never upgrades a
  page (E4-r1 G4).
- Opening Claude Code's saved spill file with the client's own Read tool leaves only a Read `tool_use` (its input
  sha) in the stream, no MCP receipt: E4 does not heal a spill that way, and verify still doesn't count it as a
  read (G3). Re-read with a smaller `max_bytes` or `event_get` chunks.

## E4: the executor stream and runs/ retention (Codex event-8b40b227, C1-C6)

Proposal `reviews/E4/proposal.md` (Vesper's workspace), approved with Q1 E4-B (no raw stream on disk).

- **E4a, join key.** The MCP server reads `params._meta["claudecode/toolUseId"]` (a plain token, at most 128
  characters) and adds it to the receipt as `tool_use_id`. The response bytes are the same with or without it.
- **E4b, display facts.** `brain.py` runs the session with `--output-format stream-json --verbose`. stdout is a
  pipe read line by line by a reducer thread (`ledgerline.StreamReducer`); raw lines, which hold everything the
  model saw (other people's messages, memory values, private views, shell output), are never written to disk. The
  reducer appends facts to `runs/<run>.stream.jsonl` (0600, `prev_sha256` chain, head anchored in the run record
  as `stream_chain`, only when the file exists). One line per event, keys limited to `ledgerline.STREAM_ALLOWED`:
  `init {model, claude_code_version, tools, mcp_servers [{name, status}]}`; `tool_use {tool_use_id, name,
  input_bytes, input_sha256}`; `displayed {tool_use_id, shape, bytes, sha256, reported_chars?,
  reported_kb?, saved_outside_home?}` with shape `full`, `spilled` (the client's "exceeds maximum allowed tokens" form),
  `preview` (`<persisted-output>`), `error`, or `unknown` (never guessed); `reported_kb` (#64) is the number in the client's own "Output too large
  (58.6KB)" line, read only from shape `preview` and only directly after the marker (a probe's 60 000 characters
  were printed as 58.6KB; another unit or wording gives no key; an output that itself begins with the client's two
  lines would be read as one, as the shape already is); `turn {text_blocks, text_bytes}`;
  `result {subtype, is_error, num_turns, total_cost_usd, duration_ms}`; `stream_error {stage, type}`;
  `reader_detached {join_seconds}` (below); `shell_net {tool_use_id, tool, host, port, class}` (#141, below). Never text,
  input, thinking, paths, cwd, session ID, socket path, credential expiry or memory paths (static test,
  `STREAM_FORBIDDEN`). The stream's `result` line is kept apart before any reduction and written to
  `<run>.claude.json` as json mode wrote it, so cost, budget-cap and error handling are unchanged; a reducer or
  stream-file failure only means fewer facts.
- **Shell network targets (#141 D3).** For each Bash `tool_use` whose input is not masked, the reducer reads the
  command text with `ledgerline.shell_targets` and writes one `shell_net` fact per target: `tool` is `curl`, `wget`,
  `nc` (also ncat/netcat; a listener `-l` is skipped) or `url-literal` (any `http(s)://`, `ws(s)://` or `ftp://`
  literal elsewhere in the command, including inside `python3 -c` or `node -e`); `host` is the URL's host with the
  userinfo dropped (a name or an IP; a variable or anything else is skipped); `port` is the given port or the
  scheme's default; `class` is `loopback` (localhost, 127/8, ::1, 0.0.0.0), `private` (any other non-global IP, a
  single-label name or `*.local`) or `public`. Never the path, query, fragment, userinfo or the command. At most 20
  per call, deduplicated. When the run ends (finished, failed or interrupted) the store writes one `shell.net` audit
  row per fact (`{run_id, tool_use_id, tool, host, port, class}`, record_id = the run). It is a heuristic over
  command text: visibility, not a boundary (docs/spyglass.md).
- **Escaped pipe holder (E4-r2, Rowan B1).** After the CLI exits and its process group is stopped, the worker
  waits at most `ClaudeBrain.READER_JOIN` (10 s) for the reader. A descendant that left the group (setsid and a
  double fork) can still hold the pipe's write end; closing the stream then would block until that holder exits,
  past `timeout`. So if the reader is still alive, the worker leaves the stream to the daemon reader, writes
  `reader_detached`, ignores later lines and keeps what was read (the result line included). Limit: that pipe's fd
  and the reader thread stay open until the holder exits; a stream session can take up to 10 s longer than json mode
  in this case (Rowan's probe: 25 s holder → 10.2 s, was 25 s; json 0.4 s).
- **Fallback (C1).** `runtime.json` `"stream_output": false` restores the pre-E4 `--output-format json` path
  exactly (same argv and files). It is optional: a config without it stays valid and keeps its digest. Change it
  with `synthetics --home H runtime request --set stream_output=false --reason R --by ID` (not employee
  self-service); it applies when the worker restarts or loads the config.
- **E4c.** `routine verify` judges each joined page by what was displayed (step 2 above). The display threshold
  is host-specific: on Vesper's host Claude Code 2.1.326 showed 40 105-character MCP results whole and spilled
  70 240 (token-based; both were repeated padding, so neither is a safe size for real text), so the predicted 32 000 over-flags; it stays for runs without a join (C5), since
  over-flagging is the safe direction.
- **Bounded work_list (#64).** The MCP `work_list` is a page of at most `max_bytes` (1024-32000, default 32000):
  open work by default, `closed_count` for the rest, title/waiting_for/description/note cut to 300 characters,
  evidence counted; `next_cursor` continues and is refused once a listed work changes. `Store.work_list` (engine,
  snapshot, Lookout, CLI) is unchanged.
- **Compact work_put echo and bounded work_get (#64, `synthetics/workecho.py`).** The MCP `work_put` result is a
  short echo under 4 KB: `id`, `title` and `waiting_for` (cut to 300 characters with `<field>_len`,
  `<field>_truncated`), `status`, `priority`, `wake_at`, `waiting_question_ids`, `updated_at`, `set` (the names of
  the argument fields the call gave, not a diff), `evidence_count`, `evidence_added` (the stored form of the items
  this call appended, newest kept within 3 000 bytes, `evidence_added_truncated` when cut) with
  `evidence_added_count`, `evidence_floor`/`reopened_at` on reopened work, `cancellation` (reason cut to 300),
  `publish`, and `full_record: "work_get"`; `resolved` and `yield` are added as before, outside the 4 KB. The MCP
  `work_get` takes `max_bytes` (1024-32000, default 32000): a work that fits comes back exactly as
  `Store.work_get` returns it. A larger one keeps its fields (description and note cut to 300 characters when the
  rest would take more than half the budget) and returns the newest evidence that fits, with `evidence_total`,
  `evidence_partial: true`, `evidence_from` (index of the first item shown) and `evidence_next_cursor`; pass it as
  `evidence_cursor` for older items. `Store.work_put`, `Store.work_get`, the CLI, the engine and `floor_accept`
  keep the full record. **Known limits:** the echo no longer repeats earlier evidence or the description and note;
  `work_get` is the read for those. A same-key replay echoes the stored work; its `evidence_added` is the last
  items stored, which after later calls may not be the ones the first call appended.
- **Export.** `export runs` adds `kind: stream` lines: `{run_id, seq, stream_kind, line_sha256, prev_sha256,
  facts}`; a field not allowed for its kind becomes `{bytes, sha256}`. Same fence as the rest of export.
- **What the facts say about other people.** Only sha256 of displayed text that may contain their words (the
  same exposure as E1's `result.sha256`). Claude Code's own spill files outside the home are not covered by
  the retention below or by export: see "Execution and limits" in the README (#64).

**runs/ retention (Codex Q2, C3).** `Store.runs_prune`: keep 30 days and at most 200 MB per home's `runs/`
(`runtime.json` `runs_keep_days`, `runs_max_mb`, both optional). Only regular files named `<run-id>.<suffix>`
directly in `runs/` for a known run that is `finished`, `failed` or `interrupted`, oldest first; never a symlink,
a directory, a file of an unknown run or anything outside `runs/`. Never pruned: a running run, the newest 50, a
run named by a routine's `coverage.run`, `rearmed_by_run` or `last_review.run`, a run cited as work evidence (a
`ref`, or `run-<hex>` inside an evidence ref or note), a run cited in any memory's `source` (active or superseded;
a full ID or a prefix of 8+ hex pins every run it names; E4-r1 G1), a failed run whose cost is unknown (cost
backfill reads its `claude.json`). **Limit:** a run named only in other prose (a work note, a message, a private
view, a self note, a review file) is not pinned; cite it as evidence or in a memory's `source` to keep it. The run rows and their
`receipt_chain` anchors stay, so a pruned run verifies `no_receipts` with the anchor visible; cost comes from the
row. The worker prunes at an idle point at most once per UTC day; `synthetics --home H prune-runs [--dry-run]
[--keep-days N] [--max-mb N]` runs it by hand: the owner on any home, a session on its own home only (refused
`own_home_only` otherwise, audited `authority.refused`; an allowed session prune is audited `authority.used`).
A session prunes by exactly the configured rules (E4-r1 G2): `--keep-days` and `--max-mb` are owner-only
(`owner_only`, audited), and `runs_keep_days` / `runs_max_mb` are owner config in `runtime.json`, not
self-service (`runtime_restart` refuses them).
The size bound counts only the files a prune manages (E4-r2, Rowan L2): files of unknown runs and other names
are never removed and never drive the size pass, so they can't make it delete young runs; the result reports them
as `unremovable_bytes`, with `over_bound_after` for `runs/` as a whole.
No approval step. A prune that removes something writes audit `runs.pruned {runs, files, bytes, oldest, newest,
kept_pinned, size_before, size_after, unremovable_bytes, over_bound_after, ...}`. Doctor reports info `runs_size`
when `runs/` is over 80% of its bound, and warning `runs_over_bound` when it is over (after the daily prune that
means pinned, newest, running or unknown files fill it). The worker checks the day once per process day, not on
every idle poll (E4-r2 L1); a failed prune is reported once and retried the next UTC day.

Measurements (C4) are in the E4 build handoff.

## Tests

`tests/test_i17_ledgerline.py` (E1, chain, C4) and `tests/test_i17_export_verify.py` (E2 allow-list, static
credential names, unchanged home bytes; E3 fixtures incl. the run-30546289 shape; C5 fence).
`tests/test_e4_stream.py` (E4a join key, reducer shapes and allow-list, C1 json fallback and identical results,
timeout, E4c observed verdicts, stream export) and `tests/test_e4_retention.py` (bounds, pins, file rules, dry
run, C3 unchanged costs/Lookout/doctor/recovery, CLI fence, once-a-day idle prune), and `tests/test_e4_r2.py` (escaped pipe holder, reducer detach, idle-poll
cache, unremovable bytes, doctor `runs_over_bound`).
