# Configure a reasoning runtime and model connection

Synthetics owns the continuing employee. A host-owned JSON file selects the agent
runtime and its model connection. Companies using a supported gateway protocol
change configuration, without changing the employee engine or migrating memory.

```sh
synthetics --home EMPLOYEE_HOME run --brain-config /company/synthetics/brain.json
synthetics --home EMPLOYEE_HOME serve --brain-config /company/synthetics/brain.json
synthetics --home EMPLOYEE_HOME doctor --brain-config /company/synthetics/brain.json --json
synthetics --home EMPLOYEE_HOME worker install --brain-config /company/synthetics/brain.json
```

The runtime supplies its reasoning and tool loop. The connection supplies the
protocol, endpoint, model and authentication references. Synthetics supplies its
recorded employee/role instructions, current context and run-bound MCP tools.
Connection configuration cannot replace those instructions or grant authority.

## Company gateway

```json
{
  "version": 1,
  "executor": {
    "adapter": "codex-cli",
    "executable": "/company/bin/codex"
  },
  "connection": {
    "protocol": "openai-responses",
    "base_url": "https://models.company.example/v1",
    "model": "engineering-default",
    "auth": {
      "type": "bearer-env",
      "variable": "COMPANY_MODEL_TOKEN"
    },
    "headers_from_env": {
      "X-Employee-Account": "COMPANY_ACCOUNT"
    }
  }
}
```

For a [managed credential](secrets.md), replace the auth object above with
`{"type":"bearer-secret","name":"model-gateway"}` and grant that name to the employee
with `synthetics --home "$H" secret grant model-gateway --brain-config "$CONFIG"`.
The grant pins this normalized gateway configuration. The worker resolves the
credential when launching a session. Doctor and config validation never fetch it.

For `bearer-env` and extra headers, the host supplies the referenced variables.
Configuration contains only references. Credentials are not added to process arguments, employee context or run
provenance. The selected variables are excluded from the runtime's shell-tool
environment; MCP and host-account execution are still not an external isolation
boundary. See [executor boundaries](executors.md).

`base_url` is the gateway's API base, without `/responses`. HTTPS is required
except for literal loopback/localhost HTTP used in local testing. URL credentials,
queries and fragments are rejected. This version supports bearer credentials
from an environment variable or managed store and additional headers from environment references.
Extra `Authorization`, `Cookie` and `Host` headers are rejected. Native OAuth,
credential-helper commands, custom CA settings and header-only authentication
need additional explicit connection support; unknown fields fail validation.

