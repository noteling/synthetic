# Reasoning executors

The employee's identity, memory, inbox/outbox, questions, assignments and authority belong to
Synthetics. An executor runs one bounded reasoning session against that state. Changing the
executor does not provision a new employee or complete unfinished work.

Claude CLI remains the default. Codex CLI is an explicitly selected alternative for ordinary
`run` and `serve` sessions. There is no automatic fallback between providers, and installing this
version does not switch existing workers. This increment of issue #12 supports ordinary bounded
employee sessions; it does not migrate the live team or supply persistent meeting conversations.

For host-provisioned selection, use `--brain-config /company/synthetics/brain.json`.
This separates the agent runtime from the model connection and supports a Responses-compatible
company gateway as well as saved logins. See [reasoning configuration](brain-config.md) for the
versioned file format, authentication references, lifecycle and acceptance checks. The sections
below also document the compatible direct CLI selections.

## Select an executor

Install the selected CLI and sign in before starting an employee. For Codex, use its ChatGPT
sign-in. Synthetics pins that authentication method for this adapter and removes inherited API-key
and endpoint overrides; it does not copy credentials or run a login flow. A missing login fails the
session with its input retained for reconciliation. ChatGPT plan limits still apply.

```sh
synthetics --home EMPLOYEE_HOME run --brain codex
synthetics --home EMPLOYEE_HOME serve --brain codex --codex /absolute/path/to/codex
```

`--model` is optional for Codex: omitting it uses the CLI's default, not a Claude model name.
Claude keeps its existing default model. To return to Claude, explicitly choose `--brain claude`.
Do not run a second worker against the same employee home; the existing worker lock remains in force.

For a macOS background worker, the owner can select the executor at installation:

```sh
synthetics --home EMPLOYEE_HOME worker install --brain codex --codex /absolute/path/to/codex
```

Codex `serve` automatically uses private runtime state so other components can identify the active
executor; Claude workers opt into it with `--runtime-config`. Older runtime files without a `brain`
field continue to select Claude. Changing the provider or the Codex executable is an owner-controlled
operation, not a model's implicit fallback. Stop or restart through the supported worker lifecycle
rather than editing an active process.

Plain `serve --brain codex` also publishes private runtime state, but treats Codex as an explicit
choice: it refuses to start if an existing runtime file or last-good fallback selects Claude.
It does not silently run the old executor. If you deliberately pass `--runtime-config HOME/runtime.json`,
the existing runtime precedence applies instead: launch flags are the baseline, while a valid saved
selection wins. This explicit mode supports owner-provisioned runtime switches between executors;
the target executable and model must be in the worker's configured allow-lists.
`--allow-model=` permits the Codex CLI's default model in a worker allow-list; it does not
permit other explicitly named models.

### A Claude-CLI-compatible command (lookalike)

A company wrapper that accepts the Claude CLI's flags and prints its stream-json output can replace the
native `claude`. Check it first; the probe runs only `--version` and `--help` and never calls a model:

```sh
synthetics --home EMPLOYEE_HOME doctor --executor-probe --executor /absolute/path/to/their-cli \
    --probe-model eng-default
```

On an account with no employee yet there is no home to probe from: run `setup --executor PATH` instead
(docs/setup.md). Its preflight step runs the same probe and stops with the missing flags.

`executor_probe.missing_flags` lists every flag that sessions pass (`readiness.PROBE_FLAGS`, kept in step with
`ClaudeBrain.command` by a test) that the help text does not show; any missing flag fails the probe, because an
unknown flag fails every session. A missing `--input-format` only disables live meetings. `executor_probe.model`
says which path accepts the model name: `runtime.json` takes only `claude-*`; any other name (up to 512
characters) needs `worker install --brain-config FILE` with
`{"executor": {"adapter": "claude-cli", "executable": "/absolute/path/to/their-cli"},
"connection": {"protocol": "claude-login", "model": "eng-default"}}` (docs/brain-config.md).

### Is the employee ready?

`synthetics --home EMPLOYEE_HOME doctor --ready` prints one verdict, `READY` or `NOT READY` with a to-do list,
and exits 1 unless ready. It checks: an identity; `humans.json` with `default_human` among the senders; a
valid `runtime.json`; an executable executor (and the probe, when `--executor-probe` is given); a running
worker; its launch agent installed (`--launch-agents-dir`, default `~/Library/LaunchAgents`) and loaded; a
channel that routes the owner; and the worker's import origin. For the last one doctor asks the plist's
interpreter, with the plist's environment, which `synthetics` it imports; code outside the plist's
`PYTHONPATH` is the error `import_mismatch`. The same interpreter without `PYTHONPATH` (what a GUI-launched
process gets) importing different code is the warning `import_shadow` (for example a stale editable install).
Any doctor error also blocks the verdict. "The owner" here is the home's `default_human`. A home shared by
several humans whose channel routes someone else can therefore show NOT READY on `owner_routed`.
In an employee session these options run only on its own home.

