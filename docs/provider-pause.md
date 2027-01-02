# Provider pause (#98)

When the model provider refuses a session for quota or a rejected Claude sign-in (or, untested,
an outage), the worker treats it as
**no verdict** on the session, its settings or its work. It pauses, retries by itself, and tells the owner once
when it stops and once when it recovers. Before #98 the same refusal failed the session, failed probation and
reverted good settings, quarantined routines, and after three tries stopped the worker (11-19 23:32Z).

## Classification (D1)
- Claude: `brain._result` reads `runs/<run>.claude.json` **before** the exit status. A result line with
  `terminal_reason: "api_error"` and `api_error_status: 429`, `api_error_type: "rate_limit_error"` or
  `api_error: "usage_limit_reached"` is `ProviderUnavailable(kind="quota")`. `529` / `overloaded_error` is
  `kind="outage"`: **untested**, classified on documented fields with a synthetic fixture only, no observed sample.
  `401` / `authentication_error` is `kind="auth"` (#138), checked **before** quota so an expired sign-in is never
  read as quota. Observed 2027-01-01 with Claude Code 2.1.358 for a made-up token, a made-up API key and a made-up saved
  login without a renewal token.
  `api_error: "no_credential"` is `kind="auth"` too: nobody is signed in to Claude on this Mac. Observed 2027-01-01 with
  Claude Code 2.1.358 and an empty home; that result has no status and no type.
  A saved login that **can't be renewed** is `kind="auth"` too. Its result line has no status, type or `api_error`, so the
  engine uses the message before it: the main conversation's last message has `error: "authentication_failed"`. A
  subagent's error, an earlier error followed by a normal message, or a result line that names any reason of its own
  doesn't count. Observed the same day with a made-up login whose renewal was refused. **Only with streamed output**, the
  default: with `stream_output: false` there is just the sentence to go by, so it stays a failure and three in a row stop the
  worker.
  `api_error: "connection_failed"` without status and type is `kind="outage"`: Claude can't be reached from this Mac. See
  "No connection" below.
  `403` / `permission_error` stays a failure. Everything else keeps today's path; an absent or invalid `claude.json` with a nonzero exit gives today's
  message byte for byte. Turn count, duration and stderr are never used.
- Codex: there is no structured error field, so `codexevents` classifies on the failure text. Authentication is
  checked **before** quota (an auth failure needs a human; read as quota it would retry silently). A quota
  failure maps to `ProviderUnavailable` at both codexbrain raise sites; no provider text is carried.

## No connection
With no way to reach Claude, Claude Code 2.1.358 tries again by itself and then ends with `api_error: "connection_failed"`:
after about 3 minutes when the connection is refused or the server name isn't found, and after about 17 minutes when packets
get no answer at all.
Before, that was an ordinary failure, so an internet outage of about ten minutes stopped every employee on the Mac for good.
- **Retry**: wait 1, 5, 10, then 15 min after each try. Nobody says when the connection is back, so the longest wait is
  15 min. With tries of 17 min, they start up to about 32 min apart. This schedule also counts for a try without a
  connection during another pause, and for a try that the Mac's sleep cut short during an outage.
- **Cost**: a try that never reaches Claude costs nothing. If the connection drops in the middle of a session, the work is
  repeated and paid for again, as after a usage limit, and three of those in a row no longer stop the worker.
- **With `stream_output: false`** and a session timeout shorter than the try (about 17 min when packets get no answer), the
  session ends as a timeout, and three in a row still stop the worker. This is from reading the code, not tried.
- **One message** per employee and outage (`provider-pause-<first run>`): Claude can't be reached from this Mac; the internet
  connection, a firewall or a proxy may be the reason; the employee goes on by itself. It gives the time of the try, because
  over Telegram or Slack it may arrive only once the connection is back. It is sent when the first try ends, so after
  about 3 or 17 minutes. There is no message when work goes on.
- If the sign-in is refused during the same pause, its own message still goes out. If a usage limit is hit then, only Lookout
  shows it.
- Lookout and Lantern show kind `outage`; the run's `provider.api_error` is `connection_failed`.

## Auth: a person is needed (#138)
An expired Claude sign-in pauses like quota (no stop, no failure count) but is never silent, so #98's reason for
keeping auth a failure (it "needs a human") still holds:
- The owner gets one message, in plain terms: "the Claude sign-in on this Mac has expired; all employees here are
  paused. Someone needs to sign in again. Work resumes by itself within an hour after that." The provider's text follows on one line marked as
  quoted, and `limit resume` is only an optional last line. It replaces the quota entry message (no "No action
  needed") under `provider-pause-<first run>`; if the pause began as quota and turns into auth, the quota message
  stays and this one is sent under `provider-auth-<first run>`.
- If nobody was signed in yet (`no_credential`), the message says that instead and names the step: open Terminal, run
  `claude` and sign in.
- If auth is still refused 12 h after it was first seen in the pause, one more message
  (`provider-auth-escalate-<first run>`), then no more until the resume message. It is sent at the first try past
  12 h, so up to an hour later.
- **During an open runtime probation an auth refusal fails the probation** (revert) and is an ordinary failure,
  not a pause: the new settings (a `claude` path, the environment) may be what broke sign-in, and a pause would
  leave the probation undecided forever. An expiry that happens to land in an unrelated probation costs a
  needless revert followed by a pause; that is harmless.
- There is no hard stop: retries stay at the 60 min cap and cost about nothing. A revoked key is visible on
  Lookout (`paused`, kind `auth`, attempts) and in the two messages.
- The Codex backend is unchanged: its authentication text still fails the session (D1).

## One notice per recipient across homes (#144)
Every home run by one OS account shares one Claude sign-in, so one expiry pauses them all. The homes of one roster
root (a directory with `company/`) share a marker, `<root>/provider/auth.json` (directory 0700, file 0600, read and
written under `fcntl.flock` on `<root>/provider/auth.lock`; `.synthetics/` is git-ignored). It holds one *episode*
and, per recipient (canonical through the company roster, as routine routing does), which home told it:
- **Entry**: the first home to see the refusal tells its recipient; a home whose recipient was already told in this
  episode records `auth_told_by` in its own pause row and sends nothing. Different recipients each hear once.
- **Escalation**: 12 h after the episode began (not the home's own `auth_since`), once per recipient; the text
  counts the homes with an auth try in the last 2 h.
- **Resume**: the first home whose auth pause ends with a **finished** session closes the episode and tells its
  recipient that the sign-in works again; each other recipient hears once from the first of its homes to finish.
  An auth pause that ends with a session failed for its own reasons sends nothing and leaves the episode open.
- An episode with no auth try for 2 h is stale and a closed one is done: the next refusal starts a new one, so an old
  marker never silences a new expiry.
- **Fail open**: a corrupt marker, a lock not taken within 5 s, or any other marker error sends per home as before.
- Each home still pauses, retries, resumes and shows `paused` on Lookout on its own. The texts describe the Mac,
  not one employee. The marker holds no provider text, message bodies or credentials.
- Today's 4 homes (recipients codex-manager, david, david, quill): one expiry sends 3 entry + 3 escalation + 3
  resume messages, not 4 + 4 + 4.

## Host slept (#142)
A Claude session cut short because the Mac went to sleep ends with `terminal_reason: "api_error"`,
`api_error: "computer_slept"` and no status or type. Before #142 it was an ordinary failure, so three sleeps in a
row stopped the worker (11-23 19:16Z; that failure's time matches a ~2 s maintenance DarkWake in the power log).
- **The engine measures the sleep itself.** `ClaudeBrain.run` reads two clocks by name just before spawning the CLI
  and just after it exits: `CLOCK_UPTIME_RAW` (stops in sleep) and `CLOCK_MONOTONIC` (keeps counting). The sleep
  is the boot clock's advance minus the awake clock's. Only when the CLI says `computer_slept` **and** the measured
  sleep is at least 30 s (`SLEPT_MIN_SECONDS`) is the session `ProviderUnavailable(kind="slept")`. It is checked
  after auth, quota and outage. A clock constant missing (any host but macOS), a clock that raises, or a shorter
  sleep leaves it an ordinary failure, so a CLI that falsely claims a sleep still stops the worker at three.
- **No verdict**, as D3: no failure count, no routine quarantine, no probation decision; inputs replay. The run's
  `provider` field adds `slept_s` (whole seconds).
- **Retry**: its own schedule, 1, 5, 15, 30, then 60 min (cap), so the first try comes a minute after the Mac
  wakes and a sleeping Mac's dark-wake cycle can't start sessions more than once an hour.
- **Silent**: no owner message on entering or leaving. Lookout shows `paused` with reason `host_slept`, kind
  `slept`, `next_try_at` and `attempts`. A Mac turned off for a week produces nothing.
- **Inside another pause**: a slept try during a quota, outage or auth pause is one more try on that pause's own
  backoff; the pause's kind, text, auth fields and messages are unchanged. If a slept pause turns into a real
  refusal, the owner gets that refusal's one entry message as usual.
- Claude only; Codex is unchanged.

## Host sleep on every run (gap 12-05)
Before this, a run only recorded a sleep when the CLI itself said `computer_slept`. A 3.5 h "stall" on 12-05 was
the Mac asleep with the lid closed, and nothing on the run said so (design `reviews/gap1205/freeze/P0-r0.md`,
Codex rulings R1-R5 and Q1-Q3, 12-05).
- **Measured by the engine, for every run.** `Engine._run_yieldable` takes the same two-clock reading as above
  (`brain.default_clocks`, injectable as `Engine.clocks`) just before the brain runs and again in a `finally`. That
  covers finished, failed (timeouts included), provider-refused and meeting-yielded runs, for both the Claude and
  the Codex executor. The brain's own #142 reading is separate and unchanged.
- **Stored as `run.host_slept_s`**: whole seconds, 0 or more, when both readings exist. With no reading (any host
  but macOS, a clock that raises, a run recovered after a worker died) the field is absent, never 0.
- **A timeout can be `slept`.** If the brain failed with `failure_kind: "timeout"` and the measured sleep is at
  least 50% of the session's wall time (the boot clock's advance), the run stores `failure_kind: "slept"`. Below
  that, with no reading, or with no time passed, it stays `timeout`. The brains' timeout counts awake time
  (`time.monotonic` is `mach_absolute_time` on macOS, which stops in sleep), so a slept timeout needs at least as
  much sleep as the whole awake timeout and should be rare. **It changes no verdict** in this slice: it still
  quarantines a routine left ready and counts toward the failure streak, like `timeout`.
- **Lookout** adds "(computer was asleep about N min)" to a session's status when `host_slept_s` is at least 30 s
  (`SLEPT_MIN_SECONDS`); N is rounded to whole minutes, at least 1.
- **Lantern** (contract 2) reports a `slept` run as failure class `host_slept`, the class #142 already uses.
- Not done here: no telemetry Results change, no backfill of older runs, nothing about keeping the Mac awake.

## Visible cause (D2)
The run's `error` is `provider_unavailable <kind> (<api_error>/<status>): <provider text>`, and its `provider`
field is `{kind, status, api_error, reset_at}` (plus `slept_s` for kind `slept`). The provider's own text is bounded to 300 UTF-8 bytes, cut at a
character boundary. The stream result fact keeps `terminal_reason`, `api_error`, `api_error_status`,
`api_error_type`, and `api_error_text` only for `api_error` results.

## No verdict (D3)
- `failure_streak` skips runs with `provider` set; `serve` neither counts nor resets its three-failure counter on
  a provider run or a poll that finds the provider pause in force.
- `run_fail(provider=…)` quarantines no routine.
- Probation is not decided: the next session that finishes, or fails for its own reasons, decides it.
- Inputs stay pending and replay after the pause (at-least-once). Tool effects made before a mid-session refusal
  can repeat on replay; that is the existing contract.

## Pause and resume (D4/D5)
- One `capture_meta` row (`provider_pause`), so a restart keeps it; every change is audited
  (`provider.paused`, `provider.resume_requested`, `provider.resumed`).
- Next try: a parsed reset hint (`resets 8am (America/New_York)`) + 2 min when it is in the future and at most 8
  days ahead; otherwise back off 5, 10, 20, 40, then 60 min (cap). The try is an ordinary session.
- Precedence: failure pause > provider pause > daily limit. The provider pause admits no limit bypass.
- `limit resume` also asks for an early try: the engine sets the next try to now and keeps the attempt count.
- The owner (`limit_notify`) gets one message on entering (`provider-pause-<first run>`) and one on leaving
  (`provider-resume-<first run>`); both name the home and neither says "resets at" (the pause message gives the
  "next try"). Lookout's paused field (`reason provider_unavailable`, `kind`, `next_try_at`, `attempts`) is the
  primary signal.
- The pause ends with the first session that ends without a provider refusal. When it finished, the message says
  the provider accepted sessions again. When it failed for its own reasons, the provider may never have been
  reached (for example the CLI could not start), so the message says only that a session ended without a provider
  refusal and normal sessions resume (#99 L2); that failure counts toward the failure pause as before, and if the
  provider is still out the next session pauses again.
- A second runtime request applied while a probation is undecided marks the first `superseded_on_disk`
  (runtime.py); that is not a probation failure.

## Known limits
- Per-home state only: with several homes on one subscription the owner can get one stop and one recovery message
  per home per outage, and a home with no route to its `limit_notify` leaves a stuck outbox item.
- A probation that changes the model to one whose own quota is exhausted stays undecided until that quota returns.
  Future work, once `allowed.models` has more than one entry: fail probation when the request changed the model.
- The outage kind is untested on this host for `529` / `overloaded_error`. `connection_failed` was seen with the connection
  blocked on purpose, not in a real outage.
- The auth kind was seen only with made-up logins. A login that really expired is untested. Whoever sees the first one
  confirms its shape from the
  run's stream result fact (`terminal_reason`, `api_error`, `api_error_status`, `api_error_type`,
  `api_error_text`, ledgerline D2) and `runs/<run>.claude.json`: it should show `provider.kind` `auth` on
  the run; if the run instead failed with `Claude CLI exited with status 1`, those fields show what to classify.
- The slept kind is untested against a real sleep: synthetic sample only (the fields of an 11-23 run). To check the
  first real one, the run should show `provider.kind` `slept` with `slept_s`; compare with the timestamps of
  `pmset -g log` Wake/DarkWake lines around the failed record.
- A slept session that is replayed may redo tool effects already made before the sleep (as with quota).
- `host_slept_s` (gap 12-05) is untested against a real sleep: fake clocks only. Live check after the next
  lid-closed period: for runs in that window it should be within about 60 s of the Sleep-to-Wake time in
  `pmset -g log`. A `slept` timeout is still a failure verdict; revisit with a week of counts (Codex Q2).
- A dark-wake cycle can still start up to about 24 sessions a day at the 1 h cap, and more during an outage
  (15 min cap).
- #144 dedupes only homes under one roster root and one OS account; a home under another root (for example a test
  home) still sends its own messages. A recipient told through a stuck route still counts as told (Lookout shows
  the stuck outbox item).
- With #144, a recipient whose only homes all end their auth pause with failed sessions hears no resume message.
