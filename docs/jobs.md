# Jobs (#180 slice 3): detached long runs that wake their work

A session ends in `brain._stop_group`, which kills every descendant of the executor CLI, so a shell background task
dies with the session (and the harness caps it anyway). A job is the one sanctioned way for a command to outlive the
session: the runtime records it, bounds it, and wakes the linked work when it exits. Once this lands, an ad-hoc
`nohup CMD &` is no longer the sanctioned pattern for long runs: use `synthetics job start`.

## Use (inside a session, through the Bash tool)

    synthetics job start --work WORK [--label TEXT] [--max-seconds N] [--wait] -- CMD ARGS...
    synthetics job stop JOB
    synthetics job list

- `start` is session-only: it refuses without `SYNTHETICS_SESSION_RUN`, with a run that is no longer running, with a
  `--home` that is not the session's home, and for work that is not this home's own open, non-routine work.
  It is a CLI and not an MCP tool on purpose (ruling (a)): the command line passes the same Bash tool and harness
  checks as any other command.
- It returns `{job_id, pid, dir, log, work_id, max_seconds, waiting}` only after the wrapper has written
  `started.json` (pid + `ps lstart`), so a session that ends right after `job start` cannot kill a half-started job.
- `--wait` also puts the work in `waiting` with `waiting_for: "job <id>"` and `waiting_job_ids`. A running job counts
  as a real wake for #124, so no guessed `wake_at` is needed; one may still be added as a backstop.
- Limits (ruling (c)): `--max-seconds` defaults to 7200 and is capped at 21600 (6 h); at most 4 running jobs per home.
  Only `watch-pr` (below) runs longer.
  At the limit the wrapper sends SIGTERM to the command's process group, waits 10 s, then SIGKILL (reason `timeout`).
- `stop` checks that the recorded wrapper pid still has the recorded start time, then sends it SIGTERM; the wrapper
  stops the command's group and records reason `stopped`. Nothing is ever killed by pattern.
- If the wrapper itself fails while the command runs (for example its job folder was deleted), it kills the
  command's group before it exits.

## Waiting for a pull request (#178)

    synthetics job watch-pr --work WORK [--for review,checks,commits] [--days N] [--every MINUTES] [--head COMMIT] [--wait] OWNER/REPO#N

The work wakes when the pull request changes, not at a guessed time, and no session runs in between. It needs GitHub's
command line tool `gh`, logged in, in the employee's shell; the watch sees what that login sees. For another GitHub
host, write `HOST/OWNER/REPO#N`.

What wakes the work:

| `--for` | |
|---|---|
| (always) | merged, or closed without a merge |
| `review` (default) | a review was given (comments on lines count, your own too), or the review decision changed |
| `checks` (default) | every check on the newest commit has finished, whatever the result |
| `commits` | the newest commit is another one |

- **It looks once at the start** and prints what it saw: commit, review decision, last review, checks. Compare that
  with what you expect, because only later changes wake the work. If there is nothing to wait for (already merged or
  closed; for `checks` alone, already finished), if `--head` names the commit you last saw and there is a newer one,
  or if `gh` can't see the pull request, it says so and starts nothing.
- A plain comment in the conversation is not a review and wakes nothing.
- **It wakes once.** The input says what changed, and the state before and now. Look at the pull request yourself
  before acting on it, and start another watch to wait again. Set the watch as the last thing you do on the pull
  request: your own review comments count too.
- **Checks count as finished** when two looks a minute apart both find them all finished, because some start late. A
  pull request without any checks never gets there. Checks that were already finished, then ran again on the same commit
  and finished between two looks, aren't noticed.
- **It gives up loudly.** If `gh` is missing or logged out, or the pull request can't be found any more, the work
  wakes after three looks that say so. With network or GitHub trouble it looks less often, at most an hour apart, and wakes the
  work after a day. After `--days` (default 7, at most 30) it ends as a `timeout`, and a host reboot ends it as
  `lost`; both wake the work.
- **It ends silently when its work is done or cancelled:** no input, no session.
- At most 8 watches run in a home. They don't use the 4 places for other jobs, and the same work can't watch the same
  pull request twice.
- One look costs one point of GitHub's 5000 an hour. The default is a look every 5 minutes (`--every`, 1 to 60).

It is an ordinary job that runs `synthetics/prwatch.py`, a program of its own: the engine itself never calls
GitHub, and the program never opens the Store. An ordinary `job start` keeps its limit of 6 hours, whatever it runs.
Its log and the input hold only fixed words, counts, commit IDs and login names, never a title, a comment or a check's
name.

Which employees can start one: those on Claude with the ordinary shell, and those on Codex if the owner has set
`"sandbox": "host-account"` ([docs/executors.md](executors.md)). Codex's default shell (workspace-write) can't start
any job, and Claude's boxed shell has no network.

## Files

`<workspace>/jobs/<job-id>/`: `cmd.json` (argv, cwd, max_seconds, label, work), `log.txt` (stdout + stderr, created
exclusively, never overwritten), `started.json`, and `exit.json` (`{rc, signal, reason: exited|timeout|stopped,
started_at, ended_at}`, written atomically). The wrapper (`python -m synthetics.jobrun DIR`) never opens the Store.

## Environment

The job runs with the session's environment, `SYNTHETICS_SESSION_RUN` and `SYNTHETICS_HOME` included, and with git's
upward search limited as in every session ([docs/executors.md](executors.md), "Git in a session")
(fold-in F2). Once that run has finished, the Store refuses the stale run id, so a job can never act as a later
session: a `synthetics job start` from inside it is refused (`run_inactive`).

## Settling and the wake

`Store.due_events` (the worker's loop) checks every running job:
- `exit.json` present: status `exited` (or `stopped`), outcome copied from the file.
- The wrapper pid is gone, or now has another start time, and there is no `exit.json`: status `lost`. If the
  command's own group is still running (same pid and start time as recorded), it is killed, so a lost job is still
  bounded. A host reboot shows up the same way.

`job start` settles first, before it counts the running jobs against the limit of 4: every running job whose
`exit.json` is already there is settled by the same code (Codex rulings, 12-05). So a job that has exited never holds
a slot, even within the session that started it. `job start` never decides that a job is lost; only `due_events` does.

Each settle emits exactly one `job_exit` event (sender `runtime`, a system kind) with the work id and a body
`Job <id> (<label>) <reason>: rc=N|signal=N, started ...; log <path>` plus the last 20 log lines, at most 2 KB.
The linked work wakes like a reminder (`waiting` → `ready`); a routine is never a job's work. `job_exit` is private:
it is made directly by the store, so it is never project-captured, never published, and never counted as uncovered.

## Snapshot

`jobs` (left out when the home has none): every running job (at most 12), then the latest settled ones, up to 10 rows
`{job_id, work_id, label, status, started_at, ended_at, log, outcome, rc}`.

## Lookout (F3)

`<home>/shared/status.json` carries the same rows without `log` (`jobs`, keys `sharedstatus.JOB_KEYS`), and the
employee's detail page shows a **Jobs** table: one row per job with its status (`lost` in red), label, work, start
and end, outcome and job ID. The command line, cwd and log never leave the home.