`--ready` also reports `always_on`, so the owner can see whether the employee keeps running with no daily
command: whether the worker plist has `RunAtLoad` and `KeepAlive` (else the warning `autostart_off`), and the Mac's
sleep setting and power source from `pmset -g` / `pmset -g batt` (warnings `host_sleeps`, with what is preventing
sleep right now, and `on_battery`). These are warnings only. They do not block the verdict, and doctor never
changes power settings.

## Capabilities and limits

`synthetics --home EMPLOYEE_HOME doctor --json` reports the selected executor and its capabilities
without launching a model or checking provider usage. An invalid active executable is an error;
an inactive Claude path does not prevent a Codex-only installation.

| Capability | Claude CLI | Codex CLI |
| --- | --- | --- |
| Bounded work with the employee's Synthetics MCP tools | Yes | Yes |
| Role defaults, host rules and sourced employee context | Yes | Yes |
| Configured USD session-budget cap | Yes | Unsupported |
| Reported monetary session cost | Yes, CLI usage telemetry | Unavailable; stays unknown |
| Token usage | Provider result; run record `tokens` | Provider events; run record `tokens` |
| Model on the run record | `model.requested` (what was asked for) | `model.requested`; null with source `cli-default` |
| Native tool allow-list matching the Claude flags | Yes | No equivalent |
| Shell execution boundary | Host account and tool settings | Workspace-write sandbox (default), or the host account when the owner sets `executor.sandbox` |
| Persistent live meeting reasoning session | Yes | Unsupported in this increment |

The `budget` setting is not a Codex spending cap. A positive USD daily limit cannot measure
Codex sessions either, because their monetary cost is unknown. Doctor reports these differences;
Synthetics does not convert token counts into invented dollar amounts.

Each finished run records `tokens` (input, cached_input, cache_write, output, reasoning_output; only the fields the
provider gave, never a 0 for a missing one) and `model` {requested, source}. `requested` is the model the engine
asked for, from the runtime settings or brain-config; neither CLI's output names the model that answered. With no
model set, Codex uses its CLI default: `requested` is null and `source` is `cli-default`, and the engine does not
guess that default's name. `synthetics usage` splits each day by executor under `by_executor.claude` and
`by_executor.codex`, with the same fields for both: runs, running, cost_usd, unknown_cost_runs and summed tokens.
Codex cost is unknown, not zero: its runs are counted in `unknown_cost_runs` and add nothing to `cost_usd`. A run
recorded before this change has no executor field and counts as Claude. The session timeout,
failure handling, worker lock and durable operation keys continue to apply. Actual provider quota
errors remain failures, with unresolved work retained. These guarantees are independent of whether
the selected account uses subscription allowance or another billing arrangement; this Codex adapter
currently requires ChatGPT authentication.

Codex live meeting startup refuses before pausing the ordinary employee worker. It does not silently
start a Claude meeting session for a Codex-selected employee. Meeting support needs a separate
interactive adapter; changing the one-shot executor does not establish it.

## Context, tools and execution scope

The adapter supplies the same recorded role profile, current employee snapshot and Synthetics MCP
server that the employee would receive with Claude. The MCP server is scoped to the employee home
and run ID, so the existing transactional run fence and authority checks still govern tool writes.
Only that MCP server is configured by the adapter, and startup fails if it cannot initialize.

The adapter sets `approval_mode = "approve"` separately for each named tool in the Synthetics
catalog, using the raw server tool name. This lets those tools operate without an interactive
approval prompt while keeping the existing run fence and delegated-authority checks. It does not
persist changes to host approval settings or grant a tool additional authority. Both the MCP process
environment and Codex's shell environment carry the employee home and current run ID, so normal shell
calls invoking Synthetics retain their session actor identity. This is defense in depth under the
shared OS account, not an external security boundary.

