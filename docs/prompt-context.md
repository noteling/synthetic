# Model-visible context

The engine keeps full incoming events, current work, memory, relationships and execution records.
Only the JSON sent to an ordinary reasoning executor uses a lossless presentation of repeated
event data. This applies to Claude CLI, Codex CLI and their configured connections.

The snapshot uses JSON with line breaks but no indentation. Field estimates count
UTF-8 bytes in this format, including repeated values if the reference header
would cost more than it saves. Selection still uses the original indented sizes.
A smaller rendered total can avoid a second pass that cuts the project digest or index.

For example, when `events`, `pending_events` and the current run all contain the same input,
the model message declares this reference map **outside** the JSON snapshot:

```json
{"/pending_events": "/events", "/run/events": "/events"}
```

The corresponding snapshot contains placeholders only at those declared paths:

```json
{
  "events": [{"id": "event-example", "body": "The complete source text stays here."}],
  "pending_events": null,
  "run": {"events": null}
}
```

An identical event array, or a repeated body of the same event ID, can be shared while keeping
that record's own sender, authentication, source, thread, reply and sequence metadata.
The reference map uses JSON Pointers into the same snapshot. Slash and tilde in a
pointer component are escaped as `~1` and `~0`. Targets are earlier material values; references
do not point to another reference or to a container holding references. Only explicitly declared
paths are expanded, so literal reference-looking source values keep their original meaning.
Short values stay inline when references and their instructions would cost more.

The executor's instruction explains how to read these references. Every unique historical body
and every changed version remains present. No memory or source record is deleted, summarized,
clipped or promoted to a stronger authority (the `enforce` context budget below shortens what one session is
shown; it never changes stored records). Expanding the pointers reproduces the original
context, including provenance. Input arrays outside the known engine fields and literal user
data are left alone.

This is a presentation boundary: Engine callbacks, Store/CLI state, run fencing, input admission,
profile selection, questions, delivery and tool effects retain their existing contracts. A fresh
session still starts from Synthetics-owned state. The selected model, budget and routine cadence
are unchanged.

`tests/test_prompt_context_acceptance.py` drives a normal interrupted/restarted engine through
actual CLI subprocess boundaries for all four runtime selections. It verifies that a long
authenticated source appears once in stdin, that expansion gives the exact engine snapshot,
and that the original event remains retrievable intact. `tests/test_promptcontext.py` covers
metadata differences, changed bodies, escaped pointer keys, small inputs and determinism.

Size measurements refer to serialized UTF-8 bytes. They are not a measured token or subscription
quota saving; executor token telemetry must be compared separately.

## Message levels (#170)

`message_send` takes `level`: `urgent`, `normal` (the default) or `background` (CLI `send --level`). The level is
kept on the outbox row and in the operation key's payload only when it is not normal; `question_ask` has none. A
received event carries `level` the same way.

- **background** starts no session by itself. It is stored and delivered like every input and is never dropped; the
  next session for any reason takes it along, and an idle home reads it once the oldest is 4 hours old
  (`BACKGROUND_MAX_DELAY_SECONDS`, a module constant). An answer is never background (see urgent below). An
  authenticated `work_ref` still wakes its waiting work, and the event rides along in that session. A daily-limit
  pause never admits a background input.
