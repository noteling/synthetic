# Managed credentials

Use `synthetics secret` from the host owner's terminal. Give a credential a public
name such as `model-gateway`. The owner controls which employees can use it and for
what purpose. An employee can remember the name and how to request access. Keep
the value out of chats, memory, prompts, command arguments and work records.

The first two consumers are the Codex model gateway and the single-home Telegram
adapter. Existing environment references, logins and token files still work.
Nothing migrates automatically.

## Create a credential

Run the following under the same OS account as the worker. Enter the value at
the hidden prompt, or use a pipe or redirected file with `--stdin`.

```sh
synthetics secret create model-gateway
synthetics secret list
```

Names and access roles start with a lowercase ASCII letter and contain up to 64
lowercase letters, digits, dots, underscores or dashes. They appear in operator
output and audit records. Values are one printable UTF-8 line up to 16 KiB.
A new credential has no grants. There is no command or model tool to print a value.

## Grant access to a model gateway

In a host-owned [brain configuration](brain-config.md), use the following
`connection.auth` object for an `openai-responses` connection.

```json
{"type": "bearer-secret", "name": "model-gateway"}
```

Inspect the executable and endpoint before granting access. Keep the configuration
and executable outside employee-writable directories. For an initialized employee
with home `$H` and a configuration file at `$CONFIG`, run

```sh
synthetics --home "$H" secret grant model-gateway --brain-config "$CONFIG"
synthetics --home "$H" secret access
synthetics --home "$H" run --brain-config "$CONFIG"
```

The grant pins the entire normalized configuration, including the resolved
executable path, endpoint, headers, sandbox selection and model. A changed
fingerprint needs a new grant. Revoke obsolete grants separately. The pin covers
the executable path only, so the owner must also protect the executable itself.

The worker resolves the current value for each session and gives it to the Codex
process in `SYNTHETICS_GATEWAY_BEARER`. The shell environment policy excludes that
variable. Missing grants and invalid credentials fail before launch without a
fallback. Managed sessions discard raw executor stderr and mask an exact token
echo in the final summary. The executor and gateway must be trusted.

## Share with an access role

For a shared gateway, the owner can grant access to a role and then enroll
employees. An employee's job title, profile, company roster and messages never
create role memberships.

```sh
synthetics secret grant model-gateway --brain-config "$CONFIG" --role engineering
synthetics --home "$H" secret add-member engineering
synthetics --home "$H" secret access
```

`secret access` shows every effective grant, including its ID and the subject
that grants access. Direct and role grants are independent. To end access,
revoke every applicable grant or membership and check `secret access` again.

## Connect one Telegram bot

For a new single-home Telegram configuration, use a separate bot credential.
For example, import a private token file with

```sh
synthetics secret create ada-bot --stdin < "$TOKEN_FILE"
synthetics --home "$H" secret grant ada-bot --telegram
synthetics --home "$H" telegram init --token-secret ada-bot --thread owner
synthetics --home "$H" telegram serve
```

The original file remains untouched. The adapter stores only `token_secret` in
place of `token_file`. It resolves the token on startup. Stop the adapter before
changing or revoking its token and restart it to use a replacement. Run only one
poller per bot. Existing configurations are never overwritten by `telegram init`.
Multi-home Telegram configurations still use their existing token file.

## Rotate or withdraw access

```sh
synthetics secret rotate model-gateway
synthetics secret list
synthetics secret revoke GRANT_OR_MEMBERSHIP_ID
synthetics secret audit
```

Rotation preserves grants. Revocation stops future resolutions. Neither action
can recall a token already supplied to a running process. Stop affected processes
and invalidate the old credential at its provider when necessary. Once no grants
remain, `synthetics secret remove NAME` deletes the local record. Deletion alone
does not invalidate the credential with its provider or purge host backups.

`secret list` shows metadata, grants and role memberships across the host account.
`secret audit` shows the latest 100 changes and resolution decisions. A successful
resolution means the adapter received a value. It says nothing about provider
acceptance or work completion.

## Storage and limits

- The owner account keeps values, grants, memberships and audit in
  `~/.config/synthetics-secrets/store.sqlite3` (directory 0700, database 0600).
  The local backend stores **plaintext**. Protect the host, its backups and the
  account. No Keychain, network service or third-party dependency is required.
- The CLI refuses employee sessions. These application checks and file modes
  cannot isolate a process with the same OS account's filesystem privileges.
  Keep the store outside employee homes, workspaces and file grants.
- Direct grants and memberships bind to employee ID, resolved home path and
  latest Satchel restore. A moved or recreated home needs fresh authorization.
  Home archives contain neither this database nor its access rules. Manage the
  host store separately.
- Only credentials explicitly provisioned through this interface receive this
  handling. Free text, files and past records are not scanned or rewritten. If a
  value was pasted into chat, treat the original message as still containing it.
