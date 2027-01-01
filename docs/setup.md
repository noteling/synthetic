# Setup: one command from an empty home to a ready employee

`synthetics setup` is the owner's install command. It takes an empty or partly installed employee home and
leaves a running employee that its owner can talk to. It also leaves that employee started again after a reboot
or login, with no daily command (owner requirement, Codex ruling A1).

```sh
python3 -m synthetics --home ~/.synthetics/ada setup \
  --owner david --name Ada --role "Research assistant" --purpose "Help David with research."
```

Install Synthetics first and upgrade pip before you do; see
[Start an employee](../README.md#start-an-employee). The stock macOS pip installed this package under the wrong
name (`UNKNOWN-0.0.0`).

Run it from the owner's own terminal. Inside an employee session it is refused, because `SYNTHETICS_SESSION` is
set there. Every action runs the existing owner command (`python -m synthetics --home H ...`) as a child process
with the session variables removed. So setup can do nothing that those separate commands couldn't, and it adds
no new authority.

## Steps

| step | what it does | on a rerun |
|---|---|---|
| preflight | Python >= 3.9; owner ID shape; `--model` is 1-512 printable characters; `--adapter` inputs (below); the executor passes `doctor --executor-probe` (version plus every flag the brain passes); someone is signed in to Claude (below) | repeats the checks |
| employee | `init --human OWNER --human-channel postern:` | `already` when the home has its employee and `default_human` is the owner; refused if the owner is someone else (setup never rewrites `humans.json`) |
| channel | `channel provision postern-<id8> --route OWNER`; Postern config at `~/.local/share/synthetics/postern/<id8>/postern.json` (0600), `inbox/` (0700) | `already` when the channel routes the owner and its key exists; a config with other settings is refused (move it aside or pass `--postern-dir`) |
| routines | `routine seed --kinds dream,hourly-check,compact` | existing routines are untouched |
| preset | only with `--preset super`: the warning and a yes/no question (default no); on yes, the company profiles it needs and `authority preset super --yes` (below) | `already` when an active preset exists; `declined` when the answer isn't yes |
| worker | `worker install --runtime-config --daily-limit 0 --limit-notify OWNER`: launchd plist with RunAtLoad and KeepAlive {SuccessfulExit: false} | `already` when the plist has the same arguments; different arguments fail and name `--reinstall` |
| adapter | `adapter install com.synthetics.adapter.postern-<id16> -- python -m synthetics postern run --config C`: KeepAlive true | same as worker |
| hire | only on a home made by `employee_hire` (D2c-3): marks its `hire.json` done | not shown once done |
| ready | waits up to 60 s for the worker's first `runtime.json`, then `doctor --ready --json` | exit 0 only when ready |

`<id8>` and `<id16>` are the first 8 or 16 hex characters of sha256 of the employee ID.

A failed step stops the run and names the step. Fix the cause and run the same command again: finished steps
report `already`, and the run resumes from the failed step.

## Options

- `--owner ID` (required): the owner's stable ID. It becomes the home's `default_human`, the channel's route,
  and the address that gets limit notices.
- `--name`, `--role`, `--purpose`: these are needed only for a new home.
- `--executor PATH`: a Claude-CLI-compatible executable. The default is `~/.local/bin/claude`, then `PATH`.
- `--model NAME`: default `claude-opus-5-5`. A `claude-*` name goes through runtime.json as before. Any other
  name (an internal alias such as `eng-default`) goes through a brain config; see "Bring your own" below.
  `doctor --executor-probe --probe-model NAME` shows the route it would take.
- `--brain-config-dir DIR`: where that brain config goes.
- `--adapter NAME --adapter-cmd /ABS/EXECUTABLE [-- ARGS]`: your own channel adapter instead of Postern (below).
- `--daily-limit USD`: the default 0 means no soft limit, which is right for a subscription plan.
- `--postern-dir DIR`, `--key-dir DIR`, `--launch-agents-dir DIR`: other locations (tests use these).
- `--no-start`: write the plists without starting them.
- `--reinstall`: replace a worker or adapter plist whose arguments differ.
- `--json`: print the step list as JSON.
- `--preset super`: give this employee every delegable action, after you read the warning and answer yes (below).
- `--revoke-preset`: only retract this home's preset and stop (`--owner` isn't needed).

## Talking to the employee

