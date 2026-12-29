# A continuing employee: first implementation

## Product premise

Synthetics creates a digital employee that enters an organization under its own
identity. Its statements and actions are its own contributions, rather than an
attempt to impersonate an existing employee. The larger goal includes its own
organizational account, access groups, communication accounts, working environment,
and ability to do the work of an online remote colleague.

The first role is a Noteling maintainer. The employee starts as a new hire: it needs
knowledge transfer, should investigate what it can discover, and should ask focused
questions for intentions, history, or decisions it cannot establish independently.
The expectation is that onboarding accumulates and changes later behavior.

The employee acts on its own from then on: it follows work, encounters signals,
chooses useful next steps, asks questions, and resumes. It must remember itself,
colleagues, company language, shared experiences, relationships, and obligations
beyond the boundaries of one project.

## Implemented structure

```text
manual feed / future adapters          clock / unfinished work
               |                              |
               +----------> durable inbox <---+
                                  |
                             work engine
                                  |
                    fresh Claude work session
                     /                      \
            local work tools        Synthetics MCP tools
                     |                      |
                 artifacts         memory / work / questions
                                            |
                                         outbox
```

The durable store uses SQLite transactions, WAL, and FULL synchronous mode. Identity,
entities, memories, work, questions, messages, reminders, runs, events, operation keys,
and audit records live in one employee home. Workspace artifacts remain ordinary
files. There is one active worker per home, enforced by a kernel file lock.

The engine reconciles timers, chooses whether there is work, captures an input batch,
and starts a bounded reasoning session. Claude handles the local reasoning/tool loop.
Synthetics exposes employee-specific operations over stdio MCP. No separate planner,
supervisor swarm, event bus, or speculative knowledge service is introduced.

One identity can ultimately support concurrent investigations and real-time
interaction. This increment serializes work sessions and lets the model choose among
open assignments. Higher priority and older updates sort first. There is no hard
fairness guarantee yet.

## Durable boundaries

- [Managed credentials](secrets.md) live in a host-owned store. Memory can hold a
  reference and the purpose of a credential. At use time the trusted adapter needs a
  matching direct or role grant for that employee home and purpose. Rotation changes
  the value independently of memory, and a restored home requires a new grant.

- The employee ID survives model replacement, compaction, or restart. Name, role, and
  purpose are provisioned. Its developing self-understanding lives in sourced memory.
  Updating provisioned identity/role through an organizational workflow remains future work.
- Entity IDs provide stable references to self, people, projects, organizations, and
  concepts. Memories describe their properties and relationships, with evidence and
  explicit fact/belief/preference/procedure distinctions. A claim that something is
  absent cites the recorded search (query and scope) or is kept as a belief; the M16
  evaluation found an unsupported absence claim stored as fact and forwarded onward.
- Current memory and original experience remain separate. Superseded entries stay
  available; processed incoming events remain searchable. Snapshot limits do not
  delete old memory. Self memory is included separately so new project activity does
  not crowd it out entirely.
- A work snapshot shows the newest 60 active memories in full. Older active memories
  appear in `memory_index` ({id, subject, predicate, kind, date, gist}), newest first,
  capped at 300 entries / 24 KB with `memory_index_truncated`. `memory_search` returns
  memories containing every query word first, then fills to its limit with any-word
  matches ranked by rarity (`match: "all"` restores the strict search). A query equal
  to a memory ID, or a 15+ character prefix, returns that memory first (M24).
- Work persists independently of model output and conversation history. A model turn
  ending only acknowledges that session's captured inputs. It never implicitly marks
  an assignment done.
- Asking a work-linked question atomically queues the message, records the question,
  and makes that work wait. A correlated answer atomically records the evidence and
  wakes the matching work. Terminal work is not revived by a late answer.
  A separate `waiting_question_id` preserves the dependency when the employee edits
  its human-readable waiting label. A session cannot put work back to sleep over an
  answer that arrived outside its captured input batch; the next session handles it.
