# Lantern: the optional telemetry exporter

Lantern sends a company's work, run and question activity to a telemetry server
(noteling/synthetics-telemetry, ingest contract v1 in its `docs/contract.md`). It
is **off unless the owner writes a config**. It runs as one process per company,
separate from every worker: a slow or unreachable server can never delay a
session, and the worker code is unchanged.

Issue noteling/synthetic#177 item 2. Design: P0 r0 (Vesper), approved by Codex
with F1-F3 and rulings Q1-Q7.

## What it sends, and what it never sends

Each pass opens every listed home's `state.sqlite3` **read-only**
(`sqlro.connect_ro`), reads the `audit` rows after that home's cursor and maps
them through a closed allowlist:

| audit action | envelope | data |
|---|---|---|
| any `work.*` row (every one carries the whole work) | `work.upsert`, id `<employee>:<seq>` | work_id, title, status, kind (`routine` when the work has a routine), priority, waiting_for, wake_at, waiting_on (question ids), updated_at. `assigned_by` stays null (not recorded structurally) |
| the same row, when it carries evidence items the work's previous audit row did not | `work.evidence`, id `<employee>:<seq>:ev` | per item: level, kind, ref ≤300, note ≤200 |
| `run.started` | `run.started` | run_id, started_at, work_ids (the works that woke the run, #177 (1)) |
| `run.finished`, `run.failed`, `run.interrupted`, `run.cost_backfilled` | `run.ended` | run_id, started_at, ended_at, outcome, cost_usd (null when unknown), work_ids, attribution: `recorded` (#177 (1)), else `inferred` (waking events' work ids and messages sent during the run), else `none` |
| `question.asked` | `question.opened` | question_id, to, to_kind (from the company roster; unknown `employee-…` ids are `employee`, anything else `system`), work_id, asked_at |
| `question.answered` / `question.resolved` → `answered`; `question.closed` (answered by proxy) → `closed`; `question.withdrawn` → `withdrawn` | `question.closed` | question_id, outcome, closed_at |
| everything else (`memory.*`, `event.*`, `outbox.*`, `authority.*`, …) | nothing; the cursor still moves past it | |

Plus `employee.seen` (name, role) at most once per 15 minutes per home, id
`<employee>:seen:<UTC minute>`. Name and role come from the company roster
(the official profile) when it has a non-retired entry for the employee, each
field falling back on its own to the home's identity row, which can be stale.

## Contract 2 (Now v2)

With `"contract": 2` in the config, every line is a contract v2 envelope
(`"v": 2`), and two things are added (telemetry `docs/contract.md` v2):

- **`run.ended` gains `failure`**: null unless the run failed. Otherwise
  `provider_quota`, `provider_outage`, `provider_auth` or `host_slept` from
  the run's provider refusal (#98, #138, #142); else `timeout` when the engine
  stored `failure_kind: "timeout"` on the run (the Claude or Codex session hit
  its time limit); `host_slept` too when it stored `failure_kind: "slept"` (a
  timeout spent mostly asleep, docs/provider-pause.md); else `error`, including older runs. The class comes from
  those two structured fields, never from the error text.
- **`employee.health`**, id `<employee>:health:<UTC minute>`, sent when the
  observation changed or 2 minutes have passed since the last one, at most once
  per minute. The server classifies it into down, AI failing, stuck, working or
  idle with per-tenant thresholds. Data:
  - `alive` and `alive_how`: Lantern reads `<home>/worker.lock` as plain text
    (it never locks it: a lock probe could make a starting worker exit busy),
    then `kill(pid, 0)`, then `ps -o command= -p pid`, which must contain
    `-m synthetics`, `--home <home>` and `serve` (this guards against a reused
    pid). No lock file, a dead pid, or another program → `false`. An empty or
    non-numeric pid (a worker between opening and writing the file), a pid
    owned by another user, or a failed `ps` → `null`, which means "could not
    tell" and never counts as down.
  - `paused`: from `<home>/shared/status.json`, only `session.paused`'s
    reason (`daily_limit`, `provider` for provider_unavailable,
    `recent_failures`, `host_slept`, anything else `other`), kind (quota,
    outage, auth, slept) and `next_try_at` as `until`. Null without a pause or
    without the file.
  - `inbox_pending` and `inbox_oldest_at`: the count and oldest receipt time of
    pending inputs that would wake a session (the engine's start gate,
    `Store.event_waking`). Left out: a background input younger than
    `BACKGROUND_MAX_DELAY_SECONDS` (4 h; an older one wakes a session, so it
    counts, as does one without a stamp), and the `work_due` inputs of a
    routine that is quarantined or not ready (`Store.admission_held`).
  - `observed_at`: the UTC minute.

These are counts, enums, booleans and times only; no text field is added.

**Rollout order.** A v1 server rejects every v2 line, and Lantern moves its
cursor past rejected lines, so those rows would be lost. Deploy the v2 server
first, then set `"contract": 2`. The default is 1, which sends exactly what
earlier versions sent.

Every SELECT names only these columns and JSON paths, so descriptions, notes,
run summaries and events, message, question and event bodies, memories and the
evidence `check` blob never reach the Lantern process. A test plants canaries
in all of them and checks that no sent byte contains one.

Text that does leave is made safe the same way every time (the same id always
carries the same payload):

- **Local paths (F1).** A `file` evidence ref is sent relative to the company
  root when it is under it, otherwise as its basename only. In titles,
  waiting_for, notes and refs, the company root prefix is removed and any
  `/Users/<name>` or `/home/<name>` becomes `~`.
- **Secrets (D5).** A field in which the Satchel detector finds a secret is
  replaced whole by `[masked: <kinds>]`.
- **Caps.** Text over its contract cap is cut with `…` and counted in the
  state file. Nothing is ever sent over cap.

Evidence `kind`: a `https://github.com/<owner>/<repo>/pull/<n>` URL → `pr`; 40
hex → `commit`; `message-`, `event-`, `question-` ids → `answer`; `memory-`,
`run-`, `work-` ids → `other`; a local path → `file`; another URL → `url`;
anything else → `other`. PR numbers are never guessed into URLs.

## Config (owner-written)

`<company root>/lantern/config.json`. The company root is the directory that
holds the employee homes and `company/`.

```json
{"v": 1,
 "url": "https://telemetry.example/v1/ingest",
 "interval_s": 30,
 "contract": 1,
 "homes": {
   "employee-0dd65b419de4483a8cefd6899bea5fa8": {
     "home": "/abs/path/to/homes/internal-maintainer",
     "token_file": "/abs/path/to/secrets/vesper.ingest-token",
     "start": "now"}}}
```

- No config file, or a home not listed: nothing is opened or sent for it.
- `url` must be `https://`. An `http://` URL is refused unless the command is
  given `--insecure-dev` (a local test server).
- One ingest token per home, in its own file. The file must be a regular file
  owned by the user running Lantern, with no group or other permission bits
  (`chmod 600`). The token is read at send time and is never logged, printed
  or written to the state file. The server's token label must be the employee
  id: each envelope's `source` is the employee id.
- `start`: `now` (default) sends the current state of every open work and every
  open question (`question.opened`, contract fields only, ids
  `<employee>:snap:<cursor>:<question id>`) and then only what happens next.
  The cursor and that snapshot come from **one read transaction (F2)**, so no
  update can fall between them. `all` replays the whole audit history (a
  deliberate backfill, set per home).
- F4: a home whose state has no `questions_snapshot_seq` (it started before
  open questions were snapshotted) gets one catch-up: every question open at
  that pass is sent as above, and the seq is recorded once the server took it.
  A question asked after the home's cursor may arrive twice (snapshot and its
  own row); the server keeps one row per question id, so the repeat changes
  nothing.
- `contract`: 1 (default) or 2; see Contract 2 above. Any other value is
  refused.
- The config is re-read every pass, so edits apply without a restart.

## State

`<company root>/lantern/state.json`, mode 0600, written atomically. Per home:
cursor (last audit seq sent), started_seq, last_ok_at, last_error_code,
last_batch counts, rejected_total and the last 20 rejects (id and error only),
paused, retry_at, backoff_s, last_seen_at, last_health (minute, payload hash
and time of the last health line sent), questions_snapshot_seq (the audit
seq of the open-question snapshot, 0 for `start: all`), clipped and masked counts. Delete a
home's entry (or the file) to start that home again from its `start` setting.

## Sending

Batches of at most 500 lines and 512 KiB, in audit order. A row's envelopes
(an upsert and its evidence) always travel in the same batch.

| response | Lantern |
|---|---|
| 200 | move the cursor past the batch. Rejected lines (all `retry:false`) are counted and kept by id and error only |
| 429 | wait `Retry-After` seconds (default 30, at most 300), then resend |
| 5xx, network error, unreadable 200 | back off 30 s, doubling to 15 min, then resend the same batch (ingest is idempotent) |
| 401, 403, 411, 413, 415, other 4xx | pause that home until its config or token file changes. Other homes continue |

The cursor never moves without a 200, so a server outage loses nothing. The
home's audit log is the queue; Lantern keeps no copy of it.

## Commands

```sh
python3 -m synthetics lantern check  [--root R] [--insecure-dev]   # config + token files; opens no home
python3 -m synthetics lantern status [--root R]                    # cursor, lag, last result, pause per home
python3 -m synthetics lantern once   [--root R] [--insecure-dev]   # one pass
python3 -m synthetics lantern run    [--root R] [--insecure-dev]   # a pass every interval_s until stopped
python3 -m synthetics lantern plist  [--root R]                    # print the owner's LaunchAgent
```

`--root` defaults to the parent of `--home`.

**In an employee session (F3)** (`SYNTHETICS_SESSION_RUN` set) only `check`,
`status` and `plist` run against real homes. `status` shows lag as `n/a in a
session` there, because lag needs the home's database. `once` and `run` refuse
(`session_refused`, exit 2) unless the company root and every configured home
are under the temp directory (tests). They run from the owner's LaunchAgent or
the operator's shell, the same rule as `home extract`.

## Install (owner only)

Lantern reads every listed home and holds their tokens, so only the owner (or
the desktop operator acting for the owner) installs it:

```sh
python3 -m synthetics lantern check --root /abs/company/root
python3 -m synthetics lantern plist --root /abs/company/root > ~/Library/LaunchAgents/<label>.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<label>.plist
```

The label is `com.synthetics.lantern.<16 hex of the root path's sha256>`.
The plist runs `lantern run` with the interpreter and source that printed it,
logging to `<root>/lantern/lantern.log`. To stop exporting, `launchctl bootout`
the label, or remove the config (the process then idles).

## Doctor

`synthetics doctor` adds one `lantern_export` warning for its home when that
home is paused, or has been failing for more than 10 minutes. It reads only
`state.json`.

## Not in v1

Lookout changes (the telemetry server is the cost surface), a structured
`assigned_by`, and several companies in one config.
