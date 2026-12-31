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
  At the limit the wrapper sends SIGTERM to the command's process group, waits 10 s, then SIGKILL (reason `timeout`).
- `stop` checks that the recorded wrapper pid still has the recorded start time, then sends it SIGTERM; the wrapper
  stops the command's group and records reason `stopped`. Nothing is ever killed by pattern.
- If the wrapper itself fails while the command runs (for example its job folder was deleted), it kills the
  command's group before it exits.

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

`jobs` (left out when the home has none): running jobs, then the latest settled ones, at most 10 rows
`{job_id, work_id, label, status, started_at, ended_at, log, outcome, rc}`.

## Lookout (F3)

`<home>/shared/status.json` carries the same rows without `log` (`jobs`, keys `sharedstatus.JOB_KEYS`), and the
employee's detail page shows a **Jobs** table: one row per job with its status (`lost` in red), label, work, start
and end, outcome and job ID. The command line, cwd and log never leave the home.
