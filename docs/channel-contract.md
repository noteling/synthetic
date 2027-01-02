# Channel contract v1 (M25)

Synthetics does not depend on any one messaging provider. A company connects
its own channels (mail gateway, ticket system, chat bot, a shell script) through
one versioned, transport-neutral contract: the `synthetics channel` commands,
speaking JSON lines. Telegram is one optional adapter, not a requirement.

An adapter never imports the Store or opens SQLite. It runs

```sh
python3 -m synthetics --home HOME channel COMMAND --key-file KEY [--instance ID] [options]
```

once per employee home it serves. The maintained reference adapter is Postern
(docs/postern.md).

## 0. From nothing to a first reply (operator)

`--home` has two places. Before the subcommand it selects the one home a
command acts on (default `SYNTHETICS_HOME`, else `~/.synthetics/rowan`).
`channel provision` instead takes its homes **after** the subcommand, one
`--home` per home (repeatable, required).

```sh
H=/path/to/homes/alex-assistant
# 1. Create the employee. --name and --role are required. --human writes
#    humans.json for this fresh home (sender + default_human); each
#    --human-channel adds a source prefix whose events count as that human's.
python3 -m synthetics --home "$H" init --name "Alex's assistant" --role "assistant" \
    --human alex --human-channel postern:
# 2. Provision the channel (§1). The key goes to ~/.config/synthetics-channels
#    unless you pass --key-dir.
python3 -m synthetics channel provision postern --source-prefix postern: \
    --route alex --home "$H"
# 3. Run the employee (§6), then the adapter (docs/postern.md).
python3 -m synthetics --home "$H" worker install --runtime-config --limit-notify alex
```

- **Prerequisite:** the worker runs the Claude CLI (`--claude`, default
  `~/.local/bin/claude`, then `PATH`) as the same OS user, and that CLI must
  already be logged in **for the `HOME` the worker gets**. `worker install` writes the
  installer's own `HOME` into the plist (§6), so run `claude` once by hand in that
  same environment and check it answers before you install the worker. Do not
  install from a shell with a scratch `HOME`: claude there answers "Not logged in"
  and every event stays `accepted`. For a throwaway test company keep only the
  *keys* apart: `channel provision … --key-dir DIR` and an absolute `key_file` in
  `postern.json`.
- **Importing `synthetics`.** `python3 -m synthetics` works when the current
  directory is the Synthetics checkout or `PYTHONPATH` names it. The installed
  plists do not depend on your shell: they run the installer's interpreter
  (`sys.executable`, absolute) with `PYTHONPATH` and `WorkingDirectory` set to the
  checkout the installing command was imported from (§6).
- **Human prefixes.** `humans.json` `channel_prefixes` (or `--human-channel`) are
  matched against the inbound line's `source`, the same field the channel's
  `--source-prefix` checks. An event counts as a human's when its `sender` is in
  `senders` or its `source` starts with one of these prefixes. Use one prefix for
  both, e.g. `postern:`, and send `source` values such as `postern:shell`.
- **Reply address.** The employee answers with its own `message_send` /
  `question_ask`, or asks a human with `need_open`. It normally addresses the inbound event's `sender` (the prompt
  asks it to keep the thread and set `in_reply_to`). The adapter only sees a reply
  if that address is one of the channel's `--route`s. Route every sender you feed
  in. Otherwise the reply is still queued, but it waits undelivered: the
  employee's tool result shows `routed_by: []`; after 10 minutes `doctor` warns
  `outbox_stuck` and, because no channel routes the address,
  `outbox_unroutable`. `channel pending` reads the routes each time it runs, so
  adding the route later (`channel register`) releases the message on the next
  cycle.
- **Inside an employee session.** Every `channel` command and `init` (owner-only)
  are refused when `SYNTHETICS_SESSION_RUN` is set. A delegated session can run
  these steps only through a frozen kit that passes the `kit.run` check and acts
  on a scratch company it creates (docs/authority.md, "Kits"). On real homes they
  stay operator steps.

## 1. Provisioning (operator)

```sh
python3 -m synthetics channel provision NAME \
    --source-prefix NAME: --route ADDR [--route ADDR ...] \
    --home HOME [--home HOME ...] [--key-dir DIR]
```

writes `DIR/NAME.key` (32 random bytes, hex, mode 0600, never printed; `DIR`
defaults to `~/.config/synthetics-channels`, and `~` is expanded). If that file
already exists it is kept and re-registered, so provisioning is idempotent. Only
its SHA-256 is registered in each home. `channel register NAME --key-file F
--source-prefix ... --route ...` re-registers an existing key; the record keeps
its identity and the given routes replace the old ones. Both are refused inside
an employee session.

- **source prefixes**: an inbound line's `source` must start with one of them.
- **routes**: the recipient addresses (`to` of outgoing messages) this channel
  may see and deliver. Delivery commands only expose messages routed to the channel; the explicit
  event-reply read described below is a narrow sender-and-event exception and does not deliver.
  A channel with no routes delivers nothing
  (fail closed).

## 2. Common rules

- Every request and response line carries `"v": 1`. `channel version` (no key)
  prints `{"v":1,"supported":[1],"synthetics":"…","features":[…]}`. A future v2 adds
  commands or fields; v1 lines keep working while `supported` lists 1.