The `openai-responses` protocol is a wire contract, not a restriction on the
gateway's upstream model vendor. The server and selected model must implement the
Responses streaming and tool-call/result loop used by the runtime. A Chat
Completions or Anthropic Messages endpoint alone does not satisfy it. Other wire
protocols require an adapter implementation; they are not silently translated.
[Official gateway requirements](https://learn.chatgpt.com/docs/enterprise/gateway-compatibility).

Gateway sessions use a private temporary runtime home and ephemeral credential
storage. They do not load or copy the host's saved ChatGPT account, and do not fall
back to it. Missing credentials, routing errors and incomplete streams fail the
session, keeping unfinished work and already-recorded tool effects for recovery.

## Existing saved logins through the same interface

```json
{
  "version": 1,
  "executor": {"adapter": "codex-cli", "executable": "codex"},
  "connection": {"protocol": "chatgpt-login"}
}
```

This uses the runtime's saved ChatGPT login and its default model. An optional
`connection.model` selects a named model. A read-only login-status preflight
refuses an incompatible or missing saved login before starting the session.
The status check has its own ten-second limit; the configured reasoning timeout
starts afterward. Inherited API-key and endpoint overrides are excluded.

```json
{
  "version": 1,
  "executor": {"adapter": "claude-cli", "executable": "claude"},
  "connection": {"protocol": "claude-login", "model": "claude-opus-5-5"}
}
```

The Claude connection uses its CLI's saved login with inherited API/cloud routing
overrides excluded. Its model defaults to `claude-opus-5-5`. Login connections
reject gateway/auth/header fields. Install and sign in to the chosen CLI before
starting the worker; Synthetics does not perform login automatically.

## Claude boxed shell (macOS)

In an owner-pinned brain config, use this executor with the Claude login above:

```json
{"adapter": "claude-cli", "executable": "claude", "sandbox": "boxed-shell"}
```

New file-only hires default to boxed; non-file `--needs` require explicit `"sandbox": "full"`; existing homes keep their default.
The box does not
apply to Codex or direct `--brain claude` launches. Check Doctor's Access
card for the selected mode. In boxed mode Doctor checks directory metadata
without running the shell. If a root blocks the whole box, the local card
names the first rejected path and why. Correct the workspace or revoke or
replace the offending grant and rerun Doctor; other roots may still fail.
This is not a live test. Each boxed session
checks the active run, a short sandbox command and MCP tool discovery before
starting Claude. If startup fails, check the grants and whether this Mac
supports `/usr/bin/sandbox-exec`. There is no native fallback.

Claude launches from the trusted employee home, without Bash, native file
tools or extra directories. Use MCP `boxed_shell` for file work: its
`/bin/sh` runs in the workspace with a fresh environment, no network and
a small set of /bin programs (see the tool description). For example:
`mkdir notes && echo ready > notes/status && cat notes/status`. Commands
have five seconds and 64 KiB of combined output; check the exit code.
A timeout or output error does not undo writes.

Use `cd notes && cat status` within a command. Each call starts back in
the workspace. The top-level shell supplies a physical `cd` (follows
symlinks, ignores CDPATH) for accessible directories. Normal `cd ..`
from the workspace is refused. This helper isn't a security boundary:
a child shell or direct builtin may change directory outside the workspace,
but the same file access rules still apply.

The shell can write the workspace. It checks active directory grants at
each launch, not during a running command. Use existing canonical printable
ASCII paths. Broad, sensitive or conflicting roots can block startup.
Use **clean dedicated roots** including the workspace. Don't hard-link files
into a grant: there is no confidentiality guarantee for files already linked
in, and changes can affect the original. Keep executable code used by the
host, configuration and secrets out of those roots.

This restricts the shell, **not the employee or model process**. Other MCP
tools, adapters, model traffic, automatic context and CLI output storage
remain outside the box. Use a separate account or VM for stronger isolation.

## Codex shell sandbox

```json
{
  "version": 1,
  "executor": {"adapter": "codex-cli", "executable": "codex", "sandbox": "host-account"},
  "connection": {"protocol": "chatgpt-login"}
}
```

For `codex-cli`, `executor.sandbox` is optional. `workspace-write` (the default when the key is
absent) keeps the CLI's workspace-write sandbox with networking on. `host-account` runs the CLI with
`--sandbox danger-full-access`: the same OS-account reach an unboxed Claude shell has. Any other Codex value
fails when the file loads, so the worker does not start; the error names the key, the bad value and
the allowed values, and doctor reports the same text as `brain_config_invalid`. The key is part of the pinned
fingerprint, so changing it is an owner edit and a re-pin, the same as changing the executable. A file without the
key keeps the fingerprint it had before this key existed.

## Validation and lifecycle

Version 1 accepts the two adapter names and three protocols shown above. Both
adapters support bounded `run`/`serve` sessions. Configured persistent meeting
sessions are currently refused before yielding ordinary work, including for the
configured Claude adapter. Codex does not enforce a USD budget or report USD cost;
doctor reports that difference. Existing explicit `--brain claude|codex` launches
remain compatible.

The loader rejects unknown/duplicate fields, unsupported adapter/protocol pairs,
invalid types and files over 64 KiB. A bare executable name is resolved on PATH;
a relative executable path containing `/` is resolved relative to the config
file. Absolute paths avoid host PATH differences. Configuration is read into an
immutable snapshot; credential values are resolved by the selected runtime at
session startup, without changing that snapshot.

Do not combine `--brain-config` with provider/model/executable selection flags or
their runtime allow-lists. Put those choices in the file. Operational options
such as timeouts and polling remain ordinary worker settings.

A configured worker pins the normalized config path, fingerprint and model.
Its private runtime state publishes this selection so other components can
identify it. Runtime requests may change permitted operational settings; they
cannot select another connection. Editing the selected file causes refusal
rather than reloading midway or falling back to another provider. The host must
deliberately restart/reinstall the worker with its selected config. Whitespace
and JSON key-order changes do not change the fingerprint. Credential rotation
under the same managed name or environment reference leaves the config identity unchanged.

Runs record adapter, protocol, model and normalized-config fingerprint. They do
not record credential values, variable names, header mappings or the endpoint in
that provenance. Doctor inspects configuration and capabilities without calling
a model or resolving secrets. A successful doctor result does not certify that
the gateway/model implements the actual tool loop.

## Acceptance checks

The maintained local acceptance fixture exercises an actual installed Codex CLI
through the public config-path interface. It verifies configured route, bearer
authentication, model alias, a durable employee memory write, matching tool-call
output, final completion, unchanged employee identity, temporary-home cleanup and
preservation of a bystander's saved-login fixture. It performs no model inference
and uses no real provider key:

```sh
SYNTHETICS_TEST_CODEX=/absolute/path/to/codex \
  python3 -m unittest tests.test_brainconfig_cli_acceptance -v
```

The regular suite skips this opt-in installed-CLI check. Qualify a company's real
gateway and chosen models separately for streaming, tool behavior, credential
renewal, networking and policy. The config interface is shared; a successful
local fixture does not certify an untested deployment.