The easiest way is [Synthetics Desk](desk-setup.md), a chat app for the Mac. When setup succeeds, its last line says
what to do next: open Desk, set it up, or install it. With your own adapter (below), setup names that instead.

Without Desk, exchange files. Setup's `channel` line names the Postern directory, and `--json` has it under `postern`.
Write JSON lines with `sender` set to the owner and a `source` starting with `postern:` into a file
`<dir>/inbox/<name>.jsonl` (write a temporary name, then rename). Replies appear in `<dir>/outbox`. See
[postern.md](postern.md).

## Is Claude signed in?

Before it creates anything, setup asks Claude itself (`claude auth status`; no model call). It stops only if Claude
clearly says that nobody is signed in: run `claude`, sign in, and run the same command again. If the check fails, takes
too long or gives another answer, or the executable doesn't have it, setup says it couldn't check and goes on.

### Claude with an API key or a cloud account

Claude may work for you without a sign-in, through an API key or a company cloud account such as Amazon Bedrock or
Google Vertex AI. An employee gets neither your Terminal's variables nor Claude's settings files, so what is set there
works for you but not for the employee. The same goes for a sign-in that needs `CLAUDE_CONFIG_DIR`. Setup notices this,
says so, and goes on.

For a cloud account, let the employee start Claude through a small script that sets the same variables. For example
`~/bin/claude-bedrock`, made executable with `chmod 700`:

```sh
#!/bin/sh
export CLAUDE_CODE_USE_BEDROCK=1 AWS_REGION=us-east-1 AWS_PROFILE=work
exec "$HOME/.local/bin/claude" "$@"
```

Then run the setup command again with `--executor ~/bin/claude-bedrock --reinstall`. Use a login your cloud's own tools
keep and renew; don't write a key into the script. Setup's check accepts such a script, but no employee has run on
a real cloud account or API key yet, so send it a first message to be sure.

## Always on

The worker and adapter are LaunchAgents, so they start at login and launchd restarts them if they crash. A
worker that stops itself on purpose stays stopped. `doctor --ready` reports whether both agents are loaded with
auto-start. It also reports the Mac's sleep settings and whether it is on AC power. These are warnings only, and
setup never changes `pmset`.

## Opening ChatGPT for the owner on macOS

From an employee session, use `synthetics open-chatgpt` instead of
`open -a ChatGPT`. On a cold launch the latter can pass employee session
markers to the desktop app and its children, making operator commands
correctly refuse to run. The helper requests only /Applications/ChatGPT.app
through the system opener with a fixed PATH and no other inherited environment.
It accepts no app arguments, URLs or alternate paths. It does not change
the caller's environment or relax operator checks.

A successful request does not verify app startup or identity. LaunchServices
can reuse a running app; if it already inherited employee markers, have the
owner save work and fully quit it before a fresh launch. If in doubt, launch
from Finder in a clean owner session. This helper does not intercept raw
shell commands or sanitize the login session.

## Bring your own executor model and channel adapter (D2b)

### A model name that is not `claude-*`

```sh
python3 -m synthetics --home ~/.synthetics/ada setup --owner david --name Ada --role "Research assistant" \
  --executor /usr/local/bin/their-cli --model eng-default
```

runtime.json's claude brain accepts only `claude-*` names. For any other name, setup writes a brain config
([brain-config.md](brain-config.md)) to `~/.local/share/synthetics/brain/<id8>/brain-config.json` (0600, in a
0700 directory, outside the home):

```json
{"version": 1, "executor": {"adapter": "claude-cli", "executable": "/usr/local/bin/their-cli"},
 "connection": {"protocol": "claude-login", "model": "eng-default"}}
```

The worker is installed with `--brain-config` and no `--claude` or `--model`. Its plist pins the file. A rerun
with the same inputs reports `already`. An existing file with other content is never replaced: move it aside or
pass `--brain-config-dir`. The executor still has to pass the flag probe, and its sign-in has to belong to the
user the worker runs as.

### Your own channel adapter

```sh
python3 -m synthetics --home ~/.synthetics/ada setup --owner david --name Ada --role "Research assistant" \
  --adapter acme --adapter-cmd /opt/acme/bin/acme-adapter -- --workspace W
```

- The channel is `NAME`, with source prefix `NAME:`, routing the owner. Its key goes to
  `<key-dir>/NAME.key` (0600) and is never printed.
