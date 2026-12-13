# Pennant: the Slack adapter

Pennant connects one company's Slack app to many employee homes through the channel contract
(docs/channel-contract.md). Each employee posts under their own name and icon. Like Postern
(docs/postern.md) it never imports the Store; it only runs `synthetics --home H channel ...`.

Posting needs only the standard library. To also receive messages install the Slack extra below.
The note for the company's Slack administrator is
docs/pennant-it.md, and the app manifest is docs/pennant-manifest.yaml.

## Setup

1. A Slack administrator creates the app from `docs/pennant-manifest.yaml` and installs it. Copy the
   Bot User OAuth Token (`xoxb-...`) into a file only you can read:
   `install -m 600 /dev/null ~/.config/synthetics-channels/slack-bot.token`, then paste the token in.
2. Provision a channel key in every home Pennant serves, and route every address an employee may
   write to:

   ```sh
   python3 -m synthetics channel provision pennant --source-prefix slack: \
       --route david --route eng --home /path/to/homes/ada --home /path/to/homes/bea
   ```

3. Write `pennant.json`:

   ```json
   {"v": 1, "channel": "pennant",
    "key_file": "~/.config/synthetics-channels/pennant.key",
    "bot_token_file": "~/.config/synthetics-channels/slack-bot.token",
    "state_dir": "pennant-state",
    "employees": [
      {"home": "/path/to/homes/ada", "employee_id": "employee-...", "name": "Ada", "icon_emoji": ":owl:"},
      {"home": "/path/to/homes/bea", "employee_id": "employee-...", "name": "Bea"}],
    "humans": {"david": {"slack_user": "U0123ABCD", "real_name": "David Lu"}},
    "channels": {"eng": "C0123ABCD"}}
   ```

   - `employees`: each home and the employee it must hold. Pennant checks every home with
     `channel identity` and refuses to start on a mismatch.
   - `humans`: a person's Synthetics address, their Slack user ID (the message goes to the app's direct
     message with them) and their real name (used by the name guard).
   - `channels`: an address and the Slack channel ID it posts to. Invite the app to that channel.
   - Optional: `suffix` (default `Synthetics`; may be changed, never emptied), `deny_names`,
     `icon_url` per employee (the default icon is `icon_emoji` `:robot_face:`), `timeout` (seconds,
     default 10), `api_base` (https only; plain http only for a local test server).

4. For inbound add these top-level fields, replacing the IDs with your workspace and employee IDs.
   The humans entry **replaces** the one above. Use a separate state directory per workspace.

   ```json
   {"team_id":"T0123ABCD","app_token_file":"slack-app.token",
    "humans":{"david":{"slack_user":"U0123ABCD","real_name":"David Lu","default_employee":"employee-ada"}},
    "channel_defaults":{"eng":"employee-bea"}}
   ```

   Save the app-level token (`xapp-`, scope `connections:write`) in a separate 0600 file next to
   the config. Keep tokens, config and state operator-only. Verify each mapping: a Slack user ID
   speaks as the mapped sender over an authenticated channel. Use distinct employee IDs, home
   basenames, addresses, user IDs and channel IDs. Omit app_token_file for outbound only.

5. Try one cycle, then install it like Postern:

   ```sh
   python3 -m synthetics pennant run --config /srv/pennant/pennant.json --once
   python3 -m synthetics adapter install --label com.synthetics.adapter.pennant -- \
       /path/to/venv/bin/python3 -m synthetics pennant run --config /srv/pennant/pennant.json
   ```

## What a post does

Pennant claims each pending message before it calls Slack (contract §4), then calls `chat.postMessage`
with `username` = `<name> (<suffix>)` and the employee's icon.

| Slack answer | Ack | What happens next |
| --- | --- | --- |
| ok | `delivered`, receipt `slack:<channel>:<ts>` | a line in `state_dir/sent/<home>.jsonl` |
| no mapping for the `to` address | `failed`, not retryable, `unmapped_address` | a line in `state_dir/unrouted.jsonl`; nothing is posted |
| HTTP 429 or `ratelimited` | `failed`, retryable | that Slack channel waits Retry-After seconds; the contract returns the message to pending after 60 s |
| `invalid_auth`, `token_revoked`, `token_expired`, `not_authed`, `account_inactive` | `failed`, retryable | Pennant turns itself off (below) |
| timeout, lost answer, HTTP 5xx, `internal_error`, `fatal_error` | `uncertain` | Slack may have posted it: never resent blindly |
| any other error | `failed`, not retryable, with the error code | |