- **normal** wakes as before.
- **urgent** is admitted like normal but captured first. It does not bypass a daily-limit pause or a quarantine. The
  runtime also sets it, and no sender can lower it: an answer to a question, open or late (a reply fed as a plain
  message because the question has closed: `Store.feed(late_answer=)`, used by CLI `feed --reply-to` and Telegram),
  is stored urgent with the sender's choice kept as `level_sent` and the audit row `event.level_upgraded {from, to,
  reason answer|late_answer, question}`; runtime failure, refusal and revert notices and the engine's pause and stop
  notices are queued urgent.

A new session captures urgent inputs first, then normal, then background, each in seq order, at most 50, so
background inputs never push a waking input out. Runtime receipts: only "applied" is background. The snapshot holds
`background` {in_this_session, still_pending, oldest_pending_at, max_delay_minutes} when the session carries a
background input or one is still pending. Each run record keeps `levels` {urgent, normal, background} (counts of its
captured inputs) and `woke_by` (urgent, normal, work or background: the highest waking level, else runnable work,
else an aged background input) for the 24 h count. `status.json` has `background_pending` {count, oldest_at};
Lookout's overview row says "Background unread N".

## Context budget (#164 P1)

The runtime key `context_budget` (operator or manager only, never self-service; `synthetics runtime request --set
'context_budget={"mode": "enforce"}'`) picks one of three modes. Code: `synthetics/contextbudget.py`.

- `off`: the snapshot above, nothing measured.
- `measure`: the model gets the snapshot above, byte for byte. The engine also builds the layered view
  and keeps both accountings on the run record (`context_budget`, numbers and flags only, never text). That record
  is left out of later snapshots' `recent_runs`, so measuring never changes what a session sees.
- `enforce` (the default since 0.2.1; an absent key or an invalid mode means enforce, the latter with a problem
  line): the model gets the layered view below, with a `context_budget` section. An explicit `measure` or `off` is
  the operator's off-switch and is obeyed. `synthetics upgrade cost-defaults` (docs/corp-upgrade.md) moves older
  homes onto enforce and seeds the compact and dream routines; `doctor` warns `cost_defaults` until it has.

Layers and starting caps, in estimated tokens (`est_tokens = ceil(UTF-8 bytes / R)`, R = 3.0; one R everywhere; an
estimate, never called exact): working 3 000 (the dream's `working_context` + `since_dream`: every memory written
after it, newest first), long-term 2 000 (`self`, `people`, `views` as rendered today + `long_term`: procedures and
preferences newest first) plus selection 1 000 (the dream's `long_term_selection`, rendered first in `long_term` in a
room of its own, so a large self file never squeezes it; cap key `selection`, accounted inside the long-term layer,
whose reported cap is long-term + selection), project 4 000 (`project_knowledge`: up to 3 projects; first every project whose grants are enforced and
where the home holds an explicit write grant (read and post grants don't count), so a clock session still gets its
standing project's digest, then readable projects tagged on current events, on open published work or in
`project_bindings`; each group newest activity first (a write project's activity is its newest entry or tag). With
more than 3 write grants the newest 3 are shown and one `cuts` entry names the rest (#164 follow-up); lines are current intents, then accepted, then proposed lessons, each
with its pm- ID), index 1 000 (`memory_index`: one line per hidden memory), memory total 11 000; work 5 000 (every
open work row stays with its status, waits, links and priority; description over 600 and note over 1 200 characters
are cut, evidence becomes `evidence_count` + the newest 2 + `evidence_partial`; when the work layer is still over its cap, a second stage cuts every description and note to 200 characters and drops the evidence lists, keeping the counts, and a third leaves descriptions out and cuts notes to 120 characters; each stage is one `cuts` entry pointing to `work_get`), events 6 000 (current inputs are
never dropped: a body over 8 KB is a head + `body_len` + `body_truncated` + `body_next`; when the inputs at 8 KB heads
are over the events cap, one common head size is chosen, down to a 1 KB floor, so that all of them fit, and any body
over it is cut the same way (#164 P3-fix); when the inputs carry message levels (#170 Q3), background bodies go to
the floor first, then normal bodies share the common head, and urgent bodies are cut last, and `events_fit` gains
`heads` per level; threads keep their newest items in what the inputs leave), runs 1 500 (`summary` head + `summary_len` + event IDs), routines 4 000 (`routines_due`: a dream's guidance and
`layers` input reach ~3.8k, a plain clock session has none), rest 4 000 (every other key, measured steady at
~2.9k median, 3.9k max); total 28 000 (#164 follow-up). The total is the rendered
message, so the reference envelope and JSON overhead count.

`context_budget.cuts` lists every shortened field with the tool and arguments that read the rest (`memory_search`,
`work_get`, `event_get`, `thread_history`, `employee_context`, `project_memory_search`); `employee_context` still
reads the full snapshot. Caps and R are set in the same key: `{"mode", "R", "total", "caps": {layer: tokens}}`. A bad
value falls back to the default and `synthetics doctor` says so (`context_budget_config`); a failure building the
layered view shows the full snapshot and is reported (`layered_error`, doctor `context_budget_fallback`).

Telemetry: the stream reducer records the first model call's `input_tokens`, `cache_creation_input_tokens` and
`cache_read_input_tokens` (integers only, `first_call` fact); the run's `context_budget` keeps them beside the
estimate, so R and the fixed CLI prefix can be fitted later. Status: `status.json` → `context_budget`, Lookout's
details page `#context-budget`, doctor's `context_budget` report. Lookout's Problems line appears only in enforce mode,
when the view shown was over its total or the layered view failed. P3-fix: the run record keeps `events_fit` {inputs,
cut, head_bytes, at_floor} and, when the layered view is over its total, `overflow_reason` in plain words: "N large
inputs; heads at floor" when the inputs still don't fit at the floor, and the layers over their own cap, e.g. "work,
rest over their share"; status.json, Lookout's Problems line and doctor's `context_budget_over` show it.