- `features` lists additive v1 pieces (#100 P1): `inbound.provider` (the inbound
  `provider` field, §3), `inbound.direct_chat` (one-to-one chat, §3), `identity` (§3.3), and, for remote relays (relay R3),
  `inbound.level` (the inbound `level` field, §3), `hop` (`channel hop`, §4.1)
  `ack.routed_to` (`routed_to` on a delivered question's ack, §4) and `reconcile.routed_to`
  (`channel reconcile --routed-to`, §4, #188), `image` (`kind: "image"` rows with
  an `image` field, §4.2), `reconcile.final` (`channel reconcile --final`,
  §4, synthetics-relay #12), `team_ask` (team asks across hosts, §4.3), and `request_claim` (who's on it across hosts, §4.4). An adapter
  uses one only when it is
  listed, so the same adapter keeps working against an older Synthetics, whose
  version line has no `features` at all.
- Every other command needs `--key-file`. The key selects the channel record.
- Exit status: `0` when every line was processed, including per-line
  rejections; `2` for a whole-command failure (`auth_failed`, `in_session`,
  `sealed`, usage). A whole-command failure prints one line
  `{"v":1,"result":"rejected","error":{"code":…,"message":…}}`.
- Commands are refused inside an employee session (`SYNTHETICS_SESSION_RUN`
  set). They are adapter and operator operations, never model tools.
- `--instance ID` names this adapter process. When a new instance first uses
  the channel, claims held by the previous instance become `uncertain` (§4).

### Error codes (closed set)

| code | meaning |
|---|---|
| `bad_version` | line `v` is not supported |
| `bad_line` | not JSON, not an object, or a field is missing or malformed |
| `auth_failed` | key file missing, unreadable, or not registered in this home |
| `source_not_allowed` | `source` does not start with one of the channel's prefixes |
| `not_routed` | the message (or event) does not belong to this channel |
| `unknown_message` | no such message or question in this home |
| `conflict` | the same idempotency key with different content, or a competing claim/outcome |
| `invalid_state` | the operation is not allowed in the current delivery state |

An inbound line whose `question_id` names a question that is no longer open, sent by that question's
recipient, is rejected `invalid_state` with `"late_reply": true` in its error (relay-answer slice 2). The adapter
may then feed the same line without `question_id` and tell the human once that the question was already closed.
The field is present only when true; any other `invalid_state` has no such field.
| `in_session` | refused inside an employee session |
| `sealed` | the home was sealed by `synthetics home extract --move` (docs/satchel.md §Move); it takes no inputs or deliveries |

## 3. Inbound

```sh
channel inbound --key-file KEY < lines.jsonl
```

One request line per message:

| field | required | meaning |
|---|---|---|
| `v` | yes | `1` |
| `external_id` | yes | the provider's stable message ID; the dedup key with `source` |
| `sender` | yes | the sender's identity as configured in `humans.json` or a colleague ID |
| `body` | yes | message text |
| `source` | yes | must start with a channel source prefix, e.g. `mail:inbox-1` |
| `occurred_at` | no | ISO 8601 time at the provider |
| `thread` | no | stable conversation ID |
| `in_reply_to` / `reply_to` | no | generic reply metadata; never answers a question |
| `question_id` | no | answers that open question (correlation) |
| `routed` | no | `true` only: see §3.1 |
| `recipient_work_id` | no | the receiving employee's work this concerns (M23) |
| `project` | no | single-project tag for unbound channels (M21) |
| `provider` | no | provider message references, e.g. `{"message_id": 41, "reply_to_message_id": 40, "chat_id": 7}` (#100 P1, feature `inbound.provider`) |
| `level` | no | the sender's message level `urgent`, `normal` or `background` (#170); absent or null is normal, anything else `bad_line`. Part of the idempotency payload, like `provider`. An answer is stored urgent whatever its level (#170 U1). Feature `inbound.level` |
| `kind` | no | `"message"` (the only v1 kind) |
| `direct_chat` | no | `true` only: authenticated one-to-one conversation (feature `inbound.direct_chat`) |

With `direct_chat: true` the adapter attests that the verified human sender
and this employee alone are participants. Never set it for groups, shared
threads, forwarded transcripts, peers or uncertain audiences. It preserves exact
nonblank body text (including outer whitespace), never triggers automatic
approval matching and cannot accompany a question answer or team ask.
The flag participates in idempotency; only the original channel may replay
that message. Neither a matching thread nor provider metadata substitutes
for this assertion. A client relying on these semantics must refuse to send
if the engine does not advertise the feature.

One response line per request line, in order:

```json
{"v":1,"external_id":"…","result":"accepted|duplicate|rejected","event_id":"event-…|null","error":null}
```

`provider` is a flat object of 1 to 8 keys matching `[a-z][a-z0-9_]{0,31}` exactly (no trailing newline); each value is a
signed 64-bit integer, nonempty text of at most 64 characters, or null; the whole object is at most 256 UTF-8
bytes. Anything else is `bad_line`. It is stored on the event as `provider`, takes part in the
idempotency check (the same `external_id` with other refs is `conflict`), is not interpreted by
the engine and is never echoed by `event-status`. It is not hidden: the employee sees it on the event
(for example in `pending_events`). It never answers a question or wakes work.

Every accepted event is stamped `auth: {channel: …}`. Redelivering the same
`(source, external_id)` with the same content returns `duplicate` and the
original `event_id`; different content returns `conflict`. Adapters may
therefore retry a whole file safely.

**One conversation, one `source` (claim C1).** When two homes read the same provider conversation (a shared
group chat, channel or thread), their adapters must feed it with the same `source` and the provider's own message
ID as `external_id`. The engine then knows both homes received one human request, and only one employee sends the
outward follow-up (docs/request-claims.md). Under different `source` names the request is still matched by its
words within 10 minutes, but only when the words are the same; see the known misses in docs/request-claims.md.

`channel event-status --event ID` prints one line, written by `json.dumps` with
its default separators (a space after each `:` and `,`), for example

```json
{"v": 1, "event_id": "event-…", "state": "accepted", "run_id": null, "question_id": "question-…", "in_reply_to": null}
{"v": 1, "event_id": "event-…", "state": "processed", "run_id": "run-…", "question_id": null, "in_reply_to": null}
```

`state` is `accepted` or `processed`, and `run_id` is `null` while `accepted`.
`question_id` is the question the event answered (its line's `question_id`), and
`in_reply_to` its generic reply metadata; both are `null` when absent (#25 P2,
additive). The output is IDs and state only, never a body or sender.

`channel event-status --source S --external-id X` finds the event this channel fed
with that `source` and `external_id`, so an adapter that lost an `inbound`
response can learn whether the line arrived. It answers only for this channel's
own events: a missing event and another channel's event get the same
`not_routed` refusal. Every lookup is audited as `channel.event_lookup` with the
channel, source, external ID and result, never a body. Give either `--event` or
both `--source` and `--external-id`; anything else is `bad_line`. `--source` and
`--external-id` are at most 256 characters each; a longer one is `bad_line` and is
not audited, like the other malformed calls.
Parse the line as JSON; don't grep for `"state":"processed"`, which has no space
and never matches. The same applies to every contract response line. **processed** means the employee session that captured
the event has *finished*, not merely started. An event this channel did not
deliver is `not_routed`.

Expected latency: a running worker polls every `--poll` seconds (default 2) and
starts a session for new events. That session may take minutes, up to four times the
worker's inactivity `--timeout` (default 600 s) for streaming executors, so poll `event-status` (every few seconds
is enough) rather than waiting a fixed time. Without a running worker
(`worker install`, §6, or `serve`) an event stays `accepted` indefinitely.

Inbound and delivery are separate steps. A reply exists only after the session
that read the message has run, so the adapter cycle that feeds a message never
also delivers its reply. Run the adapter continuously (Postern's default loop,
or as a launch agent), or run a later delivery cycle after `event-status` says
`processed`.

### 3.1 Answers relayed by an operator (C1)

An answer to a question must come from the question's recipient. When an
operator or secretary relays a human's answer (the human addressed by the
question did not type it into this channel), the line must say so:
`"question_id": "question-…", "routed": true`. Synthetics then records
`routed_by = channel:<id>` and `to_id = sender` on the question (audited
`question.routed`) in the same transaction that accepts the answer, so a line
rejected for any reason (for example a reused `external_id` with a different
body) leaves the question unstamped. Without `routed: true` such a
line is rejected with `invalid_state`. `routed: true` is honoured only when
`sender` is listed in the home's `humans.json` `operators.senders`; from any
other sender (or with no humans.json) the line is rejected with
`invalid_state` and the question is left unchanged. Senders listed under `operators` in
`humans.json` are never treated as the human, so a relayed answer is visible as
secondhand, not silently promoted.

### 3.2 Reading one question in full (`channel question`, #25)

```sh
channel question --key-file KEY --id question-…
```

prints one line with the full text of an open question addressed to this
home's human, so an answer surface (docs/answer-desk.md) can show what is
being answered; `status.json` carries only the first line.

```json
{"v": 1, "question_id": "question-…", "to": "david", "body": "…", "work_ids": ["work-…"], "created_at": "…", "thread": null, "approval": null, "error": null}
```

- `approval` (#181 s2, additive) is `null` unless the question is a Countersign request still waiting for its
  answer; then it is `{"id", "kind", "action", "answer_by", "approve_text"}`, where `approve_text` is the exact
  reply that approves it (docs/countersign.md). The answer desk's Approve button sends that text.

- It returns the body only when the question is `open`, its `to` is the
  home's `humans.json` `default_human`, it has not been routed to anyone else
  (`to_id` empty or that human), and the key belongs to a channel registered in
  this home. Every other case (unknown ID, answered or withdrawn, addressed to
  an employee, relayed to an operator, no `humans.json`) gets the same
  `unknown_message` line with the same message, so the response never says
  whether the question exists.
- It is read-only. Every call writes one audit row `channel.question_read`
  with the question ID, the channel and `returned|refused`, never the body.
  Only a full ID (`question-` plus 32 hex) is looked up; any other `--id`
  (a prefix, an over-long or odd string) gets the same refusal and is audited
  with the record ID `(malformed id)` instead of the string.
- A key from another home is `auth_failed` (exit 2, no audit row); inside an
  employee session it is `in_session`.
- A consumer must not log or cache the body.

### 3.3 The home's employee (`channel identity`, #100 P1)

```sh
channel identity --key-file KEY
```

prints `{"v": 1, "employee_id": "employee-…", "name": "…", "error": null}` from the home's
own identity record. An adapter that serves several homes pins each configured home to its
`employee_id` and refuses to run that home on a mismatch. Keyed like every command (another
home's key is `auth_failed`, exit 2) and refused inside an employee session. Read-only; feature
`identity`.

## 4. Outbound

Delivery state is kept per message × channel:

```
pending → claimed → delivered | failed
                  ↘ uncertain → (reconcile) delivered | pending
failed (retryable) → pending after 60 s, attempt + 1
pending | uncertain | failed | expired claim → (operator drop) failed, never sent (#140)
```

- `channel pending [--limit N] [--to ADDR] [--after TIME] [--thread ID]`
  (limit: default 50, max 200) lists messages routed to
  this channel that are pending on it and not delivered by any channel:
  `{"v":1,"message_id","kind","question_id","to","body","thread","in_reply_to",
  "recipient_work_id","project","sender","created_at","attempt","level"}`.
  `level` is the message's level (`urgent|normal|background`, #170; questions
  are `normal`); an adapter that doesn't carry levels ignores it.
  The list is oldest first. `--to`, `--after` and `--thread` (feature
  `pending.filter`) apply before the limit: only messages to that address,
  created after that ISO 8601 time, or in that thread (messages without a thread
  stay in). An adapter that never sends some of the messages must leave them out
  this way. They stay pending, and once there are as many as the limit, it
  would never see a newer one.
- `channel claim --message ID` must succeed **before** any external side
  effect. It leases the message to this instance for 600 s and returns the same
  view with `"state":"claimed"`. A second claim gets `conflict`.
- `channel ack` reads outcome lines from stdin:
  `{"v":1,"message_id":…,"outcome":"delivered|failed|uncertain","receipt":"…","retryable":false,"detail":{}}`
  and answers `{"v":1,"message_id":…,"result":"recorded|duplicate|rejected","state":…,"error":…}`.
  Ack only a claimed message. Repeating the same outcome and receipt before
  the message is claimed again is `duplicate`; the same outcome on a later
  claim (a second retryable failure with no receipt, say) is that attempt's
  own outcome and is `recorded`. A different outcome after a final one is
  `conflict`.
- `routed_to` (feature `ack.routed_to`, relay R3): on a `delivered` ack of a
  `kind: "question"` message, the canonical employee ID the adapter delivered
  it to (a question addressed by alias, say `codex-manager`). It is stamped with
  `question_routed` (audited `question.routed`, `routed_by: channel:<id>`) in
  the ack's own transaction, so that ID's reply is accepted as the answer. Only
  an employee ID (`employee-<32 hex>`), only with `delivered` and only on a
  question, else `bad_line`; a question already
  routed to another ID is `conflict` and the ack is not recorded. Fieldpost
  makes the same stamp in-process.
- **No blind resend.** An expired lease, or a claim left by a replaced
  instance, becomes `uncertain`, never `pending`. `channel uncertain` lists
  them; `channel reconcile --message ID --outcome delivered|failed [--receipt R]
  [--note N] [--by WHO] [--routed-to EMPLOYEE_ID] [--final]` is the only way out.
  `failed` returns the message to pending as a recorded decision. Reconcile also
  re-opens a final `failed`.
- `--final` (feature `reconcile.final`, synthetics-relay #12): only with
  `failed`, when the channel knows the message can never be delivered (a relay
  `expired` or `rejected` it). The message ends final `failed` (reason
  `final: <note>`, no resend), and in the same transaction the sending employee
  gets one inbox event: `kind: "delivery_failed"`, sender and source `runtime`,
  `external_id` `delivery-failed:<message_id>`, with `message_id`, `channel`,
  `work_id` (the message's, or null) and a short body quoting at most 300
  characters of the note. It is the runtime's input (like `job_exit`), so it can
  never verify evidence. At most one notice per message, ever: repeating the
  same reconcile is `duplicate`, and ending it final again after a plain
  `failed` re-opened it records the decision without a second notice. A
  question the employee closed (#182) ends `failed` with no notice. Allowed from
  `uncertain` or `failed` (a non-retryable `failed` ack is final already; a
  later `--final` adds the notice). Without `--final` nothing changes.
- `--routed-to` (feature `reconcile.routed_to`, #188): the same stamp as
  `routed_to` on a delivered ack, for a question whose delivery went `uncertain`
  and is reconciled `delivered`, made in the reconcile's own transaction. The
  same rules: only an employee ID, only with `delivered`, only on a question
  (else `bad_line`); a question already routed to another ID is `conflict`, and
  the reconcile is not recorded. Without it a reconciled alias question stays
  unrouted, and its recipient's reply is refused as the answer. The routed ID is
  part of the recorded decision: repeating the same outcome, receipt and
  `--routed-to` is `duplicate`; a repeat that adds or changes it is refused.
  If the question was already reconciled `delivered` without `--routed-to`,
  the operator's way out is `synthetics --home HOME question-routed ID --to-id
  EMPLOYEE_ID --by WHO`, the same stamp (audited `question.routed`), made after
  checking which employee received it.
- **Never send (#140).** When the operator has verified a message was not
  delivered and it must not be sent (a stale "worker stopped" notice, say), the
  operator runs `synthetics home drop ID --reason R [--by WHO]`. Every channel
  state that is not final becomes `failed` ("dropped by the operator: R"), the
  message is `dropped` and no channel lists or claims it again. Refused when any
  channel recorded `delivered`, when it is already dropped, or while a claim
  lease is live (wait for the ack, or for the lease to expire into `uncertain`).
  Only the operator drops: not an employee session, not a channel key.
  Reconcile refuses a dropped message. `outbox_list` shows it as `delivery`
  `failed` with `dropped: {by, at, reason}` (the message keeps a `drops` list; a
  message held after a restore keeps `hold_history`, docs/satchel.md), and it
  leaves `outbox_stuck`.
- **Closed question (#182).** When a question is withdrawn (`question_close`
  without `event_id`, or a click request expires), answered, or answered by
  proxy, its outbox message is cancelled in the same transaction. Every channel
  still `pending` on it, and every channel routing it that hasn't seen it yet,
  becomes final `failed` ("cancelled: question Q ..."), and the message records
  `cancelled: {by, at, reason, question_id, from_states}`. Pending lists skip it
  and a claim is `invalid_state`. A live claim and an `uncertain` outcome are
  left alone: a retryable `failed` ack or a reconcile to `failed` then ends final
  `failed`, never `pending`, and `delivered` stays `delivered`. `delivery` reads
  `failed` unless a channel delivered it, or while a claim or `uncertain`
  remains; it leaves `outbox_stuck` once nothing is left to settle. The operator
  may still drop it while a channel is `uncertain`; otherwise a drop is refused
  ("already cancelled: question Q ..."). The closing call reports
  `outbox: {message_id, outcome, channels}`, outcome `cancelled`,
  `already_failed`, `none`, `delivered`, `in_flight` or `uncertain`. Nothing
  sends a follow-up by itself; the employee decides whether a note is needed.
- **Stale stop notices (#140).** When a session starts, the worker drops its own
  `worker-stop-*` and `worker-failure-pause-*` messages that are still pending
  and were never claimed (by `worker`, reason "worker serving again"): the
  worker is back, so the notice is stale. A notice that was claimed, acked or is
  uncertain may have reached someone and stays for the operator. One
  `message.dropped` audit row each; no new message.
- Once any channel records `delivered`, the message leaves every channel's
  pending list. A late ack from another channel is recorded, not a conflict.
  `outbox_list` shows the overall `delivery` state and `channel_states`.
- When should you ack `uncertain`? When the provider call timed out or its
  answer was lost: you do not know whether the human received it.

### 4.1 Hop notices (`kind: "hop"`, Docket P1b)

A store queues `kind: "hop"` rows by itself (never a session) when a question it
was asked is carried onward: the recipient asked someone else with `relays`,
that onward question was answered, or it was withdrawn. The row adds a
structured `"hop": {"question_id": <asker's question>, "hop":
"with-person|answered-pending-relay|with-manager", "person", "since", "via":
<the onward question>}`; `body` is only a fixed rendering of those fields.
Deliver it only into the asker's store with `Store.question_hop` after checking
that the asker asked `question_id` of this sender (Fieldpost: its correlation
table). An adapter that can't call the store (a remote relay client) uses
`channel hop` on the asker's home (feature `hop`, relay R3): stdin lines
`{"v":1,"question_id","hop","person","since","via","sender"}` (`person` only and
always for `with-person`; `since` an ISO time with a timezone), answered
`{"v":1,"question_id","result":"recorded|duplicate|stale|rejected","error"}`.
`duplicate` is the same `via` and `hop` again, `stale` a notice older than the
current one. A notice is accepted only from the channel that delivered the
question's message: an ack `delivered`, `reconcile --outcome delivered`, or the
in-process `Store.delivery_record(..., status="delivered")` path a co-located
adapter uses (#187 review nit d1).
Shape errors are `bad_line`, an unknown question `unknown_message`; a sender
who is not the question's recipient, a question that is not open, or a channel
that did not deliver the question is `invalid_state`; none of them changes anything. It is never an inbox event, never wakes work and never answers. An
adapter that does not support hops acks `failed` (non-retryable); it must not
deliver one as a message.

### 4.2 Images (`kind: "image"`, feature `image`)

An employee's `message_send(image=PATH)` queues a `kind: "image"` row (image-send S1). The Store checked
it at queue time: the file was inside the sender's workspace (after realpath, opened with `O_NOFOLLOW`, a regular
file), PNG or JPEG by magic bytes, at most 10 MB, width + height at most 10000 and a side ratio at most 20, and
`to` is the home's `default_human`. The pending view adds
`"image": {"sha256","size","type":"png|jpeg","width","height","name","path"}`, where `path` is the snapshot
`<home>/attachments/<sha256>.<png|jpg>` (0600). `body` is the caption. Send only bytes that still match `size`
and `sha256` (`synthetics.imagefile.load_path`); a mismatch is acked `failed` with no provider call. Telegram
sends the photo first (`sendPhoto`, no document fallback; a rejection is `failed`), captioned with the rendered
text when it fits 1024 characters, otherwise followed by ordinary text parts. An adapter that can't show images
acks `failed` (non-retryable): it must never deliver the body alone as if it were the whole message. Fieldpost
settles an unknown kind `unsupported`, recorded failed on the sender's row.

### 4.3 Team asks across hosts (feature `team_ask`, team ask T2)

A team ask (docs/team-ask.md) lives in the asker's project log; that ledger is the only truth. A relay client
carries it to members whose home is on another host, as one *leg* per member. No other host keeps a copy of the
ask and nothing locks it remotely.

Asker's home:
- `channel asks-out --member ID [--member ID …]`. `--member` names each employee the client routes to
  another host; without it the command is refused (`bad_line`), so the ask text never goes to anyone the client
  didn't name. Its only write: the home keeps the latest `--member` list (with the time it changed), and a member
  on it is never passed `not_on_this_host`; it waits for its leg, and with no leg recorded 7 days after the ask
  (the relay's envelope expiry) it is passed `leg_failed`. It prints one line per leg to send, `{v, project, ask, member, level, at, body}`, for this home's
  own open asks: the member must have been asked, must not have passed, must have no home on this host and no
  leg yet. It also prints `{v, project, ask, member, ended: "answered"|"closed", envelope}` for each leg whose ask
  ended and that hasn't been stood down.
- `channel ask-leg` (stdin JSONL): `{v, project, ask, member, envelope_id}` records a sent leg (ledger entry
  `ask_leg`), result `recorded`, `duplicate` or `final` (the ask ended before the leg was recorded: don't send
  it). `{v, project, ask, member, handled: true}` records that an ended ask's leg was stood down.
- `channel ask-in` (stdin JSONL): `{v, project, ask, member, kind, body|reason}`, where `kind` is `answer` (with
  `body`), `pass` (with `reason`: only a structured pass, never text) or `failed` (the relay rejected or expired the
  leg; recorded as a pass with reason `leg_failed`). The asker's home records it on the member's behalf. A remote
  answer is taken even while a local member holds the ask: the first answer is final. Result `recorded`,
  `duplicate`, or `late` when the ask had already ended: feed the reply as a plain message instead.
  A text reply from a home without the feature is always `kind: answer`.
- `channel ask-claim-in` (feature `ask_leg_claim`, claim C2b; stdin JSONL): `{v, project, ask, member}`, a remote
  member's claim on its leg, which its client asks for before feeding the leg. The asker's home notes it in the
  project log as that member's claim (`ask_claim` with `member`), under the same rules as a local claim. Result
  `granted` with `lease_until` (again while that member holds), `held_by` with `held_by: {employee, until}` (another
  live holder: the member's client leaves the leg unacked and asks again next pass), or `final` with `state`
  (`answered`, `closed`, or `passed` for a member that passed: the leg is stood down as usual).
- Ledger refusals are `invalid_state` with the ledger's `reason` (`no_leg`, `not_member`, `already_legged`, …);
  an unknown project or ask is `unknown_message`.

Member's home:
- An inbound line may carry `team_ask: {project, ask, asker}`; `asker` must be the line's `sender` and the line
  must not carry `question_id`. The event keeps it as `team_leg`. The member replies to the event to answer, or
  calls `team_pass` with `event` and a reason.
- That pass queues a `kind: "team_pass"` row to the asker: `body` is the reason, `in_reply_to` the leg event, and
  the pending view adds `"team_pass": {"project", "ask"}`. A client without the feature acks it `failed`, so a pass
  is never delivered as an answer.
- `channel leg-handled --source S --external-id X` (the source and external_id the leg was fed with): the ask
  ended elsewhere. The leg's event is consumed with no session (`settled`), or `late` when a session already
  took it. Between two client passes a member may still spend one session on an ask someone else answered.

### 4.4 Who's on it across hosts (feature `request_claim`, claim C2)

The relay client carries a human request's claim between a member home and the company's claims coordinator
(docs/request-claims.md, "Across hosts"). Keys and IDs only; no body ever leaves the home for a claim.

- `channel claims-via --employee ID | --none`: the coordinator this client names. The home keeps the latest value
  (rewritten only when it changes) and prints `{v, claims_via, here, error}`; `here` is true when the coordinator
  is this home or a sibling home on this host (no hop then). Anything but an employee ID is `bad_line`.
- `channel claims-out`: one line per follow-up waiting for the coordinator, `{v, message_id, k1?, k2?, at, via}`
  (`at` = when the request arrived here). Such a row is never listed by `pending` and `claim` refuses it
  (`invalid_state`).
- `channel claim-in` (the coordinator's home, stdin JSONL): `{v, claimant, ref, k1|k2, at}`, where `claimant` is the
  envelope's sender and `ref` its message id. Answers `{v, ref, result: "granted"}` or `{v, ref, result: "held_by",
  held_by: {employee, until, state}}`; the same claimant gets the same answer again. `bad_line` when the shape is
  wrong, the claimant is this home, or this home is not the coordinator.
- `channel claim-result` (the member's home, stdin JSONL): `{v, message_id, result: granted|held_by|unconfirmed,
  held_by?}` (held_by exactly with result held_by). Answers `granted` (released), `cancelled` (never sent; one
  `claim_held` notice), `released` (with `claim_unconfirmed`) or `duplicate`; `unknown_message`, or
  `invalid_state` for a row that never waited.

Receipts are free text supplied by the adapter (e.g. `telegram:chat:ids`,
`file:<sha256>`). A receipt reference cited as work evidence counts at most as
*attempted* unless it is corroborated (M22).

## 5. Human identities

`<home>/humans.json` (v1) configures who is human in that home instead of
provider prefixes or a literal name in the code:

```json
{"version": 1, "default_human": "alex",
 "senders": ["alex"], "channel_prefixes": ["mail:"], "secretary_prefixes": [],
 "operators": {"senders": ["ops-desk"], "source_prefixes": ["operator-"]},
 "limit_bypass": {"senders": ["alex"], "channel_prefixes": ["mail:"], "require_auth": true}}
```

**Adding a second human.** List them in `senders`, and also give them a profile in
the company roster whose ID, name or alias is that sender ID. The docket counts
every sender ID the roster doesn't know (`telegram:42`, say) as one more address of
`default_human`, so without a profile the second person's open questions and needs
also show up in the default human's list.

A home without `humans.json` has no humans. Operators map to secretary, never
human. The daily-limit bypass needs an authenticated event from a listed sender
on a listed channel, and the sender must also be allowed by the worker's
runtime settings. While the limit holds, every pending event is checked (not
only the oldest 50), so held peer traffic never hides an admissible message;
one session takes at most the 50 oldest admissible ones (issue #6).
`python3 -m synthetics --home HOME doctor` validates the
file. It exits `0` when it found no `error`-level finding, even if it printed
warnings such as `outbox_stuck`, and `1` when there is at least one error
(`--json` prints the findings with their `level`); `doctor --compare-legacy FILE` checks that a migrated home behaves as the
legacy configuration did.
A human, secretary, operator or limit-bypass prefix that matches `relay:` sources (for
example `relay:`, `relay:acme` or `rel`) is the error `relay_prefix_as_human`
(relay R3): messages from a remote relay are colleague text, never a human's
words, an operator's relay or a limit bypass.

Stuck delivery (M27). A channel record's routes say which addresses it may
deliver, but a relay that moves messages between homes keeps its own route
file. `doctor --relay-routes FILE [--relay-channel fieldpost]` compares the two
for this home: `route_without_relay` (the channel routes an address the relay
never carries from this home, so messages stay pending) and
`relay_without_channel_route` (the relay carries it but the channel would
answer `not_routed`). Relay R5 (#194): each (sender, recipient) pair is carried by
exactly one channel. Same-host pairs stay with Fieldpost; remote pairs go to the
channel record named by `--remote-channel` (default `relay`, the relay-client).
Delivery state is kept per channel, so an address that both records route can
be claimed and delivered twice. With `--relay-routes`, doctor resolves both
records' routes through the file's aliases and reports
`route_double_carried` (error: both records list the same literal address and
the file carries this home to it, so both would deliver; claims match the
message's `to` literally, as `routed_by` does), `route_on_both_channels`
(warning: both records route the recipient, under any alias, but only the
remote channel carries it today; no `route_without_relay` for it) and
`remote_route_is_local` (warning: the remote channel routes a recipient the
file carries on this host, while the local record does not route it or routes
it only under another alias, so each message still goes out once; it replaces
`relay_without_channel_route` for it, and is reported even when the local
record is missing). A pair routed by
neither is still `route_without_relay`, `relay_without_channel_route` or
`outbox_unroutable`. A home without the remote channel record gets no new
finding. Every doctor run also warns `outbox_stuck` for this
home's messages still pending or uncertain after 10 minutes (younger than 48
hours), and `outbox_unroutable` when no channel routes their address (at any
age, #157). It warns `outbox_stalled` when a routed channel has not picked a
message up within the runtime key `stuck_flag_hours` (operator-set, never
self-service; default 24 h, the same for every channel). The employee's own
snapshot shows the same list as `outbox_stuck`, with `problems` counted over
every message at any age. Nothing is resent or changed by these flags.
Runtime-request outcome notices (applied, failed, reverted) are not queued
to an address that no channel record in the home routes, for example a request
filed `--by operator`; the request record already holds the outcome, and an
audit row `runtime.notice_unroutable` notes the skip. A home with no channel
records keeps queuing them as before.

An employee's own `message_send` or `question_ask` to such an address is still
queued, never refused. When the home has channel records, the tool result adds
`routed_by` (the channel IDs whose routes carry `to`) and, when that list is
empty, a `warning`; nothing extra is stored. `doctor` warns
`limit_notify_unroutable` when the runtime's `limit_notify` is routed by none of
the home's channels.

## 6. Installing workers and adapters

```sh
python3 -m synthetics --home HOME worker install --runtime-config --limit-notify ops-desk
python3 -m synthetics adapter install --label com.synthetics.adapter.mail -- /abs/python3 -m synthetics postern run --config /abs/postern.json
```

`worker install` writes a launch agent `com.synthetics.worker.<16 hex>`
(`--label` overrides) to `~/Library/LaunchAgents` (`--launch-agents-dir`
overrides) and starts it unless `--no-start`. The agent runs
`python3 -m synthetics --home HOME serve` with the given `--claude`, `--model`
(default `claude-opus-5-5`), `--budget` (per session, default 100), `--timeout`
(default 600 s), `--poll` (default 2 s) and `--daily-limit` (default 75). Its logs
go to `HOME/services/`. With `--runtime-config` the worker reads
`HOME/runtime.json` at each start. A missing file is seeded from these arguments,
and `--allow-model` / `--allow-claude` bound what the employee may later request
for itself. `worker start|stop|restart|remove [--label L]` control it. `stop`
also unloads it from launchd, so the worker stays stopped until `worker start` or
the next login; `start` loads it again from its installed file, and `restart`
only works while it's loaded. `adapter start|stop|restart` work the same way. As with
every command, `--home` goes **before** `worker` and `--label` after the
subcommand, e.g. `python3 -m synthetics --home "$H" worker remove --label
com.synthetics.worker.<16 hex>` (without `--label` the default label of that
home's identity is used). `remove`
boots it out and deletes the plist; `remove --never-loaded` deletes a plist that
was written with `--no-start`.

**What the plist captures (both `worker install` and `adapter install`).** The
plist does not inherit your shell. At install time it records:
- `HOME`, `USER`, `LOGNAME` and `TMPDIR` of the installing user, as the
  installing process sees them;
- `PATH` = `$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`;
- `PYTHONPATH` and `WorkingDirectory` = the Synthetics checkout the installing
  command was imported from;
- for a worker, `ProgramArguments[0]` = the installing interpreter
  (`sys.executable`, absolute), so the worker runs on the Python you installed with.
  An adapter runs exactly the argv you give after `--`.
The worker therefore uses the claude login of that `HOME`. If `HOME` was a
scratch directory when you installed, reinstall from a normal shell. An adapter's
`~` paths, such as `key_file` in `postern.json`, expand to that same `HOME`. For a quick foreground test, run
`python3 -m synthetics --home HOME serve --claude … --model …` in a terminal
instead.

A worker needs no adapter. When a worker stops after repeated failures it
queues an ordinary outbox message to `limit_notify`; whichever channel routes
that address delivers it. If the outbox write itself fails, the worker logs to
stderr and exits; there is no direct network fallback.

### 6.1 Contract self-test (`channel selftest`, Distribution D2b)

`synthetics channel selftest --key-file K [--json]` is an owner command, refused inside a session. It checks a
key file and this install's CLI with one inbound line and one pending/claim/ack round trip on a scratch home. It
never uses a real home or message. `doctor --ready` runs it as the handshake for a bring-your-own adapter
([setup.md](setup.md)).

## 7. Security

- Anyone holding a channel key can speak as that channel within its source
  prefixes and routes. Keep key files 0600 and inbox directories not
  group/world-writable (Postern refuses to start otherwise).
- Enforcement is at the API level, not the OS level: processes running as the
  same OS user can read Synthetics state directly (MG-09).
- Unauthenticated input (no `auth` stamp) never wakes work, answers a
  verified-only check, or bypasses the daily limit.

### Explicit event replies

`channel event-reply --event ID [--index N] [--cursor MESSAGE_ID] [--offset N]` is a keyed operator-only read.
It refuses employee sessions, invalid keys and events not authenticated by this channel. It returns
only outgoing messages with both `in_reply_to` equal to the event ID and `to` equal to that event's
sender. It does not infer correlation from threads, work or questions. Results are newest first:
`count` is the number of matching messages, `index` selects one (zero based), and `offset` selects
up to 4096 Unicode code points of its body. `reply.length` gives the full code-point length, so a
caller can retrieve the rest and older replies. Use the returned reply ID as `cursor` for stable
continuation; `newer` and `older` IDs navigate adjacent matching replies. A cursor is resolved only
within the authenticated event and recipient scope. Invalid cursors, indexes and offsets beyond the
body return a null reply. Indexes alone may shift when another reply arrives.
This read does not route, claim, acknowledge,
or deliver anything; the response is not evidence of delivery or work completion. Do not publish
its private body through a shared status export.

### Opt-in direct history (feature `chat-history`)

`channel chat-history --human NAME --key-file FILE` returns one v1 object
with employee ID (`employee`), name, human, route (configured or unavailable),
newest-first threads, and messages keyed by opaque thread ID (newest first).
The adapter pages these fresh projections, not raw records. No claim or ack.
The operator must place a private `desk-chat.json` in the employee home:

    {"employee":"employee-…","human":"alice","reader":"answer-desk",
     "connectors":{"answer-desk":"Desk","mail":"Mail"}}

Pin the actual employee ID, default human, and registered reader channel.
Connectors maps trusted channel IDs to public display labels. Enable only
connectors that can attest direct conversations via inbound.direct_chat.
Removing an entry hides its incoming messages; removing the file disables
history. Changing the reader key changes opaque handles. Prior unmarked
incoming records stay hidden. Addressing must be personal: enable only if
the default human's address is never a shared alias. Ordinary employee
messages addressed solely to this human appear as Outbox (a destination
route need not exist); images are placeholders. Omit held, dropped,
cancelled and claim-pending messages. Questions stay in the inbox.

History and each Answer Desk GET /api/v1/chat/employees row include
`processing` (absent on older engines). Null means idle for this audience.
Otherwise `state` is `running` with UTC ISO 8601 `started_at`, or `queued`
with null `started_at`. The opaque `message_id` identifies the newest visible
human input captured by the active run, preferring that batch over later
arrivals. Otherwise show the newest visible unprocessed input not yet
captured. Failed attempts clear until retry. This reports work on a direct
message, not keystrokes or a promise of a reply.

### Opt-in direct compose (feature `chat-send`)

Set `"compose":true` in the same policy, list the reader under connectors
and authorize its source prefix for `lookout:chat`. History reports compose
as a boolean. `channel chat-send --human NAME --key-file FILE` takes exactly
one v1 JSON line on stdin: employee ID as employee, opaque thread or null,
text (nonblank, no NUL, at most 8192 UTF-8 bytes), and request_id (UUID).
Returns one v1 object with thread, id and receipt accepted (stored, not read).
Recheck history permission on retries. Repeat the exact UUID, thread and
text after an uncertain write; a changed payload conflicts. Desk human rows
include request_id for reconciliation. An explicit reply uses the oldest
visible thread anchor. This never answers a question or approval.

### Client delivery (feature `chat-display`)

With the same reader, owner and compose authorization, submit one v1 line
with employee and opaque message id to
`channel chat-display --human NAME --key-file FILE`. Only submit after
actual display of a row advertising `display_ack:true`. No generic route
is required or created. The engine reprojects under transaction: explicit
thread of an earlier visible Desk-created root only, employee text to
that owner, no outstanding claims or uncertain outcomes. Neither a thread
prefix alone nor in_reply_to alone suffices. Questions and images excluded.

Pending becomes delivered (audited under the reader); this final message
outcome prevents subsequent adapter claims on the reply. Already delivered
is idempotent. Returns v1 id and receipt "delivered"; unknown_message for
ineligible or hidden rows. Never infer human read or a decision.