Posts to one Slack channel are at least one second apart, across all employees, because Slack's limit
is per app.

## Uncertain messages

At start and on every cycle, Pennant settles an uncertain claim only when its own sent log shows the
post. Anything else stays for the operator. `pennant status` counts them. Check the Slack channel,
then run `synthetics --home H channel reconcile --message ID --outcome delivered|failed --key-file K`.
`failed` returns the message to pending, so choose it only when you know it was not posted.

## Commands

- `pennant run --config C [--once] [--interval S]`: the adapter. It checks the bot token with
  `auth.test` first.
- `pennant off --config C [--reason R] [--by WHO]`: write `state_dir/OFF`. While it exists, Pennant
  claims nothing and messages stay pending. It stops future posts only; it can't unsend. `off` is
  allowed from anywhere, so stopping is never harder than starting.
- `pennant on --config C`: remove the switch.
- `pennant status --config C`: the off reason, and per employee the sent count and the uncertain
  count, plus the unrouted count. It doesn't take over a running Pennant's claims.
- `pennant sent --config C --employee E`: one employee's sent log (E is the employee ID, name or home
  directory name).

`run`, `on`, `status` and `sent` are refused inside an employee session.

## Receiving messages

Run one instance. It checks the workspace against auth.test. The continuous process opens Socket
Mode; `--once` drains existing queued events but never connects to the socket. An event is saved in
`state_dir/inbox` before acknowledgment and removed after processing. Retries use the channel
contract's deduplication. Keep this directory private; it can contain complete event payloads.

If decoding or processing raises an exception, Pennant moves that event to `inbox/bad/`
(mode 0700), records `receive_failed` and the filename in `unrouted.jsonl`, and continues.
These private files contain the original payload and are not retried automatically. Check the
destination before manual recovery: delivery may already have happened. Remove resolved files.

For a mapped human, a reply to a logged employee root post goes to that employee, even in a DM.
Otherwise DMs use the human's default_employee and channels use channel_defaults. No matching
employee or unknown sender: inspect unrouted.jsonl (includes a preview). Unmapped DMs trigger
at most one setup notice per user under the app's name; channels stay silent. Bot messages and
subtypes such as edits are ignored. While off, messages processed go to the unrouted log instead
of an employee. Stop the adapter to disconnect. No history replay is requested.

## Corporate wheelhouse and install

On a connected build host with the same target Python, from the reviewed source root:

```sh
python3 -m pip wheel --wheel-dir wheelhouse '.[slack]'
```

Transfer the reviewed wheelhouse (including slack_sdk 3.51.0) through the company's approved
artifact process. In the adapter's virtual environment on the destination:

```sh
python3 -m pip install --no-index --find-links wheelhouse 'synthetics[slack]'
python3 -c 'from slack_sdk.socket_mode import SocketModeClient'
```

Use a clean environment so an older installed engine with the same version isn't retained.

## Separate teams on one host

By default, Pennant uses the shared address book for all employees. To restrict
who can exchange messages, add a top-level `access` object in pennant.json:

```json
"access": {"employee-ada": ["alex", "eng"], "employee-bea": ["sam", "ops"]}
```

Use actual employee IDs, keys from `humans` (Slack U/W IDs) and keys from
`channels` (C/G IDs). List every employee, even if their list is empty.
A DM default must include its sender; a channel default must include its
channel. Restart Pennant after changes. Older versions ignore this field:
upgrade before relying on it.

Ada may DM Alex and post in eng, not ops. She receives eng messages only
from Alex. Even replies to her earlier posts must pass both checks. Denied
messages go to the adapter's unrouted log without a body preview and aren't
rerouted; denied outbound claims fail permanently (`address_denied`). Keep
home channel routes consistent with this list. A channel post is visible to
all its Slack members, not just listed humans. This limits routing, not
Slack membership, adapter access to the inbound spool, or OS access to homes.

## One Slack workspace, several laptops

