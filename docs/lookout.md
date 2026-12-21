# Lookout: the human visibility page (VIS P1)

Lookout is a local, read-only web page. It shows a human what the team is doing without
Telegram and without access to any employee's private store (except the opt-in Inside view, below).

```sh
python3 -m synthetics --home HOME web [--root ROOT] [--port 8765]
```

`ROOT` is the directory that holds the employee homes, `projects/` and `company/` (default: the
directory holding `--home`). The server binds to `127.0.0.1` only; any other `--bind` is
refused. It answers GET and HEAD only; other methods get 405. Every page is rendered from the
records on each request, nothing is cached or written (with `--inside`, only the Inside URL file at start), and every value is HTML-escaped. The
pages need no JavaScript, and a Content-Security-Policy forbids scripts.

Lookout never takes answers. `web --desk-port PORT` names a running answer desk
(docs/answer-desk.md, a separate keyed process); then each Needs-you line on `/` also links
"Answer here" to `http://127.0.0.1:PORT/q/<home>/<question>`. Without it no link is rendered.
An approval ask (#181 Countersign, Docket `approval`) reads "asks you to approve: <action>" with its answer-by
time, and its link reads "Approve or decline here" (docs/countersign.md).

## Pages

Every page answers three questions: who it is for, what they come for, and how they get there
quickly (VIS-O, David intent pm-09b11d39). Each page opens with a one-line caption saying so. The
nav is Overview · Projects · Diagnostics; a project's pages share the sub-tabs Open work · Threads ·
Board · Memory · David's direction.

| Path | For whom | What for |
|---|---|---|
| `/` | David (human management) | **Overview**, in plain words, without labels, PIDs, run IDs or costs (IDs only as tooltips). **Problems**, only when there are any, one linked line each: a worker not loaded or not running or inconsistent, a session past its timeout, a home without status, an out-of-date status, a pause, a quarantined routine or an error routine flag, stuck messages that no channel can deliver or whose delivery was not confirmed, messages a routed channel has not picked up yet after the operator's set time (runtime key `stuck_flag_hours`, default 24 h, the same for every channel including a pull channel a secretary drains; #157), counted over every message at any age, not only the listed ones, a session context over its budget in enforce mode, with its plain-words cause such as "3 large inputs; heads at floor" or "work, rest over their share" (#164, P3-fix; measure mode is never a problem), an overflow compaction that left the working layer above its low-water mark, in plain words (#164 P3; it is off until the next dream), an employee's shell reaching a LAN address today (#141: only class private, "seen in command text"; loopback and public never appear here), relayed answers owed for over 4 h, the same threshold as doctor's `relay_owed` warning, with the oldest age (relay-answer G5; settled links never appear here), an adapter loaded but not running. **Needs you**: every home's open asks of the human (the Docket; a home without a Docket contributes its open questions to that human), oldest first: who asks, the first line, when, the works it holds up, and how to answer in one phrase from the delivery route ("reply on Telegram", or "not delivered to you yet"). **Goals**: the manager's open non-routine works, at most 6, highest priority first as the engine orders work (a missing priority last), then most recently updated, with status in words; work and question IDs in waiting_for read as the work's title or "<name>'s answer". The manager is the employee the homes' runtime `limit_notify` names (routines E2's source, via `runtime.state.json`), resolved through company aliases; none or a tie is said plainly. **Team**: one line per employee: name, short role, working now / idle / needs attention, open and waiting counts (and how many wait on the human), the top ready work (same order as Goals), and "Background unread N (oldest X)" when the home holds background messages that have not started a session yet (#170; nothing when none or when an older status.json lacks the key). Footer: each project's David's direction, Projects, Diagnostics. |
| `/e/<home>` | Maintainers (manager, Synthetics maintainer, the employee) | **Details** of one employee, as the pre-VIS-O Team page showed it: three liveness states, work with IDs, routines and flags, Docket, open questions (relay hops linked, G3), last 5 sessions with cost (a status ending "(computer was asleep about N min)" when the engine measured 30 s or more of host sleep, gap 12-05), last 5 glances (RW-1), last 5 click requests (stage 2, anchor `#clicks`), today's shell network use by class when any (#141, anchor `#shell-net`: counts only, red when a LAN address was seen; it appears after the session that made the calls ends), the newest session's context size (#164, anchor `#context-budget`: mode, what was shown, estimated tokens of the full and layered views against their caps and the layers over cap; red only in enforce mode when the shown view was over or the layered view failed; #164 P2 anchor `#context-views`: the dream's selection views by count (how many selected IDs are gone or replaced since) and the last consolidation with today's coverage apart from the contiguous history checkpoint and which views that dream actually saved (P2-fix `views_written`), red when a selected ID is gone or a view is malformed; #164 P3 anchor `#context-compaction`: today's overflow compactions and would-fire count with their UTC hours, the last working-layer demand against its cap and whether the trigger is armed, red with its plain line when the last compaction left the layer above its low-water mark), relayed answers (relay-answer G5, anchor `#relays`: each answer owed back to an asker with how long ago the onward question was answered, red from 4 h, and the newest settled links, without the reason), stuck outbox with how many are a problem and the drill-down. Sections have anchors (`#service`, `#work`, `#routines`, `#docket`, `#questions`, `#sessions`, `#glances`, `#outbox`) that the overview's problem lines link to. An unknown home is 404. |
| `/diagnostics` | Maintainers | Every home's worker row (label, loaded, launchd pid, lock pid, alive, session, status age), then other people from the company log, then loaded adapters. |
| `/team` | Maintainers | Every home's details block on one page, then People and Adapters (the pre-VIS-O `/`). |
| `/projects` | Everyone | The project list, each with its open work and David's direction. |
| `/p/<project>` | David and the manager | **Open work** (the landing page; same as `/p/<project>/work`, VIS G1): published works that are ready or waiting, grouped by owner name, with status, priority, title (work ID as tooltip), waiting_for and blocked_by in plain words, the age of the owner's latest projection, and the count of closed rows left to the board. Unpublished work shows only on its owner's details page. |
| `/p/<project>/direction` | Everyone | David's own words: the "Standing direction" section of the project memory view (current intents and claims) only. |
| `/p/<project>/threads` | David or a reviewer | Captured conversations, newest first. "About" shows the titles of the conversation's works (G-a1), else its thread ID. |
| `/p/<project>/thread/<key>` | David or a reviewer | One conversation, both directions in time order, with sender, recipient, time, auth, channel and which home captured it. Paged at 50 messages (G10): the newest page by default, `?page=N` (1 = oldest) for the others; an out-of-range or malformed N shows the nearest page. |
| `/p/<project>/board` | The team | Board backlog (with blocked_by) and posts. |
| `/p/<project>/memory` | Auditors | The M21 project memory view (projectview.render), then its sources (VIS G5) in a collapsed section: every source the view counts, newest first, with seq, time, sender, role, auth channel, coverage (considered ×N / not considered), a redacted mark, and a link to the thread that shows it. Two captures of one message link to the same thread. Text is never in the table; it stays on the thread page. |

A project with no `log.jsonl` (for example an empty `noteling` store) renders as empty.

## Names, titles and times (VIS lows)

- **Names (G6).** Senders, recipients, thread participants, board owners and post authors, open-question
  recipients and stuck-message recipients show the company profile name; the raw ID is the tooltip. An address
  with no profile is shown as it is.
- **Work titles (G-a1).** A work ID is shown by its title: first from the project's backlog (published works), else
  from a home's `status.json` works (open works, already shown on the details pages). An unknown work stays an ID.
- **Times (G9).** Timestamps read "5m ago", "in 2h 3m" or "just now", with the stored timestamp as the tooltip
  (`<time datetime=…>`). The open-work page's "updated" column keeps its plain age.
- **Updated (G7).** The details page work table and the board backlog have an "updated" column: the work's
  `updated_at` from status.json, and the backlog row's latest projection time.
- **Stuck outbox (G8).** Under the stuck count, a collapsed table lists the newest stuck messages (as many as the
  employee's own snapshot shows): message ID, linked question, recipient, kind, state, the channels that route it
  (or "no channel routes this address") and age, plus the oldest problem message when it is not among the newest.
  Messages older than 48 hours are not listed but are included in the problem counts (#157). The flag is
  visibility only: nothing is resent or changed. A status.json written before #157 (no `problems`) shows the
  earlier lines. No body is shown or exported.

## Boundary

Lookout reads only these files. It never opens a SQLite database.

| Shown | Read from | Never shown (why) |
|---|---|---|
| Message text, sender, recipient, time, auth, direction | `projects/<p>/log.jsonl` sources (bytes of redacted sources are dropped) | Events and outbox rows in home databases: private; only tagged or bound captures are shared |
| Intents, lessons, history, provenance flags | `projects/<p>/log.jsonl` via projectview.render | — |
| Board backlog and posts | `projects/<p>/log.jsonl` (`backlog`, `post`) | — |
| Profiles, roles, aliases | `company/log.jsonl` (company fold) | Private views and self notes (`<home>/roster/`) |
| Work title, status, priority, waiting_for, wake_at, waiting question IDs, updated_at | `<home>/shared/status.json` | Work description and note |
| Stuck outbox items: message ID, recipient, kind, question ID, state, age, routing channel IDs (G8) | `<home>/shared/status.json` (`outbox_stuck.items`) | The message body |
| Docket asks (first line, ages, ack, hop and the onward question it went via, carried question IDs and askers, blocked works) | `<home>/shared/status.json` | The rest of the question body |
| Open questions: first line, recipient, age, hop and the onward question it went via (`hop_via`), the askers' questions it carries (`carries`: question ID and asker ID only) | `<home>/shared/status.json` | The rest of the question body; the body of a relayed question |
| Session id, status, times, cost, event count, failed tool count | `<home>/shared/status.json` | Run summary, error text, transcripts (`<home>/runs/`) |
| Screen glances (RW-1): time, run, status (with Noteling 0.10.15's exit-3 reason and whether it was retried after 12 s), Noteling's counts, the name/role asked, match kind, count, unique, visible/enabled per hit; `site` as its host only (no port, path, query or fragment) | `<home>/shared/status.json` (`glances`, from the home's `glances` table, already whitelisted by `synthetics/glance.py`) | Page text (never requested: no `--full`/`--contains`), hit labels and frames (the employee's tool result only; an alike label carries page words) |
| Click requests (stage 2): time, the name/role/browser asked, host, state, reason, question ID, guard class, find summary, result codes | `<home>/shared/status.json` (`clicks`, whitelisted by `synthetics/click.py` `recent`) | The why, the per-request key and tokens, hit labels and frames |
| Shell network use today (#141 D3): counts of network targets seen in the employee's Bash command text, by class (loopback, LAN, public), UTC day | `<home>/shared/status.json` (`shell_net`, counted by `Store.shell_net_today` from the home's `shell.net` audit rows) | Hosts, ports, paths and the commands (the audit rows keep host/port/class in the home only) |
| Relayed answers (relay-answer G5): each question this employee carried onward whose answer it still owes the asker (asker, the asker's question ID, the onward question ID, when that was answered), then the newest 5 settled links (IDs and when settled) | `<home>/shared/status.json` (`relays`, from `Store.relay_view`) | The question and answer bodies and the settle reason |
| Busy Board threads (#151): thread key and today's wake count, for threads that woke the employee at least 10 times today (UTC) | `<home>/shared/status.json` (`board_busy`, from the home's own counters by `synthetics/board.py` `busy`) | Post text |
| Context budget and dream views (#164): mode, estimated sizes and caps, over-cap layer names, the dream's view IDs with counts (selected, gone, replaced), the last consolidation's run and times | `<home>/shared/status.json` (`context_budget`, from the run record's accounting and the home's view memories) | Memory text, the selected memories and project records themselves |
| Detached jobs (#180 slice 3): job ID, label, work ID, status (running, exited, stopped, lost), start and end times, outcome reason and rc | `<home>/shared/status.json` (`jobs`, from `Store.jobs_view`, whitelisted by `sharedstatus.JOB_KEYS`) | The command line, its working directory, the log path and log text (they stay in the home's workspace; `job_exit` events stay private) |
| Inside view, opt-in only (`web --inside`): name, role, purpose; official profile; standing instructions; the dream's working context; procedures and preferences; the self file; memory counts | `<home>/state.sqlite3` read-only through `synthetics/inside.py` (tables `identity`, `memories`, `entities`, and `roster_log` columns `seq, kind, at, body` through one query with `kind='self'`, enforced by a SQLite authorizer), `<home>/roster/self.md` only for a home with no self rows, `<home>/prompt.local.md`, `company/log.jsonl` (host.rules policy) | Private views (`roster/views/`), events, outbox, runs, works and questions (the authorizer refuses those tables); secrets matching satchel's patterns (shown as `[hidden]`) |
| Liveness | `launchctl list`, `<home>/runtime.state.json`, `<home>/worker.lock` (its pid text; no lock is taken), `<home>/shared/status.json` | — |

Without `--inside`, Lookout never reads a home's `state.sqlite3`, `roster/`, `runs/`, `workspace/`, `humans.json` or
`runtime.json`, and memories, views, self notes and run summaries are never shown. `--inside` adds only the Inside
row above (next section); views, runs and transcripts stay unread either way.

## Inside (opt-in): what an employee has learned

```sh
python3 -m synthetics --home HOME web [--root ROOT] --inside [--inside-url-file PATH]
```

For David, rarely, for debugging (intent pm-0879868d). Off by default; without the flag `/inside` is the ordinary
404 and every other page is byte-for-byte the same (tested). With it, Lookout makes a random token at each start
and serves:

| Path | What |
|---|---|
| `/inside?k=TOKEN` | The homes under ROOT. |
| `/inside/<home>?k=TOKEN` | **Who it thinks it is** (name, role, purpose; its official company profile and aliases; the standing instructions it gets each session: the company host rules and its own `prompt.local.md`), **What it is working from now** (the dream's working context, when written and the date of the one it replaced), **How it works** (its self file, then active procedures and preferences, newest first, with source and date). Replaced memories are hidden. Record IDs read as short words ("(a message)", "(a work)") and employee IDs as the profile name; the ID stays in the tooltip. |

The full memory journal (filter by subject or person mentioned, search, paging, replaced memories on a toggle) is
slice 2; the last session's decisions are a later slice.

**Data path.** `synthetics/inside.py` is the only Lookout code that opens a home's database. It opens it with
`sqlro.connect_ro` (read-only; on an older SQLite that fallback may create empty `-wal`/`-shm` side files) and sets
a SQLite authorizer that allows reads of `identity`, `memories` and `entities`, and of the `seq, kind, at, body`
columns of `roster_log`, and refuses every write, so events, the outbox, runs, works and questions can't be read
through it. The self notes come from `roster_log` and are rendered with the engine's `roster.render_self`, so the
page shows the self file each session gets, not the `roster/self.md` copy on disk, which only the roster CLI
rewrites and can be weeks old. Private views live in the same `roster_log` table; they are kept out by a row filter
(`kind='self'` in the one constant query, `inside.SELF_QUERY`), not by a table grant, and a test seeds view rows
and checks their text never reaches a page. A home with no self rows (an old home) shows `roster/self.md` instead,
with its file date (never `roster/views/`). It also reads `prompt.local.md`. Every text passes satchel's secret patterns
at render time (`[hidden]`). Nothing goes into `status.json`, Lantern or a project log; a test checks that a Lantern
export of a home with memories, a self note, a working context and host rules carries none of them.

**Access, honestly.** No other page links to `/inside`, and a request without the right `k` gets the same 404 as
an unknown page. The token is printed once at start in the JSON line on stderr (`inside`), and written with mode
0600 to the URL file (`ROOT/lookout-inside-url` unless `--inside-url-file` names another path), replaced at each
start, so the owner can read it again without a restart: `cat ROOT/lookout-inside-url`. Under launchd the stderr
line also lands in the on-disk launchd log. Every employee runs as the same OS user (pm-253cfb7b), so a process of
that user can read the log, the URL file, or the databases themselves: the token stops casual reads and crawls,
not a determined local process. The boundary is the employees' rule never to open another home's state, not the
filesystem.

## The one file added under a home

`<home>/shared/status.json` is the only file VIS adds under an employee home. The engine writes it
from the home's own database (`synthetics/sharedstatus.py`), replacing it atomically with mode 0600:

- when the worker starts (after recovering interrupted runs);
- when a session starts, and when it finishes or fails;
- when admission pauses (daily limit, recent failures) or the pause ends;
- by the idle engine when the home's count of pending background messages changes (#170 Q6; only on a change);
- after a session's successful `work_put`, `question_ask`, `question_close`, `question_resolve` or
  `question_relays` (the MCP server writes it; it keeps the pause the engine last wrote).

A failed write never fails the operation that triggered it; the next trigger rewrites the file.
Its fields (v1; fields are added, never renamed): `v, employee, name, role, written_at, pid,
session {state, run, started_at, paused}, works[] (G7 adds updated_at), docket, docket_error, questions_open[] (G3 adds hop_via, carries), runs[]
(newest 10), usage_today {day, runs, running, unknown_cost_runs, cost_usd} (UTC or null), outbox_stuck {count, older_than_48h, items[] (G8), problems{no_route, uncertain, stalled, stalled_after_hours, oldest_minutes, oldest} (#157)}, board_busy[] (#151), shell_net {day, loopback, private, public} (#141), relays[] {question_id, asker, via, answered_at, age_minutes, state owed|settled, settled_at} (relay-answer G5), context_budget {run, at, mode, shown, method, R, full, layered, problems, views, consolidation, events_fit, overflow_reason} (#164; views and consolidation P2, IDs and counts only; events_fit and overflow_reason P3-fix; events_fit.heads #170), background_pending {count, oldest_at} (#170)`.

## Liveness: three states

1. **Service.** Loaded or not loaded in launchd (by the label in `runtime.state.json`), its launchd
   pid, and the pid in `worker.lock` with whether that process is alive. A disagreement is shown as
   a mismatch.
2. **Session.** `running` when status.json says running and the worker is alive; `suspect` when it
   has been running longer than the reported session hard cap (otherwise the effective timeout) plus 5 minutes; `stale (worker not running)`
   when the worker is gone or status.json was written before the worker started; otherwise `idle`
   or `paused`. A stale file is never shown as running.
   `written_at` carries microseconds, like `runtime.state.json` `started_at`; a whole-second
   `written_at` (a file written before P1-r2) is compared with the start time truncated to the second.
3. **Waiting on.** Each waiting work's waiting_for, wake_at and open question IDs, plus any pause.

Adapters (`com.synthetics.adapter.*`, Fieldpost, Fieldstone, Telegram) show the service state only.

## Threads

Messages are deduplicated by message id (a message is often captured by one side only, sometimes
by both). Sender and recipient addresses are resolved to company person IDs (`codex-manager` →
Codex's ID). A conversation is the source's `thread` when it has one. Otherwise it is the
unordered sender/recipient pair plus the set of `work-id`/`for-work` headers, so both directions
of an exchange about the same pair of works join one conversation. Otherwise it is the pair alone.
Outgoing captures carry no recipient; when the recipient's inbound copy was captured too, its
headers fill it in, otherwise the recipient shows as `?`.

## Relay hops (G3)

When an employee asks someone else on behalf of a colleague (`question_ask relays=[…]`), the details pages link both
sides. The carrier's open question reads "carries <asker's question> for <asker>"; the asker's open question reads
"<hop> via <onward question>" once the hop notice has arrived. Each open question is an anchor `#q-<id>`, so the
link jumps to the other home's block on `/team` (where every home is on one page) when that question is still open;
on a single `/e/<home>` page a link to another home's question does not resolve, and otherwise it is just the ID.
The Docket table uses the same links: its question cell links to that question's entry under open questions,
and its "now" cell shows the hop with the question it went via and the questions it carries.