Rollout and rollback: live homes stay on `measure` until the dream consolidation (P2) has merged and the gate below
has passed; then `enforce` one home at a time. Rollback is `--set 'context_budget={"mode": "measure"}'` (or `off`) and a
restart; nothing stored changes in any mode.

## Dream consolidation (#164 P2)

The dream chooses what the layers show; it never rewrites what they show. Code: `synthetics/contextbudget.py`,
`Store.memory_put` guard, `prompts/routines.md` step 3b.

- Views. Besides `working_context`, a dream session may write `long_term_selection` (subject: itself) and one
  `project_digest` per project (subject: the project's entity ID). Both are kind `belief` (an importance pick is a
  judgement) and hold JSON `{"ids": [...]}`: memory IDs, or the project's pm- record IDs, at most 60, in order. Only
  the employee's own dream session writes or replaces them (same guard as `working_context`); a view can only be
  replaced by the same predicate.
- Rendering (enforce). `long_term` shows self/people/views, then the selected memories verbatim (kind, value, source,
  replaces; `selected: true`), then procedures/preferences newest first in any room left. A selected memory that was
  corrected after the dream is shown as its active replacement with `replaced_since_selection`; a gone ID is skipped.
  `project_knowledge` looks the digest's IDs up in the project's current fold when the session starts and shows them
  only while the employee may read that project; withdrawn or superseded records are skipped. Private memory holds IDs,
  never project text. `memory_index` lists hidden memories by task use, then newest. A snapshot key `dream_views`
  appears only when a view had gone (`stale`), replaced or malformed (`errors`, `view_error`) IDs; a malformed view
  renders the P1 fill.
- Write checks. Refused, keeping the old view: unknown, superseded or dream-view memory IDs; records that are not a
  current intent or an accepted/proposed lesson of a project the employee can read; duplicates; over 60 IDs; a
  selection whose rendering is over its room now (long_term_selection: `caps.selection`; project: `caps.project` / 3).
  Rendering re-checks. The over-room refusal names the room and its cap key, how many IDs fit in the given order,
  each ID's cost (at most 10) and that the rewrite must come before `routine_rearm`; the dream's `layers` input
  carries `selection_room` so it can size a pick first (#164 P2-fix).
- The dream window. A dream view is written only while `routines_due` lists the dream routine, so `routine_rearm`
  closes it. A write after the session's own re-arm is refused with "the dream window closed at routine_rearm in this
  session; the <predicate> was not saved" (other sessions keep the plain "no dream routine in routines_due"). The
  dream's re-arm stores `last_review.views` beside its review text: per view, the ID this run saved (an active view
  written since the run started) or null. It is computed by the store, so a review that claims a refused write is
  visible as such; status.json `consolidation.views_written` and Lookout's `#context-views` line show it.