This integration was exercised with Codex CLI `0.165.0-alpha.1.2`: successive sessions used the same
fresh employee home, wrote and retrieved a sourced memory, queued messages, and retained the correct
run-bound identity in a shell check. Per-tool `auto` still required approval for writes on that
version; explicit per-tool `approve` succeeded. This is local ordinary-session acceptance, not proof
of live-team migration, second-computer installation or live meeting support.

Codex is started with user configuration and execution rules excluded, ephemeral session history,
application integrations disabled, and project-instruction loading disabled. This avoids inheriting
another employee's or the host user's personal agent instructions. Managed host requirements may
still constrain execution. By default the adapter uses workspace-write shell sandboxing with networking
enabled; only assigned write roots become additional writable roots. Read grants remain contextual instructions
and do not create a separate OS identity or prevent all host-file reads.

Under workspace-write the shell can't write the employee's own store from a shell command (`synthetics job start`),
can't reach a Postgres cluster's shared memory, `ps` is denied, and `launchctl list` prints nothing with exit
status 0. The owner can set
`"sandbox": "host-account"` in brain-config's `executor` (see [brain config](brain-config.md)); the CLI then runs
with `--sandbox danger-full-access`. That is the same OS-account reach a Claude shell has: not an isolation
boundary, and not more than Claude has. Only the owner sets it, in the pinned file; there is no runtime
self-service key. Doctor, capabilities and the snapshot's `executor.shell_sandbox` show the value in effect.
Lookout shows a worker's service as "unknown" rather than "not loaded" when `launchctl list` gives no answer.

Read the **Access** section of `synthetics doctor` (JSON: `access`) locally. Its first
line names the shell mode and the evidence: worker publication, saved settings, or an
explicit brain-config preview. None probes actual OS permissions. Folder grants are
current declarations, not a record of what an already-running session received. An
unknown folder list is not an empty one. Channel prefixes and sender roles do not
enumerate every possible sender. Treat the report as private: it includes paths,
identities and routing addresses. This report does not change any permissions.

MCP servers are host processes. The shell sandbox is not a sandbox around the Synthetics store,
arbitrary MCP behavior, the host account or the company's credentials. Use an externally isolated
account, container or machine when those boundaries are required. An instruction or role profile never
grants additional authority.

The saved-login connection checks the current login method before execution so enforcing ChatGPT
authentication cannot log out an incompatible saved account. Configured gateways instead use an
isolated temporary CLI home and ephemeral credential storage; they never load the saved account.

With Claude CLI, a tool result too large to show the model is saved by the CLI to a file outside the employee
home, also with session persistence off: see "Execution and limits" in the [README](../README.md). Whether Codex
CLI writes such files was not checked.

Output is consumed as JSONL events. The adapter records filtered activity and token usage; raw thinking
and tool results do not become display records. A successful process exit alone is not enough:
the session must have a successful terminal turn and a final agent message. A quota error, malformed
stream, timeout or missing completion is a failed session even if it emitted earlier text. As with
Claude, side effects may already exist, so retries must reconcile durable state first.

### Git in a session

An employee's home can sit inside a checkout, even the one the engine runs from. Git started in a folder that is no
repository searches upwards and would use that checkout. Sessions (Claude, Codex and meetings) and `synthetics job start`
therefore put the folder that holds the home into `GIT_CEILING_DIRECTORIES`, in front of any value already set. In the
home, and in the homes and folders beside it, git now says "not a git repository" instead.

- A clone or worktree inside the workspace works as usual, from its subfolders too.
- A repository named by path (`git -C PATH`, or `cd PATH` first) still works, the outer checkout included. This prevents
  accidents and isn't an access limit.
- If the home lies directly in a checkout's top folder, git in that checkout's other subfolders isn't found either; start
  it in the top folder.
- The folder that holds the homes is itself not covered: git started exactly there still searches upwards.

## Known differences (Codex CLI, A1 trial 12-12)

These are recorded, not fixed:

- The Codex model reads the host's write-root rule more literally: in the A1 trial it took 5 sessions before it
  would run a script that wrote under `/tmp`, and it asked for an explicit write grant first. Give a Codex employee
  grants that match where its work really writes.
- No native file tools (no Read/Edit/Grep/Glob set): files are read and edited through the shell.
- No live meetings (see above).
- No per-session cost cap: `--budget` stops only Claude sessions, and Codex's cost is unknown.
- No answering-model field: the run record says which model was requested, not which one answered.

## Official CLI references

- [Non-interactive Codex execution](https://learn.chatgpt.com/docs/non-interactive-mode)
- [Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference)
- [Codex MCP configuration](https://learn.chatgpt.com/docs/extend/mcp)
