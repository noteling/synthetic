# Usage: why cost grew, and what to change

`synthetics --home H usage` prints per-UTC-day cost (unknown costs counted separately, never as zero), the split by
executor, the hourly reviews' idle skips, and a `why` block. Only the `usage` command computes `why`; the session
snapshot's usage does not carry it.

## The why block

The seven-day summary shows “cost unknown” when all costs are missing
and labels partial sums as known. It omits the percentage change if either
week has unmeasured runs and cost shares if this week does. The JSON
`change_pct` and shares still compare known costs only.

- `week`: the last 7 UTC days (today included) against the 7 days before: runs, cost, runs with unknown cost,
  tokens, and `change_pct`. With under 14 days of runs on the home, `partial_week` is true and there is no % change.
  Both periods include `token_runs`: how many runs reported each counter, including explicit zeros.
  For example, input 1,000 (2/3 runs) means one run did not report input. Missing counters are unknown.
  Compare coverage before comparing subtotals. Do not add counters together: some overlap.
- `woke_by`: what started each run, with runs, cost and share of the known cost, most expensive first. A run with
  several inputs counts once, for the first of: a person (a configured human in humans.json, or an operator relay),
  a colleague (another employee, or a board post), a job finishing, a routine (by kind), other due work or a
  reminder, a watched document changing, recorded work, anything else. The worker records `work` for runnable
  work and as a fallback when there are no inputs. This does not identify a specific task.
  Background messages count only when the worker
  recorded a background deadline as the wake reason. They never trigger advice to send fewer waking messages.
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

For a shared login, check `weekly_totals` against the provider's rules.
Each group adds up known usage for matching windows, executors, units and
token fields across configured homes. For example, 60 and 50 sessions
with the same 100-session allowance show 110 against a `reference_cap`
of 100, not 200. Different allowances give a null reference. This is a
comparison only: no login detection, shared limit or combined warning.

Each employee's `weekly` is separate from the UTC cost comparison above.
Check for missing or invalid settings (including lost routes). Configured
rows show the cap, known usage, remaining amount (negative means over),
next reset or rolling expiry, and notice consent, not delivery. Amounts
are decimal strings or null if unknown. An estimated start time makes
`remaining` null even when `known` has a value: the session may belong
outside the window. A null level means no known crossing. Check
`partial`: short history or missing measurements can understate usage. Groups also flag partial if any home is outside the
group. No configured homes means an empty list, not zero usage.

## How much have we used this week?

At the owner terminal run `synthetics --home NAME usage --weekly`. This is a
**local estimate for one employee**, not the provider's balance, a pooled
account, a forecast, or cash spent. Without a policy the week starts Monday
at midnight in the host's local time zone. The dates include UTC offsets.
Ordinary `usage` stays unchanged without a policy.

Count each retained session once by start time (even a failed attempt, retry,
interruption or running session). A missing start falls back to creation time
and is marked estimated. Future or unreadable dates are omitted. Check the
earliest retained date: older history may be missing. Running sessions are
shown separately, without final charges. Missing readings aren't zero:
“at least 82 + 3 unmeasured” counts only known usage. Token lines are separate
counters, **not** necessarily additive. USD equivalent may be entirely unknown.

### Compare with a local allowance (optional, owner only)

Example policy.json, not a recommendation or default:

```json
{"version":1,"scope":"home","executor":"all",
 "window":{"kind":"fixed","weekday":"mon","time":"00:00","zone":"UTC"},
 "unit":"sessions","allowance":100,"warn_pct":80,"trim_pct":90,
 "action":"notify","notify":"owner-id"}
```

Use the home's actual default human address with a registered channel route.
Try it first: `usage --weekly --preview policy.json` reads but does not install.
`usage --install-weekly policy.json` validates and replaces the home's private
weekly.json and audits its SHA-256. Ordinary owner `usage` then includes a
weekly summary. Invalid policy or lost route? The report says so and shows
the local week. `usage --clear-weekly` removes the policy. **Reporting only by default**: neither action changes or blocks work. Thresholds compare unrounded totals at or above the given
percentages, including 100% for the allowance itself. Both percentages must
increase strictly between 0 and 100. Use positive numbers; counts must be whole numbers.

