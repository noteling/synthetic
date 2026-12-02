# Model-visible context

The engine keeps full incoming events, current work, memory, relationships and execution records.
Only the JSON sent to an ordinary reasoning executor uses a lossless presentation of repeated
event data. This applies to Claude CLI, Codex CLI and their configured connections.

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

## Context budget (#164 P1)

The runtime key `context_budget` (operator or manager only, never self-service; `synthetics runtime request --set
'context_budget={"mode": "enforce"}'`) picks one of three modes. Code: `synthetics/contextbudget.py`.

- `off`: the snapshot above, nothing measured.
- `measure` (the default): the model gets the snapshot above, byte for byte. The engine also builds the layered view
  and keeps both accountings on the run record (`context_budget`, numbers and flags only, never text). That record
  is left out of later snapshots' `recent_runs`, so measuring never changes what a session sees.
- `enforce`: the model gets the layered view below, with a `context_budget` section.

Layers and starting caps, in estimated tokens (`est_tokens = ceil(UTF-8 bytes / R)`, R = 3.0; one R everywhere; an
estimate, never called exact): working 3 000 (the dream's `working_context` + `since_dream`: every memory written
after it, newest first), long-term 2 000 (`self`, `people`, `views` as rendered today + `long_term`: procedures and
preferences newest first), project 4 000 (`project_knowledge`: up to 3 readable projects tagged on current events or
on open published work, newest activity first; lines are current intents, then accepted, then proposed lessons, each
with its pm- ID), index 1 000 (`memory_index`: one line per hidden memory), memory total 10 000; work 5 000 (every
open work row stays with its status, waits, links and priority; description over 600 and note over 1 200 characters
are cut, evidence becomes `evidence_count` + the newest 2 + `evidence_partial`), events 6 000 (current inputs are
never dropped: a body over 8 KB is a head + `body_len` + `body_truncated` + `body_next`; threads keep their newest
items), runs 1 500 (`summary` head + `summary_len` + event IDs), rest 1 500; total 24 000. The total is the rendered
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
when the view shown was over its total or the layered view failed.

Rollout and rollback: live homes stay on `measure` until the dream consolidation (P2) has merged and its recall tests
pass; then `enforce` one home at a time. Rollback is `--set 'context_budget={"mode": "measure"}'` (or `off`) and a
restart; nothing stored changes in any mode.

Ordinary Claude sessions also make the built-in `ToolSearch` available and permit it in headless
mode. This lets supported Claude Code versions defer Synthetics tool definitions until needed;
omitting it from `--tools` would force them to load up front. The strict MCP configuration,
existing Synthetics tool permissions and run fence still apply. Meeting sessions keep their
separate restricted tool surface. See [Claude Code tool search](https://code.claude.com/docs/en/mcp#configure-tool-search).