- A work may wait on several open questions (`waiting_question_ids`; `waiting_question_id`
  is the newest). Re-asking the same canonical recipient (`to_id` when routed, else `to`)
  replaces that link; the older question stays open. Any linked answer wakes the work and
  records `woken_by_answer {question, event, at, remaining_open, prior_waiting_for,
  prior_wake_at}`; a work reference never wakes work that still has linked questions.
  `question_close` lets the asker close its own open question: with a received message
  from someone other than the recipient it becomes `answered_by_proxy` (auth kept as
  received, marked secondhand, never verified evidence, never the recipient's own words)
  and wakes linked work; without one it becomes `withdrawn`, never wakes work, and reports
  `work_unlinked` for waiting work left with no linked question. A later correlated reply
  to a closed question is delivered as an ordinary message. #182: closing a question
  (withdrawn, answered, by proxy, click expiry) cancels its still-undelivered outbox
  message in the same transaction and reports `outbox {message_id, outcome, channels}`
  (docs/channel-contract.md §3, "Closed question"); no follow-up is sent by itself.
  `question_resolve` with the
  already recorded answer returns `already: true`.
- Docket P1a: one open question may block several works of the asking home (a shared
  blocker, e.g. one checkout decision blocking R03, R04 and onboarding). `work_put` links
  an open question asked for another work (it keeps its origin `work_id`; answered
  questions are still refused), and `question_ask(work_ids=[...])` links several works at
  ask time (`work_id` defaults to the first; CLI `send --question --also-work W`). One
  answer wakes every linked work. `work_get` shows `shared_with` {question: [other
  waiting works]} when a linked question is shared; a withdraw reports `unlinked_from` (every work it was removed from)
  besides `work_unlinked` (those left with no linked question).
- `synthetics docket [--person P] [--format text|json]` and the read-only MCP tool
  `docket(person?)` list this home's own open questions to one person (default
  `default_human`; matched by ID, roster name and aliases, and for the default human the
  humans.json senders, except one the company roster knows as somebody else; so a second
  human must be in the roster), oldest first. Each item has the first line of the question (60
  chars), asked time and age, the delivery ack time and age when one exists, otherwise
  `ack: "not acked (route ...)"` with the age taken from the ask (never dropped), outbox
  `stuck`, and the waiting works it blocks; `text` is a paste-ready block. Home-local: it
  never reads another home or private views. JSON fields (v1) are stable: add, never rename.
- Needs from a human (`synthetics/needs.py`): `need_open` records what only a person can give, with a kind (`decide`,
  `approve`, `do`, `access`, `information`), a title, a recommendation, what the answer changes and when it is done,
  and asks it as an ordinary question in the same transaction (`need_id` on the question). An answer closes the
  question and wakes the work, never the need: the employee closes it with evidence (`need_close`) or sends it again
  (`need_ask_again`). Colleagues' questions a need carries (`relays`) hear `with-manager` after an answer, move to the
  next question when it is asked again, and hear `answered-pending-relay` only when the need is met. Closing it after a
  reply, met or withdrawn, makes the relay owed from that moment. `with_human` and `to_check` are read from the
  newest question, never stored. Withdrawing a need
  withdraws its open question; a work left with nothing to wait for becomes ready. `docket` items carry `need`, and
  `needs_to_check` lists the answered ones apart from what waits on the person; the shared status gets only a need's
  ID, kind, title, opening time and number of asks. The snapshot has `needs` while one is open. The table is created
  with the first need, so a home without one is unchanged. In a home that has one, an engine older than this ignores
  it, with these limits: its `extract` (also with `--move`) refuses the unknown table; its `verify` and `recreate`
  accept an archive with needs, and that engine then can't extract the restored home; its `question_close` can
  withdraw a need's question; it tells a carried question's asker "answered" on any reply; and its plain question to
  the same person takes the need's link off the work. CLI: `synthetics need open|again|close|list`.
- What a session may wait on: through the tools, a `work_put` that makes a work wait, or changes its `waiting_for` or
  `wake_at`, needs something that ends the wait: an open linked question or need, a running job, a pending reminder or
  a future `wake_at`. Text alone and an answered need are refused. A note, evidence or priority on an older wait
  without one is saved with a `warning`. `question_ask` to a human is refused and names `need_open`'s fields; an idea
  that blocks no work (`[suggest] `) and the repeat of a question already sent stay allowed. The engine's own approval
  questions, routines and the owner's command line are not held to this. `synthetics doctor` counts, under `waits`,
  works nothing will end, works only a clock ends, and answered needs nobody settled.