* Fixed: mon through sun, 24-hour HH:MM, installed IANA zone. Include the
  reset instant. Use the first repeated time or first valid minute after a
  skipped time. Or use `"window":{"kind":"rolling7d"}` for the last 168 hours
  excluding the exact lower edge. The next expiry is not a weekly reset.
* For `sessions` or `usd_equivalent`, select all or one exact executor:
  `claude`, `codex`, `configured:claude-cli` or `configured:codex-cli`.
  Records without a recognized executor count only under all.
* For `tokens`, select one exact executor and include e.g.
  `"token_fields":["input","output"]`. If any chosen field is missing the
  session is unmeasured for that sum. Codex cached_input is part of input
  and reasoning_output part of output: select at most one of each pair.
  Claude reports input, cached_input, cache_write and output separately.

The weekly report and preview compare measured usage with the allowance.
With partial coverage, the most that could remain (or the least overage)
assumes missing usage is zero. If no selected session can be measured
or a start time is estimated, the report shows remaining as unknown.
These are local estimates, not provider balances.

### Optional owner warnings

To receive warnings, run `usage --install-weekly policy.json --enable-notices`.
Existing installs stay silent. Consent applies only to those exact file bytes
in this home. Reinstall without the switch or clear to turn off new warnings;
queued messages remain. Satchel leaves the policy and consent behind.

The worker checks before and after sessions, including failed attempts.
It doesn't wake the model. If the worker is off, use `usage --weekly` for
current readings and the last warning's delivery status. Queued doesn't
mean delivered; delivery doesn't mean read. Check the channel before acting
on an uncertain outcome. A missing route or invalid policy prevents enqueue;
the worker reports `weekly_failed` and retries after a minute.

Each employee warns separately at the warning and high percentages
(background) and at the allowance (normal). A jump sends only the highest
new level. Missing measurements alone never trigger a message. Without separate pacing consent both actions
only warn. To save usage, try fewer unchanged idle checks, batch FYIs
and defer optional background research. Keep assignments and deadlines.
Fixed weeks start fresh at reset. Rolling warnings rearm after
reliable usage falls to five percentage points below the warning level
(or zero if that would be negative). Changing policy bytes starts a new
comparison. Reusing identical bytes resumes recent history, which can be
discarded after 15 days inactive.

### Optional weekly pacing

To reduce unchanged check-ins during high usage, set `"action":"trim_optional"`
and have the owner run:

    synthetics --home H usage --install-weekly policy.json --enable-notices --enable-pacing

This arms one home, not a shared login. The per-home `pacing` flag in
`usage --all-homes` shows consent. For an armed home, `usage --weekly`
also shows whether pacing is eligible now or why it is inactive. Neither
reports actual skips. Last warning delivery is historical: it does not
by itself establish eligibility. Reinstall without `--enable-pacing` to stop pacing. Reinstalling
even the same file requires a new high or allowance warning; deduplication
can leave pacing dormant until the next threshold or week.

Pacing requires confirmed delivery with a receipt on the same unique
channel registration, a current high reading and history reaching the
start of the window. Incomplete readings, a pending new high or allowance
warning, or a drop below the high threshold mean normal reviews.
A normal session starting while paced gets advice to batch optional FYIs
and defer discretionary research. This does not delay assigned work,
replies, scheduled jobs or the four-hour background inbox wake.

Only unchanged [idle checks](routines.md) already set to review every
2–7 ticks can stretch to every eighth tick. Off stays off, every tick
stays mandatory if set to 1, and change checks still apply. The configured
interval is not rewritten. In `usage`, `paced_reviews` counts skipped
ticks that would otherwise have been full reviews, within total
`idle_skips`. It does not estimate token savings.