Use **one hub** instead of `pennant run` and one **connector** per employee.
The hub can run on an ordinary laptop. It needs outbound connections to
Slack and an existing trusted HTTPS relay, not a public listener. When the
hub sleeps, Slack messages may be missed: Socket Mode is not a history
sync. Already queued replies wait. When just an employee sleeps, the
relay holds their incoming messages. Don't run a second hub for failover.

### Prepare the relay and keys

Use a separate relay tenant per workspace. The relay operator can read
pending text; this is not end-to-end encrypted. Follow the relay's
docs/pennant.md for migration and issue these credentials privately:

* Hub: `token issue ID pennant-hub hub --host LABEL`.
* Each employee: `token issue ID pennant EMPLOYEE --host LABEL`.
  Use the actual canonical employee ID, not a display name. Verify the
  tenant, workspace, employee and recipient **before** handing over each
  token. An empty poll cannot detect a swapped token: outgoing messages
  would be attributed to the token's employee. A typo in the hub roster
  can fill a queue even if nobody has a token for it.

Keep config and state in operator-only directories (0700), tokens in
separate regular files (0600), outside employee workspaces. Never send
Slack credentials or the hub token to connectors, or employee channel
keys to the hub. Stop old adapters first. Keep one state directory with
its original tenant and workspace; don't reuse addresses or IDs.

### Hub laptop

Install the Slack extra and prepare both Slack tokens as above. Write
`hub.json` (substitute real IDs, addresses and HTTPS origin):

```json
{"v":1,"team_id":"T0123ABCD","state_dir":"hub-state",
 "bot_token_file":"slack-bot.token","app_token_file":"slack-app.token",
 "relay":"https://relay.example","relay_token_file":"hub.token",
 "employees":[
   {"employee_id":"employee-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","name":"Ada","icon_emoji":":owl:"},
   {"employee_id":"employee-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","name":"Bea","icon_emoji":":bee:"}],
 "humans":{"alex":{"slack_user":"U0123ABCD","real_name":"Alex Smith",
                   "default_employee":"employee-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}},
 "channels":{"eng":"C0123ABCD"},
 "channel_defaults":{"eng":"employee-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},
 "access":{"employee-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa":["alex"],
           "employee-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb":["alex","eng"]}}
```

With access lists, **to must be an address key** (alex or eng here),
not a raw Slack ID. Include both human and channel for channel messages.
A thread stays with its recorded owner, even if defaults change. Changing
access doesn't recall items already in transit. Run
`python3 -m synthetics pennant hub --config hub.json`. Adding `--once`
still contacts Slack and may send queued posts; it skips the socket.

### Employee laptop

For Ada, provision a dedicated local key and route only her addresses:

```sh
python3 -m synthetics channel provision pennant --home /homes/ada \
  --source-prefix slack:T0123ABCD: --route alex --key-dir /private-keys/ada
```

Write `connector.json` beside Ada's relay token (paths relative to config
or absolute, no tilde):

```json
{"home":"/homes/ada","employee_id":"employee-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
 "team_id":"T0123ABCD","key_file":"/private-keys/ada/pennant.key",
 "relay":"https://relay.example","relay_token_file":"ada.token"}
```

Run `python3 -m synthetics pennant connector --config connector.json`.
Repeat for Bea with her own ID, home, key directory, token, and both
`--route alex --route eng`. Check a DM to Ada and a channel message to Bea,
then reply in each thread. Check names, icons and the receiving homes.

### Stop and recover

* Use `python3 -m synthetics pennant off --hub --config hub.json`
  to pause hub forwarding; substitute on to resume. Stop the processes to
  disconnect. Revoke lost tokens on the relay. A post in progress cannot
  be recalled.
* Relay acceptance is not Slack delivery. The connector marks a submitted
  post uncertain until it sees delivered or rejected. Unlike local mode,
  even a definitive Slack rate refusal after a relay claim is final.
  Check Slack before replacing a rejected post. For ambiguous results
  or missing records, inspect the original conversation and use channel
  reconciliation (channel-contract.md §4); don't blindly resend.
* Restart with the same state to retry outstanding finishes, not Slack
  posts. Protect hub.sqlite3 and spool files as private message data.
  Monitor disk and unrouted.jsonl: oversized requests (over 64 KiB
  including encoding) can be rejected. Full queues cause backoff; bring
  the affected connector online. Pending text has no automatic expiry;
  relay deduplication records grow until tenant deletion.