- Docket P1b (relays and hops): `question_ask(relays=[...])` and `question_relays(question_id, add)` link
  questions this home received (the `question-id:` header of an authenticated message, or of a Fieldpost
  event with auth null, stored as `link_auth` null) to the question that carries them onward. In the same
  transaction the store queues one structured `kind: hop` outbox row per carried question to its asker:
  `with-person` on ask/link, `answered-pending-relay` when the onward question is answered (or answered by
  proxy), `with-manager` when withdrawn. Fieldpost delivers a hop only for a question it correlated from
  that asker to this sender, into the adapter-only `Store.question_hop` (sender must be the question's
  recipient and the question open, else `hop_rejected` and no change; idempotent per via+hop; older
  notices ignored). A hop never wakes, answers or changes status. The asker's questions show `hop`,
  `hop_person`, `hop_since`, `hop_via`, `hop_history`; the docket shows `now: with-david since …`, what each
  question `carries`, and `relay_owed` (answered onward questions whose carried questions have had no reply
  from me since), which is also in the snapshot; doctor warns `relay_owed` after 4 h. A relay is passed on by a
  message to the asker with `in_reply_to` = their question ID. When it won't be (the asker closed their question,
  or it was answered another way), the carrier settles the link: `question_relays(question_id, settle=[...],
  reason)` (reason required, at most 300 characters; only links already on that question). The link stays on the
  question marked `settled {at, reason, by_run}`, `relay_owed` and doctor skip it, nothing is sent, and the store
  audits `question.relays_settled` (relay-answer G1). The asker gets no later notices either: when a link is
  settled while the question is still open, the asker's side keeps showing the last hop it got (such as
  `with-person`), also after the person answers. Published works add
  `blocked_by` lines `"<question ID> <hop>"` to their backlog row (ID and hop only; queued / with-<to> when
  no notice has arrived); the project log refuses any other shape.
