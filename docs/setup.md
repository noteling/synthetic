# Setup: one command from an empty home to a ready employee

`synthetics setup` is the owner's install command. It takes an empty or partly installed employee home and
leaves a running employee that its owner can talk to. It also leaves that employee started again after a reboot
or login, with no daily command (owner requirement, Codex ruling A1).

```sh
python3 -m synthetics --home ~/.synthetics/ada setup \
  --owner david --name Ada --role "Research assistant" --purpose "Help David with research."
```

Run it from the owner's own terminal. Inside an employee session it is refused, because `SYNTHETICS_SESSION` is
set there. Every action runs the existing owner command (`python -m synthetics --home H ...`) as a child process
with the session variables removed. So setup can do nothing that those separate commands couldn't, and it adds
no new authority.

## Steps

| step | what it does | on a rerun |
|---|---|---|
| preflight | Python >= 3.9; owner ID shape; `--model` must be `claude-*`; the executor passes `doctor --executor-probe` (version plus every flag the brain passes) | repeats the checks |
| employee | `init --human OWNER --human-channel postern:` | `already` when the home has its employee and `default_human` is the owner; refused if the owner is someone else (setup never rewrites `humans.json`) |
| channel | `channel provision postern-<id8> --route OWNER`; Postern config at `~/.local/share/synthetics/postern/<id8>/postern.json` (0600), `inbox/` (0700) | `already` when the channel routes the owner and its key exists; a config with other settings is refused (move it aside or pass `--postern-dir`) |
| routines | `routine seed --kinds dream,hourly-check` | existing routines are untouched |
| worker | `worker install --runtime-config --daily-limit 0 --limit-notify OWNER`: launchd plist with RunAtLoad and KeepAlive {SuccessfulExit: false} | `already` when the plist has the same arguments; different arguments fail and name `--reinstall` |
| adapter | `adapter install com.synthetics.adapter.postern-<id16> -- python -m synthetics postern run --config C`: KeepAlive true | same as worker |
| ready | waits up to 60 s for the worker's first `runtime.json`, then `doctor --ready --json` | exit 0 only when ready |

`<id8>` and `<id16>` are the first 8 or 16 hex characters of sha256 of the employee ID.

A failed step stops the run and names the step. Fix the cause and run the same command again: finished steps
report `already`, and the run resumes from the failed step.

## Options

- `--owner ID` (required): the owner's stable ID. It becomes the home's `default_human`, the channel's route,
  and the address that gets limit notices.
- `--name`, `--role`, `--purpose`: these are needed only for a new home.
- `--executor PATH`: a Claude-CLI-compatible executable. The default is `~/.local/bin/claude`, then `PATH`.
- `--model claude-*`: a non-Claude model needs a brain config, which is the next slice (D2b).
  `doctor --executor-probe --probe-model NAME` shows the route it would take.
- `--daily-limit USD`: the default 0 means no soft limit, which is right for a subscription plan.
- `--postern-dir DIR`, `--key-dir DIR`, `--launch-agents-dir DIR`: other locations (tests use these).
- `--no-start`: write the plists without starting them.
- `--reinstall`: replace a worker or adapter plist whose arguments differ.
- `--json`: print the step list as JSON.

## Talking to the employee

On success, setup prints the Postern directory. Write JSON lines with `sender` set to the owner and a `source`
starting with `postern:` into a file `<dir>/inbox/<name>.jsonl` (write a temporary name, then rename). Replies appear in `<dir>/outbox`. See [postern.md](postern.md).

## Always on

The worker and adapter are LaunchAgents, so they start at login and launchd restarts them if they crash. A
worker that stops itself on purpose stays stopped. `doctor --ready` reports whether both agents are loaded with
auto-start. It also reports the Mac's sleep settings and whether it is on AC power. These are warnings only, and
setup never changes `pmset`.
