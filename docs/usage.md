# Usage: why cost grew, and what to change

`synthetics --home H usage` prints per-UTC-day cost (unknown costs counted separately, never as zero), the split by
executor, the hourly reviews' idle skips, and a `why` block. Only the `usage` command computes `why`; the session
snapshot's usage does not carry it.

## The why block

- `week`: the last 7 UTC days (today included) against the 7 days before: runs, cost, runs with unknown cost,
  tokens, and `change_pct`. With under 14 days of runs on the home, `partial_week` is true and there is no % change.
- `woke_by`: what started each run, with runs, cost and share of the known cost, most expensive first. A run with
  several inputs counts once, for the first of: a person (a configured human in humans.json, or an operator relay),
  a colleague (another employee, or a board post), a job finishing, a routine (by kind), other due work or a
  reminder, a watched document changing, anything else.
- `top_works`: the 3 works whose runs cost most, counting only the work that woke a run (the run's attribution
  "woke"; an older record without attribution uses the waking event's work). `other_works` sums the rest;
  `not_tied_to_one_work` is the runs no work woke.
- `loading`: each Claude run's first model call (its prompt reads the snapshot) against the run's total tokens.
  Codex runs, and runs with no first-call record, count under `runs_unknown`.
- `text`: the same in plain sentences.

## Suggestions

Each appears only when this week's numbers trigger it, and carries the number that did.

| id | kind | trigger | what it says |
|---|---|---|---|
| `idle_routine` | fix | 24 or more hourly-check (or team-review) runs and that routine's idle skip is not on | `synthetics --home H routine idle-skip KIND on` |
| `cost_defaults` | fix | the latest run's context budget is not enforce, or there is no compact routine | `synthetics --home H upgrade cost-defaults` (a dry run first) |
| `repeated_wakes` | advice | 20 or more wakes from one colleague | ask that colleague to send receipts and status notes as background |
| `oversized_load` | advice | at least 10 runs with a layered snapshot and half or more over the cap | names the layer furthest over its cap |

## Compare employees on this computer

From the directory containing the employee homes, run
`synthetics --home NAME usage --all-homes` as the owner. Use one home's folder name for NAME.
The report covers sibling homes on this root, not other computers. Run suggested commands from
that same directory. No settings are changed, and employee sessions cannot request this report.

Each row in `employees` gives the employee ID, the two 7-day UTC periods (fixed regardless of
`--days`), the top wake source by known cost (then run count), and the first suggested step, if any.
Compare `week.tokens` and `week.last_week.tokens` by counter; missing counters mean no measurement.
`change_pct` compares **known costs only**. Check `unknown_cost_runs` before interpreting a change,
especially when switching executors. No work titles or messages are included. An unreadable home
stops the report rather than silently dropping that employee.