- Project memory (M21) is a per-project append-only log under `.synthetics/projects/<project>/`
  (`memory.sqlite3`, exported to `log.jsonl` after each write, one process at a time). When a redaction or
  `project export P --rebuild` can't rewrite that file, it says so, and the next write tries again. Current intents,
  lessons and their history are a deterministic fold of it. `view.md` next to it is a generated read-only Markdown view (standing direction,
  lessons by status, history, open Board backlog), rewritten after each write; a failed rewrite never fails the
  write. `synthetics project view P [--as-of N] [--out F | --write]` renders it; a session needs read access.
  Corrections go through the log, never into the view.
  Storage P1: `ProjectStore` keeps every rule (validation, fold, grants, asks, redaction, export) and stores rows
  through a `ProjectBackend` (`synthetics/projectstore/`); single box is `SqliteProjectBackend`, the same file
  and schema as before. Engine code opens, lists and probes projects only through `capture.open_project`,
  `project_names` and `project_exists` (a test refuses `ProjectStore(` or `project_path(` elsewhere), so a
  later company mode can return a remote project there.
  Storage P2: `PostgresProjectBackend` (`projectstore/postgres.py`, psycopg imported only there) keeps a tenant's
  projects in the schema `projects` of the relay's database, with the relay's roles. `relay_owner` migrates and
  does the operator actions (grant, revoke, redaction). `relay_app` may add entries, sources, keys and audit
  rows but has no DELETE anywhere and no UPDATE on the log, so its login cannot rewrite history. After migration 3
  (#255, storage P5c) its rights, table by table: `projects` SELECT and UPDATE of `head_seq` and `state` only (the
  row lock needs a column UPDATE; no INSERT, so only the owner makes a project; no `redact_gen`); `entries` SELECT,
  INSERT except an `operator:*` author (migration 2); `source_bytes`, `keys` SELECT, INSERT; `audit` SELECT, INSERT
  of an `append` row only; `meta` SELECT only (every meta write, like the grants flag, is the owner's); `grants`
  SELECT; `runs_live` SELECT, INSERT, UPDATE (leases). Every table
  has Row Level Security on `relay.tenant`, FORCEd so it binds the owner's operator actions too. A write locks
  the project's row (`SELECT ... FOR UPDATE`), which also holds `head_seq`, `redact_gen` and the materialised
  fold. The run fence reads `runs_live` (lease writing is P3); an unknown, ended or expired run refuses the
  append, judged by the database's `now()`. Opening refuses unmigrated, newer or changed migrations. Nothing selects this backend yet (company
  mode is P3); its tests need `SYNTHETICS_TEST_PG_BIN` and skip without it.
  Storage P3a: a home with `company.json` (0600: `server`, `tenant`, `token_file`, the token file 0600 too) is in
  company mode. `capture.open_project`, `project_names` and `project_exists` then ask the relay
  (`remoteproject.RemoteProject`, one HTTPS call per method, http only to localhost, urllib's certificate
  checks); nothing falls back to local project files, even when the server is down or the file is unsafe
  (`project_unreachable`, `company_config`). The server side is `projectservice.dispatch`, which the relay's
  `/v1/project` and `/v1/runs` routes call with the tenant and employee from the token: the author is always
  the token's employee (`author_mismatch`), operator appends are refused (`operator_only`), grants are checked
  there only, and a fenced append needs the caller's own live run in `runs_live`. `runlease` registers the
  session run before the brain runs (engine and floor), renews it every 40 s (lease 120 s on the database clock)
  and ends it in the same finally; an end that can't be delivered is kept as `company-pending/end-<run>.json`
  and retried at the next session start. None of this ever fails a session; without `company.json` no lease
  thread starts and nothing touches the network. No server entry cache: on a 30k-entry log an append costs
  ~0.5 s, almost all of it the fold and validation, so caching the read saved under 10%. In company mode the snapshot's project lines degrade (`project_unavailable`)
  rather than block, and operator actions (grant, redaction, export, import, capture and bindings, which append
  as operator) are the owner's on the relay until P4.
  Storage P4a: `GET /v1/project` also returns each readable project's `heads` {head_seq, redact_gen, last_at};
  the entries page carries source bytes; the capture drain appends with `ingest: true` (only this home's
  `source` items, author `ingest:<source>`). The server stamps `capture.via` with the token's employee on every
  source a token appends, plain or ingest, overwriting any client value. The fold judges such a source on via:
  role `other` (the claimed role stays as `claimed_role`), ceiling `observed`, so an intent can't cite it
  (`not_human_source`) and Lookout shows the claim with its via. In company mode only the owner's own appends on
  the relay can be human sources. `via` and the origin stay in the body when the bytes are redacted. Each host
  keeps a read-only mirror (`projectmirror`, `<root>/projects/<p>/mirror.sqlite3` -> log.jsonl/view.md), drained
  every 30 s from the engine, which the snapshot falls back to (`projects_stale_since`) when the server can't be
  reached; tools never fall back. A home's reader marker goes when the project leaves its list (or its token is
  refused); the owner's `project mirror-drain` also drops markers of retired or removed employees. `project bind`
  is refused in company mode before anything is written.
  Storage P4b1: in company mode the company log (people, delegations, policies) is the tenant's reserved project
  `company` on the server (`/v1/company`, `/v1/company/state|entries|append`, `roster.CompanyStore` rules). Every
  token of the tenant reads it; a token writes only as a session (its own employee, a run it holds in
  `runs_live`, the company write grant). The owner writes it with the relay CLI (`company append`), never from a
  host (`operator_only`). Hosts read it from a mirror the drain keeps (`<root>/company/mirror.sqlite3`, people
  files rendered from it), so `roster.company_state_for_home` carries `mirror` {synced_at, head_seq, stale}; stale
  means never synced or not synced for 120 s. `authority.require` puts that marker in its audit rows and its
  refusal text. Rules that read a host can't run on a server: a root is verified on the host holding its sources
  (`authority delegate ... --export FILE` writes it with `verified_on`; the relay's `company append-root FILE`
  appends it). `verified_on` is the owner's assertion, and the server does not re-verify it. A session's
  `worker.defaults` policy is refused, and so is the owner_setup preset (a company has no single owner host). A
  preset root in a company-mode fold is inert. Hire and retire are refused (`company_unsupported`):
  people are the owner's. Storage P4b2: a warranted local write re-checks its chain on the server
  (`/v1/company/recheck`) in the local transaction and audits the server's head seq (`company_seq`); a session's
  delegated grant, revoke or redaction is refused on the host (`company_owner_only`, with the owner's relay command),
  because the relay's app login never changes access. A host whose own `company/memory.sqlite3` holds entries is refused
  company mode (`company_unmigrated`, naming the push commands), so no home silently reads an empty roster; a fresh
  company with no local entries is fine. Storage P4d: the owner carries that log to the server in three steps
  (`roster company push --out`, the relay's `company import`, `roster company push --confirm`, which renames the
  local file aside once every home on the root has company.json; after that a home without one refuses,
  `company_pushed`, storage P4e; docs/authority.md).
  Storage P4c (trust): the owner may vouch for an employee in one project (a `vouch` entry in the company log,
  written only by the owner's relay CLI: `company vouch P X`, `company unvouch P X`, `company vouches`). At most
  one vouch per pair is active, and the reserved `company` project and unknown projects are refused. While it is
  active, the server stamps `capture.vouched_by` = the vouch's id on each capture that employee's drain sends
  (`ingest`) in that project, when it claims role `human` and its `origin.auth` is non-null. Any client value is
  dropped, and a plain token append is never stamped. The fold makes such a source `human`, with ceiling
  `verified` (it keeps `via`). Lookout, the digest and the view label it "vouched by owner grant <id>", so it is
  never taken for a local human. A `vouched_by` without the server's `via` is ignored, and a local append
  carrying one is refused (`server_stamp`). The stamp is permanent: an unvouch only stops future stamps, and
  `redact` is the remedy for sources already stamped. The owner vouches for the home's channel authentication,
  so vouch only for employees whose channels you trust. relay_app, the login of relay copies, can't insert an
  owner-authored (`operator:*`) entry (projects migration 2), so a vouch, its retract, or a root comes only from
  the owner login. The fold also ignores a vouch or retract of one that the owner didn't write. A stolen relay_app
  login can still write `vouched_by` on a source, because the server itself stamps as relay_app; protect it like
  the server.
  `project_memory_get` includes a lesson's `applies_when`, `uncertainty` and stored evidence alongside its
  statement. A bounded result may omit evidence notes before dropping references: `evidence_truncated`
  flags either omission, and `evidence_count` retains the full stored count. An empty shortened list is
  therefore distinguishable from a lesson with no evidence. Read trimming never changes the source log.
  Only `project grant`, `project import` and `project bind` create a project; `project grants`, `export`, `view`
  and `redact` on an unknown project refuse ("No project P") and leave nothing behind (backlog 51).
  Whichever process appends last re-materialises the fold into the `state` table, stamped with a hash of the
  fold code it has loaded (`projectlog.py`; `roster.py` too for the company log). A read whose stamp differs
  re-folds in memory, so a stale process can't make others serve its old fold. It still writes and serves its
  own old fold until it restarts. After merging a fold change (`projectlog.py`, `roster.py`), restart every
  long-lived process that imports `synthetics`: the workers, the Fieldpost relay, the Telegram adapter,
  Fieldstone and Lookout.
- Message project tags (M21; VIS G3 delta): `message_send`/`question_ask(project=P)` tags a message for P when
  the sender holds a write grant on P (otherwise refused). With `project` omitted and `work_id` the sender's own
  work published to P, the message is tagged P with `project_by: "work"`; the recipient's `project_ref` shows
  `by: "work"` and checks the sender's write grant as for `by: "sender"`. An explicit `project` wins; `project=""`
  opts out; `recipient_work_id` is never used. The default never refuses a send: unpublished work tags nothing,
  and when P does not exist or the sender cannot write P the message goes untagged and the tool result's
  `project_default` (not stored) says `applied: false` with `reason` `unknown-project` or `no-write-grant`.
- Routines (RTN P1, `docs/routines.md`): a routine is an ordinary work record with a store-written `routine` tag
  (`hourly-check`, `team-review`; `dream` in P2), seeded idempotently by the owner-only `routine seed`. The clock
  fires it like any waiting work; every snapshot's `routines_due` lists routines fired, quarantined or due within
  15 min with a ready-made `rearm_wake_at` (anchor + k·every, no drift) and the kind's guidance
  (`prompts/routines.md`). The only proof of review is MCP `routine_rearm`, which stores the review and re-arms in
  one transaction; `work_put` cannot change a routine's status or wake_at, and recent activity never suppresses a
  due routine. A captured routine still ready at run end (finished, failed or interrupted, excluding yields, provider refusals and
  timeouts with verified tool use) is quarantined: out of
  `runnable_work`, a permanent failure entry, flagged in doctor and on Lookout. No scheduler.
- Lookout (VIS P1, `docs/lookout.md`): `synthetics web` serves a read-only page on 127.0.0.1 from shared records
  only: project and company `log.jsonl`, launchd, `runtime.state.json`, the pid in `worker.lock`, and one engine-written
  export per home, `<home>/shared/status.json` (session state, work titles and waiting_for, Docket, run id/status/cost;
  never descriptions, notes, memories, views, summaries or bodies). It never opens a SQLite database.
- Completion evidence refs are an own-home ID, an absolute file path, `receipt:` or
  `https://`. As a last fallback, a ref with none of those prefixes that names an existing
  file relative to the home's workspace (never the process cwd; `../` and symlinks resolved
  first) is stored as the absolute resolved path and echoed in `resolved`; the `runs/`
  transcript refusal applies to the resolved path. A relative file named like an ID
  (`work-notes.md`) takes the ID branch, so cite it by absolute path. When a ref is capped
  below the requested level, the error says what to cite instead.
- Administrative CLI actions are authorized by recorded delegations, not by a blanket
  session refusal (M28, `docs/authority.md`): the actor is the caller's own home plus its
  running run, a root delegation cites an authenticated human message and is written by
  the owner, children only narrow it, and every delegated write re-checks run and chain
  inside the target transaction and leaves a receipt. Credential items stay refused.
- The employee can work on another ready assignment while one is waiting. Follow-ups
  can have explicit reminders. There is no ambient model loop when there is no work.
- Reminders (#124): `reminder_list` pages this home's pending reminders, due but unfired ones included, soonest
  first; the snapshot's `reminders` line ({pending, next_at}, left out at zero) counts the same set.
  `reminder_cancel(reminder_id, reason)` keeps the record and adds `cancelled_at`, `cancel_reason` and
  `cancelled_by_run`. It never changes linked work; `work_without_wake` in its result (computed, not stored) names
  a waiting work left with no wake_at, linked open question or other pending reminder. That is a fact, not a fault:
  an authenticated work reference can still wake it. A repeat returns the stored record with `already: true`; a fired
  reminder is refused; `reminder_set` refuses a cancelled reminder's key. Cancelling and firing are both
  `BEGIN IMMEDIATE` transactions, so a reminder is fired or cancelled, never both. A cancelled record also has
  `fired_at: "cancelled"`, which is deliberately not a time: an older `due_events` knows no `cancelled_at` and fires
  every due record whose `fired_at` is null. It meets such records after a rollback, and between a merge and a
  worker's restart, because each session starts the MCP server from the code on disk. Read `cancelled_at`, not
  `fired_at`, to tell a cancelled reminder from a fired one.

## Interruption and recovery

A successful run acknowledges only input IDs captured when it began. New messages
arriving during a long session remain pending. Failed or interrupted runs retain
their inputs and already-recorded tool effects. On restart the worker marks unfinished
runs interrupted and shows that history to the next session for reconciliation.

Every model-originated MCP mutation is bound to its run. Its write transaction checks
that the run is still active. An orphan model process cannot mutate durable employee
state after recovery revokes that run. The host terminates the model's process group
on timeout, Ctrl-C, or SIGTERM, including MCP/tool descendants.

An abrupt SIGKILL can leave raw shell children running. State fencing cannot revoke
their filesystem/network access. A model reporting successful work is also not proof
of a verified outcome. These are explicit execution-platform gaps, not properties
SQLite can solve. See platform-assumptions.md.

Messages, questions, reminders, and optional memory/work creation keys support retry
reconciliation. A repeated key with identical content returns the original record;
conflicting reuse is rejected. This does not guarantee exactly-once arbitrary external
effects, nor prevent a model from inventing a different key for the same intention.

## Lessons applied from the reference projects

Noteling contributes clear execution ownership, cleanup before completion, immutable
capability selection, deterministic job findings, attention judgment, source-backed
matters, and inspectable experience logs. Its task history is session-only; its log
may drop a failed write to keep a job running. Employee commitments need transactional
persistence instead.

Stand contributes a distinction between facts to know and points to say; promises
owed; different context and latency needs for lookup, preparation, memory, and watch;
and the importance of tracking actual audience experience instead of generated intent.
Its "continue" failure showed why new language must be able to revise the component
that owns ongoing work. Its stale watch checks showed why late decisions need context
validation. Its CLI lifetime is a meeting, while this employee must persist across them.

We keep the useful boundaries and avoid copying either application's feature-specific
lifecycle into Synthetics. There is no link-time or runtime dependency on those checkouts.

## Useful increments after this one

The engine supports independent employee homes, each with its own identity, memory,
worker, and work. Rowan maintains Noteling; Vesper now maintains Synthetics itself and
its internal tools. Communication is still through the local channel and explicit
operator delivery. Merely introducing another employee does not share their memories.

Operator-provisioned filesystem grants describe assigned read/write roots and purposes.
They are durable, audited, and visible in employee context. Provisioning and revocation
are not model MCP operations. Claude receives active existing roots for directory
access, but enforcement still relies on host privileges and the employee's instructions.
The new maintainer's remit and working-copy arrangement are in maintainer.md.

The next evaluation is actual onboarding and a concrete maintenance assignment in an
assigned working copy, followed by another assignment that tests retained learning.
The product can then add authenticated message adapters, delivered/read states,
organizational provisioning, stronger execution isolation, richer retrieval, and
responsive coordination of simultaneous activity as the work requires them.

Meetings and desktop interaction will connect to the same employee state. Their timing
and concurrency need separate care; a normalized event is useful for durable meaning
but is not a replacement for a low-latency audio path. No POC is needed merely because
the overall ambition is large. Experiments should answer a concrete question that
changes an implementation decision.

## Budgeted MCP context and outbox reads

The MCP-only `employee_context`, `outbox_list` and `reminder_list` results are JSON envelopes,
not the raw Store/CLI return values. `max_bytes` is 1024–32000 UTF-8 bytes
(default 32000), including continuation and yield metadata. `entries` batches
complete `{key, value}` records. When one record cannot fit, `key`, `encoding:
"json"`, `offset`, `length`, and `chunk` describe its serialized JSON; offsets
and lengths count Unicode code points in the decoded chunk strings. Join
successive chunks and JSON-decode to recover the value. Follow `next_cursor`
until null, passing only `cursor` and optionally `max_bytes`. Changes to the
selected source invalidate continuation; start again rather than mixing states.
For context, `as_of` is the UTC read clock pinned across the continuation;
time-derived display values use that clock, while source changes still
invalidate the cursor. A fresh read uses the current clock. `sections`
advertises the selectable top-level keys; for example,
`employee_context {"section":"work"}` reads just work. For outbox,
`outbox_list {"id":"message-..."}` selects an own message even outside the
newest window; `older_before` can be passed as `before` to retrieve an older
window. An outbox window is anchored against new arrivals, while changes or
removal of selected records invalidate its continuation. `reminder_list` has
neither selectors nor a window: `total` is every pending reminder, and any change
to that set refuses its cursor. Results never alter the raw state.

## Bounded board reads

`board_read` without `thread` or `since` returns posts (~8 KB, as before) and the
project's published backlog, at most 32000 serialized UTF-8 bytes in all, the
meeting notice included (#64; a margin, as for the search tools). **It returns
open rows only** (ready, waiting), in the order priority, owner, work ID. Before
#64 it returned every row ever published, closed ones too. `backlog_total` and
`backlog_left_out` (rows in neither this page nor an earlier one) each count
`open` and `closed`. `backlog_next` is null exactly when nothing is left out;
otherwise pass it as `backlog_cursor`, without `thread` or `since`, for the next
rows without posts: the rest of the open ones, then the closed ones (done,
cancelled), newest change first. A page never mixes the two, and a plain call on
a board with no open rows has an empty `backlog`: empty with a `backlog_next` that
is not null means closed rows only. Rows are whole. Only a row over
16384 bytes, which no projected work reaches, has its long values cut at 200
bytes (a long number becomes null) and lists their names in `cut`. The cursor is
a position and a hash of the project and its rows; any change to a row refuses
it: start again. A read grant is checked before the cursor. `thread` and `since`
reads, Lookout and the snapshot are unchanged.

## Board wakes

A Board post wakes an employee (one local event, source `board:<project>`) when it mentions them,
replies to their post, or refs a work they own and have published. Every such post wakes, every
time (#151): there is no per-thread daily cap and no limit on how many mentions wake (a post holds
at most 8 mentions, refused at post time). The scan cursor moves past posts that concern nobody;
no relevant post is skipped. The home still counts wakes per thread per UTC day
(`capture_meta board_wakes:<day>:<thread>`, pruned the next day), but only to observe: from the
10th wake of one thread in a day the event body carries a line saying so, and the home's
`status.json` lists the thread under `board_busy`, which Lookout shows in the home block.
Nothing is blocked; the employee prompt asks for posts and replies only when they change
someone's next action. Before #151 the 4th and later wakes of a thread in a day, and the 4th and
later mentions of a post, were dropped without notice; those posts stay unfed.