- Task use. MCP receipts (`runs/<run>.mcp.jsonl`, private) add `returned_ids` for `memory_search` (`memory_ids`) and
  `project_memory_search`/`project_memory_get` (`record_ids`): IDs only, at most 50, in result order. A search whose
  query is a full memory ID counts like any hit. Task use per ID = distinct non-dream runs whose receipts returned it,
  over the newest 300 receipt files of the last 14 days; a dream run (it re-armed the dream routine or wrote a dream
  view) is left out, and being shown in a snapshot never counts. A hit is not proof the memory helped.
- Coverage. `routine_rearm(..., current={through, omissions})` records today's material apart from history:
  `routine.current` {from, through, cutoff, omissions}, from = the previous dream's cutoff (routines_due
  `current_from`), through at most this run's start. It never moves `covered_through`.
- Dream input. The dream's `routines_due` item carries `layers`, at most 2 KB (counted in that session's own accounting
  as part of `routines_due`, the `routines` layer): the newest layered accounting of the memory layers, the views (IDs and counts), the 30
  most used IDs and the count of memories after the working context.
- Visibility. `status.json` `context_budget` gains `views` {working_context {id, at}, long_term_selection {id, at, n,
  stale, replaced, error}, project_digests [{project, id, at, n, error}] (newest 5, P3) + project_digests_total} and `consolidation` {armed, run, at, current
  {from, through, omissions}, covered_through, omissions}. `consolidation.at` is the dream routine's last re-arm, so
  every dream refreshes it, one that changed no view included; a view's own `at` changes only when it is rewritten.
  Lookout's details page shows them under `#context-views`. Doctor `context_budget_views` warns only while a dream
  routine is armed (not done or cancelled), when the last consolidation is missing or over 48 h old, or when a
  selection view names a gone ID or is malformed. A replaced ID is not a warning.
- Interruption. Each view is one `memory_put` in one transaction, so an interrupted dream leaves each layer old or new,
  never half-written. Work, questions and outbox are records, never views, so no dream can drop an obligation.
- `Store.context_budget_latest()` reads one meta row (`capture_meta.context_budget_latest`), written with the run's
  accounting; a home without it scans the newest 50 runs only.