- humans.json gets `NAME:` as the human channel instead of `postern:`. An existing home whose humans.json lacks
  `NAME:` is refused, because setup never rewrites humans.json: add the prefix yourself, then rerun.
- The adapter LaunchAgent `com.synthetics.adapter.NAME-<id16>` runs `CMD ARGS --home H --key-file K` with
  KeepAlive. Don't pass `--home` or `--key-file` yourself.
- `NAME` is 1-32 characters from `a-z0-9-` and starts with a letter. `postern`, `selftest`, `telegram`, `relay`,
  `fieldpost`, `floor-import` and `board` are reserved.
- No Postern directory is created.

What the adapter has to do is set out in [channel-contract.md](channel-contract.md): `channel version` at start,
`channel inbound` for the owner's messages, and `pending` -> `claim` -> deliver -> `ack` for replies. **Deciding
who the owner is (SSO, account IDs) is the adapter's job.** Synthetics sees only the source and the sender, so
only the owner's messages may go in with `sender` = the owner ID.

`synthetics/reference_adapter.py` is a stdlib-only example of about 70 lines that never imports Synthetics. Each
`*.txt` file in `--inbox` is one message from `--owner`, and each reply is written to `--outbox/<message-id>.json`.
Copy it to start your own:

```sh
... setup --adapter files --adapter-cmd /usr/bin/python3 -- /abs/path/reference_adapter.py \
    --inbox ~/ada-in --outbox ~/ada-out --owner david --source files:dm
```

### Checking the adapter's key: `channel selftest` and the doctor handshake

```sh
python3 -m synthetics channel selftest --key-file ~/.config/synthetics-channels/acme.key
```

The self-test makes a scratch home in a new temporary directory and registers a scratch channel there with the
same key hash. It queues one scratch message, then runs the CLI the way an adapter does: `channel version`,
`inbound` (one line), `pending`, `claim` and `ack`. Last, it checks that the scratch store recorded both, and
removes the directory. It never opens a real home and never touches a real message. Exit 0 means every step
passed. Otherwise the output names the step that failed.

`doctor --ready` runs the same self-test (the "handshake") for every adapter LaunchAgent whose arguments carry
`--home <this home> --key-file K`. It first checks that `K` matches a channel registered in this home (read only).
A failed handshake, or an adapter that isn't loaded, is a to-do item that names the command to run. Doctor only
reports; it fixes nothing. It can't check the adapter's own code, such as its sign-in or its owner filter.

## The "super" first employee (D2c-1)

On a computer with one owner, `--preset super` lets the first employee manage the others. It can install, start,
stop and remove their workers, change runtime settings and limits, restart reviewed adapters, grant project and
company access, run kits, import meetings, and pass narrower delegations on. It can also read the other
employees' memories, self notes and work list with the `home_read` tool, never their private views of colleagues,
the messages people sent them or their outbox; each read is audited in both homes (docs/authority.md). It can hire
employees (`employee_hire`) and retire them (`employee_retire`; never itself or a human, and no file is ever
deleted). A preset granted by an older version doesn't include the newer actions: `doctor` says `preset_outdated`,
and `setup --preset super` asks again.

**After a manual hire (default), you run one command.** The employee can't give a new hire a channel key or start its worker. It
tells you in chat that one command is needed and gives it to you, ready to paste. The command is this same setup,
pointed at the new home, with your executor and model carried over:

```sh
/usr/bin/python3 -m synthetics --home /Users/you/.synthetics/cleo setup --owner david --executor /Users/you/.local/bin/claude --model claude-opus-5-5
```

Setup sees the hire is already there (`employee  already`), leaves its routines, memories and humans.json alone,
gives it its own key, worker and adapter, and marks the hire done (`hire  done`). Until then `doctor` on the
first employee's home warns `hire_pending` with the same command. A bring-your-own adapter is not carried over,
because its name belongs to the first employee's channel; the result lists it under `not_inherited`.

```sh
python3 -m synthetics --home ~/.synthetics/ada setup --owner david --name Ada --role "Chief of staff" --preset super
```

Setup prints what the preset grants and what it doesn't, says plainly that the shell is not sandboxed, and names
the revoke command. Then it asks `Type yes to grant [no]`. Only `yes` (or `y`) grants it. Anything else, or end of
input, is recorded as `declined`, and the rest of setup goes on. On yes, setup registers the employee and you in
the company roster if needed. It then writes one owner-only root delegation with an `owner_setup` source
(docs/authority.md).