Gate before any live home goes to `enforce` (manager ruling): the P2 tests, plus one scripted real-model recall run on
an isolated temp home (the #164 P0 recall questions), with usage reported against a `measure` baseline on the same
fixture.

## Overflow compaction (#164 P3)

Between dreams `since_dream` only grows: on a busy day the working layer passes its cap after a few new memories and
the rest is cut. P3 lets the store fire a short mid-day rewrite of `working_context`, bounded by hysteresis. Code:
`synthetics/compaction.py`, `Store._compaction_check` (in `run_finish`), `prompts/routines.md` `## compact`.

- Demand (all modes but off). The run's `context_budget` record gains `demand` {working, long_term, project}: the
  uncut est. tokens each layer would need, as [est, cap]. status.json `context_budget.working_demand_ratio` is the
  working one. Only the working layer triggers: long_term and project are over by design (the dream curates them),
  and work, events and runs are records that are cut, never compacted.
- The check. After every finished session the store measures the working layer from the fresh store (memories that
  session wrote count) and keeps one meta row (`capture_meta.compaction_state`). It fires when armed, demand is at
  least `high` x `caps.working`, `cooldown_hours` have passed since the last compaction or dream re-arm, fewer than
  `max_per_day` compactions ran this UTC day (the dream is not counted), the dream is not due within 2 h, and no
  compaction is already fired or quarantined. Firing disarms it; a later check at or below `low` x cap, or a dream
  re-arm, arms it again. A failed or provider-refused session checks nothing.
- Mode. It fires only in `enforce` with a seeded `compact` routine. Otherwise (`measure`, or no routine, or the day's
  maximum reached) the same decision is recorded as `would_fire`, counted per UTC day and per UTC hour
  (`would_fire_hours`); on a measure home the cooldown, not disarming, spaces those records, since demand never
  drops there. The measure snapshot is unchanged: `compaction` and `compaction_check` stay on the run record like
  `context_budget`.
- The routine. `synthetics routine seed compact` (operator) adds a dormant routine (waiting, no `wake_at`; doctor's
  `routine_unarmed` skips it). Firing sets it ready with a `work_due` input and a new cycle. Its `routines_due` item
  carries `input` (at most 2 KB): demand, cap, the since-dream count and every since-dream ID with a short predicate
  that fits, newest first, plus `more` and the `memory_search` call that reads the rest. While it is due, the session
  may write `working_context` only; selections stay dream-only. `routine_rearm` returns it to dormant and stores
  `last_review.views` {working_context: the ID this run saved, or null}. A run that leaves it ready is quarantined
  with one notice, as any routine.
- Since-dream boundary. A compaction's `working_context` moves where `since_dream` starts for ordinary sessions.
  Memories it did not absorb leave the working layer only; they stay active, searchable and in `memory_index`. A
  dream session's `since_dream` (and its `layers.since_dream` count) starts no later than the previous dream's re-arm
  (`since_dream_from` in its routines_due item), so a compaction never narrows what the dream reviews.
- Ineffective guard. The check after a compaction run records `demand_after`. Still above `low`: the trigger stays off
  until the next dream re-arm and doctor (`context_budget_compaction`) and Lookout (`#context-compaction`, Problems)
  show one plain line, e.g. "compaction left working at 0.81 of cap (was 0.95); off until tonight's dream".
- P4 fields. A compaction run's record has `compaction` {routine, trigger_run, demand_before, cap, demand_after,
  ratio_after, listed, more, cited (listed IDs named in the new working_context's value or source), written,
  ineffective}; every finished run has `compaction_check` {demand, cap, ratio, action, mode}. status.json
  `context_budget.compaction` = {armed, count_today, would_fire_today, would_fire_hours, day, last_at, last_ratio,
  ineffective, ineffective_line}.
- Settings: operator keys under `context_budget.compaction`: `high` (0.5-0.99, 0.90), `low` (0.2 to below high,
  0.65), `cooldown_hours` (1-24, 4), `max_per_day` (0-6, 2; 0 = never fire, would_fire still recorded). A bad value
  falls back to its default and doctor says so.
- Views status (P2 flag i). status.json, the dream's `layers` and doctor read only the active dream-view rows through
  a SQL `json_extract` filter and look selected IDs up by primary key, instead of parsing every memory.

Ordinary Claude sessions also make the built-in `ToolSearch` available and permit it in headless
mode. This lets supported Claude Code versions defer Synthetics tool definitions until needed;
omitting it from `--tools` would force them to load up front. The strict MCP configuration,
existing Synthetics tool permissions and run fence still apply. Meeting sessions keep their
separate restricted tool surface. See [Claude Code tool search](https://code.claude.com/docs/en/mcp#configure-tool-search).

## Uncovered count per project

The snapshot's `project_uncovered` keeps `project` (unconsidered sources in every project the home can read, added up)
and adds `by_project` {project: count}, listing only projects that have some, so one project's backlog is not read as
another's; the `project_uncovered` tool with `project=` lists that project's sources.
Pass `next_cursor` unchanged as `cursor` with the same filter until null (project name + sequence and private sequence advance separately; a bare integer skips through that sequence in private and, if explicitly filtered, in that project); restart for new earlier sources.