The preset works only while the computer has one owner. If humans.json changes, or another human is added to the
company roster (even one retired later), it stops. Each refusal then names the reason, and `doctor` warns
`preset_inert`. Run `setup --preset super` again to re-confirm. A second human makes setup refuse the preset with
`multi_owner`.

`doctor` on this home lists the preset and its last 50 uses, including those of employees it passed delegations
on to. To take it back:

```sh
python3 -m synthetics --home ~/.synthetics/ada setup --revoke-preset
```

This retracts the preset and everything the employee passed on under it, and removes the company write grant the
preset added.

### Owner-profile hire requests (local only, opt-in owner runner)

The manual command above remains the default. With an owner-installed profile,
`employee_hire` can instead take `executor_profile` (an ID, separate from
the shipped role `profile`). This requests **Codex CLI, ChatGPT login,
host-account shell**, not configured Claude or filesystem isolation. The
employee still needs an active single-owner super preset carrying
`employee.hire`. No manager-selected executable, model, key or routes.

The owner manifest is `company/hire-profiles.json` under the local roster root,
a regular private file (0600, no links, max 64 KiB). Example shape only:

```json
{"chat":{"manager":"employee-…","peers":["employee-…"],
 "release":"example","executable":"/opt/example/releases/example/bin/codex",
 "sha256":"<64 lowercase hex digits>","expires":"2027-01-01T00:00:00Z"}}
```

Use exact active employee IDs, including the manager among the peers. Pin
the entire manifest's SHA-256 separately in the owner installation. Expiry
is mandatory even though the current super preset itself is revocable
rather than timed. A changed manifest invalidates outstanding requests.

A successful request writes a v2 requested record and publishes
`authority.hire.request` in the manager audit last. Only that audit queues
work. A partial home without publication needs manual inspection. There is
no owner command, pending-setup warning or automatic fallback for v2.
The ordinary hire's humans.json copy is unchanged. No new human route,
postern configuration or channel key is installed.

#### Optional owner poll (macOS)

Run one manager per local roster and one writer per Fieldpost configuration.
Do not enable this during relay edits, manual hires, upgrades or retirement.
Use a trusted checkout and the logged-in owner's GUI session; this is not
a boundary against processes running as that account. A periodic LaunchAgent
can invoke this command once per minute (not KeepAlive):

```sh
python3 -EsBu -m synthetics.hire_runner poll "$manager_home" "$manager_id" \
  "$manifest_sha256" "$agents_dir" "$routes" "$key_file" "$key_hash" \
  "$relay_plist" "$relay_sha256" "$undo_dir"
```

Use absolute physical paths, the manager's canonical employee ID, SHA-256
of exact manifest and relay plist bytes, the existing Fieldpost channel
credential hash (never key contents), and a dedicated private 0700 undo
directory. Require a running local Fieldpost LaunchAgent using that routes
file and key, and active peers already on that relay. No employee session
or home environment variables. Review pending manager audit requests
before enabling: the very first poll can start workers and restart the
shared relay. Do not grant this for an untrusted executor or account.

Each request is claimed once in manager audit. The runner rechecks the
profile, grant and fresh home, stages runtime files and Fieldpost channels,
runs Doctor, extends peer routes, restarts the relay, verifies a new PID,
and starts the worker. A started inbox result means runtime readback and
Doctor passed, **not** that a first reply arrived. Check the actual reply
before accepting. Poll exit 0 means no exceptions or adverse results,
1 includes blocked or unpublished records, 2 indicates a poll error.
An unpublished directory may still be in creation; inspect if it persists.

A stopped or uncertain hire blocks later starts. Only reporting is retried.
Pause scheduling and inspect worker and relay state, manager audit and
`undo_dir/<employee-id>/{routes.before,routes.after,peers.json}` where
present. Partial writes can remain. Preserve evidence, resolve ownership
before stopping anything, and compare current routes and channels before
repair; never overwrite subsequent changes with a stale backup. After
manual repair and delivery of the failure notice, the owner may acknowledge:

```sh
python3 -EsBu -m synthetics.hire_runner reconcile "$manager_home" "$manager_id" "$employee_id"
```

This unblocks subsequent polls; it does not resume the failed hire.
Removing the poll agent does not stop previously installed workers.
