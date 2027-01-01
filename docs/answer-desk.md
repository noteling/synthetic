# Answer desk: the human answers a tracked question locally (#25)

The answer desk is a small local web page where the human (the home's `default_human`, for
example David) answers an employee's open question without the desktop relay. The answer
enters the employee's home through the ordinary channel contract (docs/channel-contract.md), so
it is a first-hand answer with `auth`, and the engine wakes the linked work as for any other
channel.

It is a **separate process and port** from Lookout. Lookout stays GET/HEAD-only and holds no
key. When the desk is running, start Lookout with `--desk-port` and each Needs-you line on the
overview gets an "Answer here" link. Without `--desk-port` Lookout renders exactly as before.

## Setup (owner leg, not an employee session)

```sh
# 1. One key for the desk, registered in every home it serves. No --route: the desk delivers
#    nothing outbound (fail closed).
python3 -m synthetics channel provision lookout-desk --source-prefix lookout: \
    --home ROOT/alex --home ROOT/sam [--key-dir DIR]
# 2. In each home's humans.json, add "lookout:" to channel_prefixes, so the desk's events
#    count as the human's (docs/channel-contract.md §5).
# 3. Run the desk and Lookout.
python3 -m synthetics --home ROOT/alex answer-desk serve --key-file DIR/lookout-desk.key [--port 8766]
python3 -m synthetics --home ROOT/alex web --desk-port 8766
# 4. Pair your browser, in your own terminal:
python3 -m synthetics --home ROOT/alex answer-desk pair
```

`--root` (default: the directory holding `--home`) is the homes root, as for Lookout. Every
`answer-desk` command (`pair`, `serve`, `logout-all`) is refused when `SYNTHETICS_SESSION_RUN`
is set, so an employee session can't pair or serve. The desk binds to `127.0.0.1` only.

## Pairing and sessions

- A code and the resulting browser or native session belong to one exact
  `humans.json` `default_human` ID. With several configured owners, run
  `answer-desk pair --human ID` in the owner's terminal. No matching home
  means no code. Unconfigured homes do not grant access. Every request is
  limited to homes currently owned by that ID; reassignment doesn't transfer
  a session. Old codes and unbound cookies cannot be upgraded: pair again.

- `answer-desk pair` prints a one-time code of four groups of five letters and digits. It is
  valid for 5 minutes. Only a salted SHA-256 of it is written, to
  `ROOT/answer-desk/pairing.json` (directory 0700, file 0600); the code itself is never on
  disk or in a log. The file holds the salt, the hash, the owner ID, the expiry and the count of wrong tries.
  Typed codes are compared in constant time. Five wrong codes delete the
  pairing, and a new `pair` is needed. A used code is deleted.
- The code is four groups of five characters from a 31-character alphabet (no `0 1 i l o`),
  about 99 bits, rather than the P0's word list; Codex accepted both this and the salted-hash
  file.
- Every change to `pairing.json` and `sessions.json` (pair, redeem, logout-all) runs under one
  lock: a thread lock in the server plus `flock` on `ROOT/answer-desk/.lock`, because `pair`
  and `logout-all` are separate processes. So concurrent wrong codes still count one by one and
  the fifth kills the pairing. Each write goes to a fresh `mkstemp` file and is renamed into place.
- Typing the code at `http://127.0.0.1:8766/pair` sets the cookie `desk` (32 random bytes, hex;
  `HttpOnly; SameSite=Strict; Path=/; Max-Age=43200`). Its SHA-256, owner ID and expiry are stored in
  `ROOT/answer-desk/sessions.json` (0600). `answer-desk logout-all` deletes every session and
  any pending code.
- A browser session ends after 12 hours. The native app adds the form field `keep=1` when it
  pairs: that session ends after 30 days without use, and using it moves the end out again
  (written at most once a day). There is no fixed last day, so a session in regular use lasts
  until Disconnect, `logout-all`, or a setup step that clears sessions or changes enrollment.
  Whoever holds the cookie has the session, so use `logout-all` if this Mac account may be compromised.
- 401 means the session is over or was never valid for this setup. If `sessions.json` or the
  enrollment can't be read (for example during maintenance) the answer is 503 instead: the session
  may still be good, so a client keeps it and retries. A missing `sessions.json` is 401, because
  that is what `logout-all` leaves.
- An answer, context or approval checks the session twice: when the request arrives and right before the desk
  hands it to the channel contract. If the session ended in between, the answer is 401 and nothing is stored.
  A `logout-all` that lands after the second check doesn't take back an answer already handed over.

## Every request

- `Host` must be exactly `127.0.0.1:<port>` (DNS rebinding), on GET as well as POST.
  `localhost:<port>` is refused too, so open the desk as `http://127.0.0.1:<port>/`.
- Every page except `/pair` needs a paired cookie; without one, GET redirects to `/pair` and
  POST is 401. The native API returns 401 for both.
- Every POST also needs `Origin: http://127.0.0.1:<port>` (missing is refused),
  `Sec-Fetch-Site: same-origin` when that header is present, `Content-Type:
  application/x-www-form-urlencoded` (JSON for native answers), and after pairing a per-form token: HMAC-SHA256(cookie, question ID |
  form nonce), compared in constant time.
- Every response sets `Cache-Control: no-store`, `X-Frame-Options: DENY`,
  `Referrer-Policy: same-origin` and `Content-Security-Policy: default-src 'none';
  style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'`. There is no
  JavaScript. PUT, DELETE and PATCH get 405.
- The desk logs no request line, path, form field, header or body.

`same-origin` preserves the Origin header on the desk's own form submissions while suppressing
referrers to other origins. `no-referrer` would make browsers send `Origin: null` for those form
POSTs, which the desk correctly refuses. Missing, null and cross-origin Origin values stay refused.

## Native Desk v1

Same answer-desk port, owner pairing and session. No app-held channel key.
Scope the cookie to this exact loopback **port** (HTTP cookies alone do not isolate ports).
Keep it in memory, or in the user's Keychain for a `keep=1` session; never in a file,
preference, argument or log. POST the one-time code as form field `code` to `/pair` with
the exact Origin above; retain the desk cookie on 303, don't follow redirects to other
origins. Don't log cookies, bodies, codes or tokens. This trusts the host account, not a
boundary against malicious processes running as that user. Lookout remains keyless.

* POST `/api/v1/disconnect` with the session cookie, the exact Origin and an empty body ends
  this session only → `{"receipt":"disconnected"}`. Forget the local cookie first, whatever
  the reply: 401 means it had already ended, and older engines answer 404.
* GET `/api/v1/inbox` → `{as_of,needs_you,worth_noticing,blockers,you_could,team?}`.
  Enrolled sessions add one team row per visible pinned home:
  `{employee_id,employee,state,health,reason,today,next_check?}`. A missing owner or employee
  match excludes the home. State is working (live run), blocked (worker
  down, pause including daily limit, or open question to you), waiting
  (known idle), or unknown (insufficient or stale session evidence).
  Health (absent on older engines) is independent of activity. Local Lookout
  roster retirement wins, then a dead lock PID (down), then limit or paused,
  routine quarantine, and route (unrouted, uncertain or stalled delivery).
  Up requires matching live runtime and lock PIDs, current session and
  complete fault evidence. A local profile must be an employee's; nobody needs
  one, because a plain `setup` makes none. Without one, a company log that
  can't be read in full yields unknown: it may hide a retirement. So does a
  home on a company server. Idle workers do not heartbeat:
  current means written since this worker started and no later than as_of.
  PID checks are observations, not proof against PID reuse. Missing or stale
  evidence yields unknown, not up. Wire values are lowercase:
  `retired|down|limit|paused|quarantine|route|up|unknown`.
  Reason is null or fixed wording with an optional UTC wake time; no work
  or question text. Waiting rows with a future wake include the earliest
  as `next_check` (ISO 8601 UTC Z, optional fractional seconds); use it
  instead of reason for local time labels. This is shared status, not authority to act:
  a fix (below) looks at the home again.
  `today` is null when the current UTC day's export isn't available, else
  `{runs,unknown_cost_runs,cost_usd,window_start}` as of the last status
  write. Window starts at midnight UTC (ISO 8601); running sessions count
  toward runs, not unknown costs. Cost sums known telemetry only, not bills.
  Each list contains `{id,employee,home,title,timestamp,ref:{kind,id,project?}}`;
  UTC timestamps may be null; home can be empty for nonlocal authors.
  **Read-only enrollment (manifest v2):** every home requires an explicit
  boolean `owner_questions`. Only true in both the pinned manifest and
  the matching home policy enables the dedicated enrolled `questions`
  read. It checks the same employee, slot and owner as chat. It reads
  open questions addressed to that owner directly, not through the
  potentially stale shared docket. It audits returned IDs, not bodies.
  Needs you and You could question cards carry first-line titles,
  `employee_id` and the exact question text in `body` (including markers
  and line breaks), never approval tokens, answers or write controls.
  Older engines may omit `body`; a title is not the full question.
  Do not offer answer actions: legacy question routes are disabled.
  Detail GET can return 404 `not_open` even for an open v2 question.
  Team rows add `questions_state`: `ok` with integer `needs_count` (not
  suggestions), `not_shared` (off), `refused` (grant rejected) or `error`
  (read failed). Only ok has a count. Top-level `questions_incomplete`
  is true if any home is missing or non-ok. An employee whose home was moved
  away is in neither the cards nor the team, and doesn't count as missing.
  All these reads together get 10 seconds; whoever isn't read by then is
  `error` this time.
  Missing fields on earlier
  servers do not establish coverage. A v1 pin cannot grant this read.

  **Legacy question path:** Docket IDs are checked via keyed `channel question`. First-line summaries
  (kind `question`) go to Needs you. These rows may also carry `employee_id`,
  the chat employee ID for that exact home in the paired employee index.
  If unavailable or ambiguous, keep the question without a chat link.
  Never match by display name or infer closure from an absent link. Use
  `home` and `ref.id` for answers, not the chat send endpoint.
  A leading literal `[suggest] ` moves a
  direct, open, non-approval question to You could. Worth noticing is the latest
  50 published done work projections and non-redacted `[notice] ` Board topics
  (not replies), newest first. The author's matching home and a current post
  or write grant are required. Desk uses local project records, never mirror
  data or a log export alone; company-mode project rows are not supported.
  Both markers are case-sensitive at offset zero, require an ASCII space and a
  nonempty label not starting with `[` after trimming. Markers confer no rights.
  Blockers are waiting non-routine work, with `waiting_for`, `on_whom`
  (confirmed direct recipients only), `wake_at` and `since` (null: update
  time is **not** the start of a wait). Shared exports may lag or be missing;
  recent accepted desk answers are filtered out even before refresh.
* **Fix buttons** (#392, enrolled sessions only). A team row may carry `fixes`, a list of `{action,label,text}`.
  `text` is the reason, because an open question can hide the light. The service chooses them from the health
  state; an app shows one button for each, and none when the field is absent.
  `restart` appears when health is `down` and this Mac has a launch agent for that home. `raise_limit` appears when
  health is `limit` and today's limit is still used up. `start_adapter` ("Start connection") doesn't depend on the
  light: it appears when a `com.synthetics.adapter.*` launch agent installed for this employee alone (its one
  `--home`, or the one home in Postern's config file) is stopped, and only when macOS clearly says it isn't loaded or
  isn't running. An adapter that serves several employees, or is waiting to start again after a crash, gets no
  button. A row can carry `start_adapter` together with one of the others. `try_again` ("Resume") appears when health
  is `paused` because of failed sessions (`recent_failures`), and for no other pause.
  - GET `/api/v1/fix/<employee_id>/<action>` changes nothing and returns `{title,text,confirm,seen,nonce,token}`:
    the confirmation to show, the word for its button, and what the click will be held to.
  - POST to the same URL with Origin, cookie, `application/json` and exactly `{nonce,token,seen}` does it. 200 is
    `{receipt,text}`. `done` means it was checked afterwards; `unconfirmed` means the Mac accepted the start but the
    worker or adapter was not up within 8 seconds. After a lost reply send **the identical body** again: it can't count twice, and
    a click that already acted is never answered with "nothing was changed".
  - 409 `{error,message}`: nothing was changed, because the state or amount is no longer the one shown (`changed`) or
    work is still running (`busy`). 503 with a `message` (`failed`): the Mac refused the start.
  - Restart only ever starts a stopped worker; it never replaces a running one. It is refused while a session's
    processes outlive their worker, or while something else holds the home (an install, a meeting).
  - After three failed or cut-off sessions in a row the worker stops, and pauses at every later start. Restart and Resume
    end that, and nothing else does except `limit resume`: not a crash, a Mac restart or the employee. The confirmation
    says so and quotes the last error as plain text, at most 200 characters. `seen` is the run ID of the newest
    failure, so a click ends exactly the stop that was shown. It writes `resume_after_run` and leaves today's limit, a
    sign-in or quota pause and a hold alone. If sessions keep failing, the employee stops again.
  - Resume starts nothing: the worker runs already and reads the answer at its next poll. Until then health can still be
    `paused`, without the button.
  - Raise today's limit sets today's override, as `limit raise` does: what is spent plus half the usual daily limit,
    rounded up to a whole dollar. It ends at midnight UTC. It is never permanent.
  - Start connection starts that one adapter and never replaces a running one; the employee isn't touched. macOS can't
    say whether an adapter crashed or was stopped on purpose, so the confirmation says so and names the launch agent.
    `done` means the same process was there for 2 seconds after the start, or that the adapter was already running
    when the click arrived (then nothing is started and nobody waits). With several stopped adapters, each click starts one.
  - All run as the owner through the authority path (`authority.owner` with `worker.manage`, `limit.resume`,
    `limit.raise` or `adapter.manage`), and each click that acts is recorded as `desk.fix` in the employee's audit first. If that
    record can't be written, nothing is done.
* GET `/api/v1/q/<home>/<question-id>` checks the contract and returns
  `{question_id,body,nonce,token}`. Use the row's home and ref.id, not the row id.
  Approval requests return 409 `approval_required`; use the existing web page instead.
* POST to that same URL with Origin, cookie, Content-Type `application/json` and
  exactly `{"answer":"yes","nonce":"…","token":"…"}` (strings). Native tokens
  scope the question ID as `v1/<home>/<question-id>`. Answer is 1–8192 UTF-8 bytes
  after trimming, request at most 32768 bytes. Yes and no are ordinary answers,
  **not** act permissions. No context, approval, sender or command field.
  200 `{"status":"accepted","event_id":"event-…"}` confirms storage, not action.
  The same submission returns the same receipt. First answer anywhere wins.
* Errors use `{"error":"…"}`: 400 invalid, 401 not_paired, 403 forbidden,
  404/409 not_open, 409 conflict (changed text), 503 not_confirmed. After a
  timeout or uncertain response keep the text and retry **the identical submission**
  rather than starting another. Never treat a missing receipt as success.

To compose additional trusted read sources, pass
`sources=(desk_feed.local, corp_rows)` to `answer_desk.serve`. Each callable takes
a request scope (including `scope.root` and `scope.human`) and must authorize
every row for that human before yielding (group name, public row) pairs with
globally namespaced stable IDs. Identical copies collapse; conflicting IDs are omitted. Project only display-safe fields, never credentials or private
messages. No dynamic imports from requests. Only real local channel questions
can be answered here. Chat and provider transport belong in
[the channel contract](channel-contract.md), not in the feed.

## Settings tabs (#391)

A deployment can let the owner edit its own JSON files in Desk, for example which channels each employee listens to.
Desk carries no code for any deployment: the tabs, and the rules for a file, live beside the service. With nothing
registered, Desk looks as before. A working made-up example is in [examples/desk-settings](examples/desk-settings).

**Register a tab** in `ROOT/answer-desk/deployment.json` (yours, not writable by others; `chmod 600`), then restart
Answer Desk. The file, the schema and the hook command are read once, at start.

```json
{"v": 1, "tabs": [{
  "id": "sites", "name": "Site access",
  "file": "{home}/sites.json",
  "schema": "sites.schema.json",
  "submit": ["/usr/bin/python3", "/opt/acme/sites_hook.py"]
}]}
```

- `file` must contain `{home}`, the name of the employee's folder: one file per home. A relative path starts at ROOT;
  an absolute path may point outside it.
- `schema` (optional; relative to `answer-desk/`) refines the form. Desk reads `title`, `description`, `type`, `enum`
  (a menu), `default`, `required`, `readOnly`, `properties` and `items`, and ignores the rest. It is not validation:
  the hook is. A changed `readOnly` field is refused, except inside list rows or when the object around it is removed
  or becomes another type. There only the form holds it back. `default` and `required` fill in new rows and a first
  file. They never add anything to what is already there.
- `submit` (optional) is a list of arguments, never a shell line. Without it every edit is accepted.
- A wrong entry turns all settings tabs off and Desk shows why. Everything else keeps working.

**The form comes from the file.** Lists can add and remove rows, other values are fields. A new row copies the shape
of the schema's `items` or of the rows already there; an empty list with no schema takes text. Fields missing from the
file show "Not set" and stay missing unless the owner fills them in; filling in one adds only that one. A missing file can be started only from a schema.

**The hook** gets `{"v":1,"tab","home","file","owner","old","new"}` on stdin (`old` is null for a first file) and has
30 seconds to print one of:

- `{"result": "accept"}`
- `{"result": "accept", "value": <the file to save instead>}`
- `{"result": "reject", "message": "shown beside the form"}`

Anything else, including an error exit, saves nothing. Processes the hook leaves behind in its group are stopped.
Desk doesn't tell the adapter to reload: "saved" means the file was saved.

**The write.** Only the owner's paired session, only that owner's homes, only registered files. After the hook accepts,
the service checks the session and the file again, adds a line to `ROOT/answer-desk/owner-actions.jsonl` (0600: time,
owner, tab, home, file, hashes before and after, never the content) and replaces the file atomically with the same
mode. If the line can't be written, neither is the file. Another program that writes in the instant between the last
check and the replacement can still be overwritten. The file must be plain UTF-8 JSON up to 256 KiB, not a link, with no
decimal too long for a double to hold; Desk rewrites it with two-space indentation and keeps the order. This is a stop for mistakes, not a boundary against other
programs running as the same user.

**Endpoints** (native session; older services answer 404, older apps never ask):

* GET `/api/v1/settings` → `{tabs:[{id,name}],homes:[{home,employee_id,employee}],error?}`.
* GET `/api/v1/settings/<tab>/<home>` → `{tab,home,file,version,form,nonce,token}`. `form` is a tree, described at the
  top of `synthetics/desk_settings.py`.
* POST to the same URL, with Origin and JSON `{nonce,token,version,form}` → the same shape as GET plus
  `receipt:"saved"` and `rewritten` (the hook changed something), ready for the next save.
* Errors are `{error,message}`, and the message is for the owner: 409 `changed`, 422 `rejected` (the hook's words),
  `invalid`, `unreadable` or `no_file`, 503 `not_saved`. After a lost reply, load the file again to see what it holds.

## Setting Desk up from the app

The app runs two commands with the Python, package folder and employees' folder it found, the way it runs
`desk connect`. They do what `synthetics desk setup` does, without a Terminal:

```
python -m synthetics desk plan  --root ROOT [--human ID] [--approvals on|off]
python -m synthetics desk apply --root ROOT [--human ID] [--approvals on|off] --plan ID
```

`plan` changes nothing. `apply` takes the same options and the plan's `id`, and does exactly that plan. If anything the
plan was made from has changed, it refuses before its first change. The id also covers the Python, the package folder,
the Synthetics version and the port. An id isn't a secret or a permission: any program on this account can make a plan
and apply it.

Each prints one line of JSON and nothing else on stdout. Readers ignore fields they don't know.

* `plan`, exit 0: `{"v":1,"plan":{id, engine, python, package, root, port, human, employees, left_out, no_longer,
  approvals, first, changes, signs_out, can}}`. `employees` is a list of `{id, name, home, new}` and `left_out` of
  `{home, why}`; `no_longer` holds folder names. `can` says what the owner agrees to, in the sentences Terminal shows.
  `changes` false: apply only restarts the service and rewrites `connect.json`. `signs_out`: the app has to Connect again.
* `apply`, exit 0: `{"v":1,"done":{root, port, employees}}`, with `{id, name, home, started}` per employee. One that
  hasn't `started` shows up in Desk after its first start.
* Any failure, exit 1: `{"v":1,"error":{code, message, unchanged}}`. `unchanged` false: apply got partway, and a new
  plan and apply finish the job. The codes: `in_session`, `plan_changed`, `several_owners` (with `owners`),
  `unknown_owner`, `no_employees`, `same_employee_twice`, `other_folder` (with `root`), `other_setup`, `unreadable`,
  `port_in_use`, `busy`, `not_mac`, `start_refused`, `not_started`, and `failed` for everything else. `message` is
  worded for Terminal.
* Exit 2 with nothing on stdout: this Synthetics is too old for these commands.
* No line of JSON although it started (`apply` was killed, or the app stopped waiting): the result is unknown. Make a
  new plan; it shows what is still to do. `apply` can take about 110 seconds, so wait longer than that before giving up.

## Pages

| Path | What |
|---|---|
| `/` | Open questions in matching homes, first line only (Docket IDs rechecked via `channel question`), then any **unconfirmed submits** (below). |
| `/q/<home>/<question>` | The full question via `channel question` (contract §3.2), its context (below) and the answer form. Any question the contract refuses (not open, not addressed to that home's human, relayed elsewhere, unknown) is 404 with the same text. |
| `POST /a/<home>/<question>` | Submits one `channel inbound` line (below). The answer is 1 to 8192 bytes. Success is 303 to the status page. |
| `/s/<home>/<event>` | Status in three steps (below). A `?q=` on older links is ignored. |

### Question context (P2)

Next to the question the page shows only what the home's `status.json` already exports (Lookout
shows the same) and the desk's own journal: who asks (name, role); delivery (the Docket's `ack`, and
when it was delivered elsewhere, its routes and a warning that only the first answer counts); each
linked work's ID, title, status and priority ("no longer open" once it is done); the questions it
carries onward and their askers; and earlier
desk submits for this question (time, kind, state, event ID). It never shows other messages in the
thread, other questions' bodies, work descriptions or notes, project log text or memories, and no
contract command reads them.

### Two buttons: the answer, or context that keeps the question open (P2 D1)

One text box, two buttons:

- **Send as the answer** ("This closes the question."): the line carries `question_id`. An accepted
  line closes the question in the same transaction (contract §3).
- **Send as context, keep the question open**: the same line *without* `question_id` and with
  `in_reply_to` = the question ID (D3). It never answers: the question stays open and its works keep
  waiting. The employee's session reads it and either records it as the answer (`question_resolve`)
  or asks again for the rest. The desk never changes question state, never edits the text and never
  decides whether an answer is complete.

Both lines use `external_id` `desk:<question>:<form nonce>`, `sender` = the question's `to` as
`channel question` returned it (the home's `default_human`; a form `sender` field is ignored),
`source` `lookout:desk` and the question's `thread`. `routed` is never set.

### Approval questions: Approve or Decline (#181 s2)

For a question that `channel question` returns with `approval` (a Countersign request still waiting), the page
shows the action, its answer-by time and two buttons, **Approve** and **Decline**, and below them only the context
button. The reply text is not typed: Approve sends the record's `approve_text`, Decline sends `no`, as the answer
line above. A typed "answer" to an approval question is refused (409) and sends nothing. A form already on record is
not sent again; it goes to its status page, and the other button on that form is refused. See
docs/countersign.md. The buttons work only at this Mac: the desk is local.

### Retry and the desk journal (P2 §3)

`answer-desk/submissions.json` (0600, written under the desk lock) records each form sent: home,
question ID, nonce, kind, sender, thread, linked work IDs, state (`pending`, `accepted`, `refused`, `lost`),
event ID, error code and time. It never holds the text, the cookie, the code or the form token.
Entries older than 7 days, or past the newest 200, are dropped.

- **First send of a form**: `channel question` must still return the question (else 409). The desk
  writes a `pending` entry with the returned sender and thread, then calls `channel inbound`.
- **The same form sent again** (same nonce): the desk first asks `channel event-status --source
  lookout:desk --external-id desk:<question>:<nonce>` whether the store has this form's event. If not,
  the earlier send never arrived and this one is a first send (open check included), so a resend can
  never create an event the open check would have refused. If it does, the open check is skipped
  and the journaled sender and thread are reused, so the line is byte-identical and the store's
  idempotency decides:
  `duplicate` → 303 to the original event; different text → 409 "already sent with different text";
  a switched button → 409 before any contract call. This is what makes a retry after a lost
  response safe: in P1 the retry hit the open check after the first send had already closed the
  question, and David was told his answer failed when it had gone through.
- **A double click** (two sends of one form at once): a send whose open check fails looks at the
  journal once more. If a concurrent send of the same form and button has claimed it and the store
  has that form's event (journal or lookup), the question closed because of this very form, so the
  line goes to `channel inbound` and gets `duplicate` (303) or "different text" (409). Without a
  found event (not routed, refused or silent lookup) it stays a 409 and nothing is sent. Before
  this, one click of a double click could read "not open any more" although its answer was recorded.
- **Answered elsewhere first** (for example on Telegram between the page load and the send): 409,
  nothing recorded, and his text is shown for his own copy.
- **Not confirmed** (timeout, no response or another refusal): 503 with the same form, the same nonce
  and token, and his own text, plus "Send again: the same form can't be counted twice".
- **Worker restart**: nothing to do. The event stays `accepted` until a session that read it finishes.
- **Desk killed mid-send**: the entry stays `pending`, and `/` lists it as an unconfirmed submit. On
  each load of `/` the desk asks `channel event-status --source lookout:desk --external-id …`
  (contract §3, own events only); when the event exists the entry becomes `accepted`. An entry
  still missing 2 × the contract timeout (120 s) after it was written can't be in flight any more,
  so it becomes `lost` and is listed under "Not received". After that it is never looked up on a
  view of `/` again, so it costs no more subprocesses or audit rows. Sending the same form again
  still looks it up first: if a late inbound did land, the resend finds it; if not, the resend is a
  first send (open check included) and the entry is `pending` again.
  Only the contract's `not_routed` answer ("no such event of this channel") counts as missing. Any
  other refusal (`auth_failed` after a key rotation, `bad_line`, `in_session`, a malformed or silent
  row) means the desk couldn't ask, so the entry stays `pending`. Reconcile settles only by
  compare-and-set under the journal lock: the entry must still be `pending` with the same write time
  it read, so a resend accepted meanwhile in another tab is never overwritten; a resend also renews
  that time.

The desk writes nothing to any store directly; its only write is `channel inbound`.

## Accepted is not applied (status page)

Each step comes from a record, never from the HTTP response alone:

1. **Submitted**: `channel event-status` knows the event and it came through the desk's channel. It
   says "accepted as the answer to Q; the question closed in the same step" or "accepted as context
   for Q; the question stays open". Q and the kind come from the event record (`question_id` or
   `in_reply_to` in `event-status`), never from the URL.
2. **Employee read it**: `event-status` is `processed`, meaning the session that captured the
   event has finished (with its run ID). A captured but unfinished event is not "read".
3. **Outcome**: step 2 holds and the home's `status.json` no longer lists the question as open.
   Otherwise it says "still open"; a missing or unreadable `status.json` also counts as "still
   open". `status.json` is rewritten by the employee's tools, so this step can lag behind step 2.
   It says "no longer open", not "answered": a question that was withdrawn or answered by proxy
   also leaves the list. For an answer it then lists each linked work's status. For context, the
   step only reports whether the question is still open once the employee has read it.

## Honest limit

A process running as David's OS user can read the desk key and call `channel inbound` directly, as it can with the Telegram or Postern keys. The desk adds no new forgery route, because neither the cookie nor the code is ever on disk. Cookies are scoped to the host, not the port, so other 127.0.0.1 services see the cookie. It's short-lived and only gives access to the desk.

The same goes for approvals in the Desk app. Touch ID or the Mac password stops an employee that only controls the
screen: it can click Approve but not confirm it. It doesn't stop a program running as the owner's OS user, which can
send the approval without the app.

Later hardening: WebAuthn/Touch ID presence per answer is the only option that also stops a
same-user process. It needs JavaScript and the `localhost` host, because WebAuthn refuses IP
hosts.

A same-form retry needs the cookie that signed the form's token, so it is possible for at most the
12-hour session. The status page and follow-up replies also require the desk's
journal entry linking the event to this human in this home (7 days, latest 200).
Without that proof the desk cannot confirm submission, even with the event ID.

## Follow-through verification

`tests/test_answer_desk_engine.py` drives real HTTP pairing and form submission through the keyed
channel subprocess, then starts a fresh work engine after an interrupted run. The scripted reasoning
step uses run-bound MCP tools to complete the linked work and record a correlated reply. The test
checks the UI before and after processing, verifies the authenticated original answer, and confirms
that retrying the form creates neither another input nor another work session. Separate cases cover
partial context that leaves the question and work waiting, and an unauthorized request that wakes no
session. Unrelated blocked work stays waiting throughout.

This establishes the transport, recovery and work-engine path on temporary homes. It does not measure
whether a particular model correctly interprets an answer or completes the requested real-world work.
Completed work leaves the shared open-work list, so the page says "no longer open" rather than inferring
whether it was completed or cancelled; its precise disposition remains in the employee's work record.

The status page also reads the newest explicitly correlated employee follow-up using the keyed
`channel event-reply` contract. Only a message whose `in_reply_to` is this inbound event and whose
recipient is the event's authenticated sender is eligible. The page labels the employee and shows
exact escaped text, one reply and at most 4096 Unicode characters at a time; links reach older
replies and the rest of long text using stable scoped reply cursors, even when a new reply arrives.
Counts and character positions make omissions explicit when there are multiple replies or more text. An empty
result is not a promise that no reply will arrive, and an unavailable read is not an empty result.
A recorded reply does not establish delivery or completion. Reading never claims, routes or
acknowledges a message. Lookout's shared status and the body-free `event-status` remain unchanged.

## Paired direct chat v1

Pairing alone does not grant history or compose. Enable each home separately
as described in [the keyed channel contract](channel-contract.md) under
`chat-history` and `chat-send`. The employee ID in shared status must match
the employee returned by the keyed contract. Answer Desk runs those commands;
the client never receives a channel key or a home path.

Under `/api/v1/chat/`, GET:

- `employees`: enabled employees (id, name, route, processing, latest_reply_id),
  even without messages. latest_reply_id is the opaque ID of the newest
  visible employee row in audit order, or null. It is not a read receipt.
  Reset the comparison baseline after pairing or key rotation.
  An employee whose chat can't be read right now is still listed, with
  `unavailable:true` (absent otherwise), latest_reply_id null and route
  `unavailable`: keep what you last knew about them, and don't take the null
  for a new baseline. Their own collections answer 503. An employee whose
  home was moved away is not listed. All reads for this list together get 10
  seconds; whoever isn't read by then is `unavailable` this time. When `synthetics desk setup` started the
  service, its log (`ROOT/answer-desk/logs`) names each home that is
  unavailable or left out, with the error code, at most once an hour.
- `{employee}/timeline`: the same direct message rows and IDs across all
  visible threads, newest audit entry first. To send from this view, use
  thread null for the first message in a batch, then its accepted Desk
  thread for followers. Never infer a target from the latest provider row.
  Card answers are here too, and in no thread (see below).
- `{employee}/threads`: visible conversations (id, channel, title, latest).
- `{employee}/threads/{thread}`: visible messages (id, direction, channel,
  time, parent, kind, text, receipt; optional request_id on Desk human rows).
  A parent is a visible message ID or null. Outside enrolled Desk, images are placeholders.

Treat all IDs as opaque. Render text as plain data. Threads and messages are
newest first. Each collection returns path, cursor, older and up to 100 rows.
Use the same path with `?older={older}` until older is null. Cursors belong
to one session and collection; restart on 409 (changed or evicted snapshot).
Refresh the index and active conversation every two seconds in foreground;
restart pagination on changes. Discard stale responses. Clear cached history
on disconnect, 401 (pair again), 403 (disabled) or 404 (unknown or out of
scope); 503 isn't an empty history.

An employee's route describes delivery **to the human**, not compose.
With no configured route, ordinary outgoing receipts show unavailable. Otherwise
they reflect the stored outcome: pending (including uncertain), failed or
delivered. Delivered isn't read. Fetching history never claims or acknowledges
delivery, and does not create a local route.

For each send attempt GET `{employee}/send` for nonce and token, then POST
JSON to the same URL with the exact loopback Origin and session cookie:

    {"nonce":"…","token":"…","thread":null,"text":"Hello","request_id":"d5467782-925c-4fd0-80c4-b8d1d36a7ba9"}

Use null for a new thread or its visible ID for a reply. Text must be
nonblank, at most 8192 UTF-8 bytes and contain no NUL. A 200 with thread,
id and receipt "accepted" confirms storage only. Refresh immediately.
After a lost response, malformed success or 5xx, show unconfirmed; reconcile
by request_id. Retry only explicitly with fresh authorization, identical
payload and UUID in the same pairing. A changed payload conflicts (409).
A later refusal doesn't disprove a previous write. Use the question inbox
and web approval flow for tracked decisions, not chat.

### Confirm display of a Desk reply

Only after rendering a row with optional `display_ack:true` in the active
conversation, GET `{employee}/display` for nonce and token. POST to that same
path using the send cookie and Origin rules:

    {"nonce":"…","token":"…","id":"opaque message ID"}

A 200 returns id and receipt "delivered". This is client delivery, not proof
of human attention. Explicit replies to Desk roots may show pending or delivered
even without a general route. Never acknowledge prefetches, polling results,
background notifications or hidden rows. Refresh on 404; a repeated confirmation
of the same visible reply is safe with fresh authorization. Never resend chat
text to recover from a failed confirmation.

### Typing in an enrolled Desk

Only on a manifest-pinned server, GET
`/api/v1/chat/employees/{employee}/typing` for a fresh nonce and token per
signal. POST to that same path with the send cookie and Origin rules,
`X-Desk-Nonce` and `X-Desk-Token` headers (one each), and application/json
body containing only `{"typing":true}` or `{"typing":false}`. A 204 has no
body. This requires current compose permission. Never send draft text.
Send true on first edit and refresh at most every two seconds on edits;
send false on submit, switch or three seconds idle. Best effort only:
don't retry old signals or block sending on them.

The employee waits ten seconds from the latest new enrolled send or true
signal, capped at two minutes from the first pending send for that owner.
False neither extends nor bypasses this window. Retries of accepted sends
don't extend it. There is no event or wake from typing alone. These are
admission delays, not response-time guarantees: other work, run limits and
an active session can delay processing further. A run already started does
not absorb later sends. Telegram and other inputs keep their own timing.

### Answering a question on its card

On a manifest-pinned server only. Off unless the home's `desk-chat.json` has
`"owner_answers": true` as well as `owner_questions` and `compose`. This is a
separate permission: reading the questions doesn't allow answering them.
Inbox cards say what they offer: `answer`, `do` (the body starts with `[do] `,
so the card has a Done button) and `approval`. A card asked through `need_open`
also has `need`: `{"id","kind"}`. Its title and `do` then come from the need
(`do` for the kinds `do` and `access`), not from the text.

GET `/api/v1/chat/{employee}/answer` for a nonce and token, then POST
`{"nonce","token","question","text","done","request_id"}`. With `"done": true`
the asker gets "David pressed Done, no text" (the owner's name), or "David
pressed Done and wrote:" and his text. It is never a yes or an approval. His
text is at most 8192 UTF-8 bytes; anything longer is refused with 400. 200
`{"question","receipt":"answered"}` means it is saved and the question closed.
The same request ID and text returns that again. 409: same ID, other text.
410: answered elsewhere or withdrawn, nothing saved. 404: not a question to
this owner. 403: not allowed, or an approval, which has its own route (below).
The permission, addressee and open state are checked in the transaction that
saves the answer. A chat message (`/send`) never answers a question.

A saved card answer is also a row in `{employee}/timeline`, at the time it was
saved, with the POST's `request_id` and `answered`: `{"title","done"}`, the
request's title and whether he pressed Done. `text` is what he wrote, or "Done"
when he pressed it without a note. It shows only while the home shares its
questions (`owner_questions` in both the policy and the manifest), because the
title comes from one. Turning off `owner_answers` stops new answers and keeps
the old ones in view. No row in `{employee}/threads` names it and it takes no
replies, though `threads/{thread}` with the row's own id returns just that row.
It never sets `processing`. Answers given elsewhere, such as Telegram or the
web desk, aren't shown.

### Approving on a card

On a manifest-pinned server only. Off unless the home's `desk-chat.json` has
`"owner_approvals": true` as well as `owner_questions` and `compose`. It is a
separate permission: `owner_answers` doesn't allow approving. `synthetics desk
setup` turns it on, and `--approvals off` turns it off again.

A card for a [Countersign](countersign.md) request that still waits for this
owner then has `request`: `{"id","action","answer_by"}`, and its body leaves out
the lines on how to reply in a message. Without `request`, Desk can't settle it.

1. GET `/api/v1/approval/{employee}/{question}` returns `request`, `prompt`,
   `nonce` and `token`, and stores nothing. If `request` isn't the card's
   `request.id`, the card is out of date: show the new one, don't approve.
2. To approve, the app asks for Touch ID or the Mac password. `prompt` is what
   the owner reads there, after "Synthetics Desk is trying to": `let Ada press
   the button "Sign in" on example.com`. The site is always shown whole. A very
   long name is shortened, and a long plan is given as its number of steps.
   Declining asks for neither.
3. POST `{"nonce","token","request","decision"}` to the same path, `decision`
   being `approve` or `decline`. 200 `{"receipt","text"}`: `approved` or
   `declined`, stored once. Show `text`: after an approval it says what the
   owner has to do for the action to start (go back to the page, then leave the
   mouse and keyboard alone for a minute). The same POST again returns that again.

`request` is a hash over everything the owner was shown and the exact arguments
the action runs with. It is compared again, with the permission, the addressee,
the open state and the expiry, in the transaction that stores the decision. 409
`{"error":"changed","message"}`: answered, taken back, expired or changed since;
nothing was approved, and `message` says which. 409 without `message`: the same
nonce with the other decision. 403: not allowed or a bad token. 404: not a
request to this owner. The decision is stored as the owner's reply (`yes <name>`
or `no`), so Countersign's own rules decide, as for a reply in a message.

The service can't check that Touch ID was asked for: the app does that. See
[Honest limit](#honest-limit).

### Attachments in an enrolled Desk

On a manifest-pinned server only, under `/api/v1/chat/{employee}/`:

1. GET `attachments` for nonce and token. POST raw bytes there with the
   same cookie and Origin rules as send, a single positive Content-Length
   (up to 10 MiB), exact Content-Type, X-Desk-Nonce, X-Desk-Token and
   X-Desk-Upload-ID (new UUID). No transfer or content coding. Optional
   X-Desk-Name is unpadded base64url of a UTF-8 basename up to 160 bytes,
   without slash, backslash, colon or control/format characters.
2. A 200 returns handle, name, mime, size and sha256. Staging alone does
   not contact the employee. Retry the same upload ID with identical
   bytes, name and type in this pairing only. Changed metadata or content
   conflicts (409); 413 includes quota refusal, 415 unsupported content.
3. Use the regular send flow with one extra JSON field, attachment_handle,
   set to the returned handle. Text may now be empty. Consumption and
   message storage commit together. Keep the identical handle on explicit
   send retry; reconcile an uncertain outcome by request_id first.
4. Visible attachment rows have kind attachment, caption in text, and
   attachments containing one metadata object as above with a **different**
   handle. GET `attachments/{handle}` for raw bytes with that read handle.
   Both handle types are opaque 64-character lowercase hex; never log
   them or reuse across sessions. Refresh history after pairing. Verify
   size and digest before use. Keep the caption if download fails. Neither
   download nor preview is a delivery acknowledgment.
5. Offer removal only on the owner's uploads. Warn before confirming:
   **Removing a file from Desk leaves employee workspace copies in place.
   It can't undo what a run already read or sent to the model.**
   GET `remove` for nonce and token; POST JSON {nonce, token, handle} to
   `remove` with the current timeline read handle and same Origin rules.
   A 200 {"receipt":"removed"} confirms removal. Discard cached previews
   and refresh history. On uncertain results refresh before retrying.
   The same row becomes a message with its caption (if any) followed by
   “file removed” on its own line; fetching the old handle returns 404.

Accept UTF-8 text/plain, text/markdown and text/csv without unsafe controls,
application/pdf (header and EOF check only), image/png and image/jpeg
(single macOS ImageIO decode; width + height ≤ 10000, aspect ratio ≤ 20).
For other files, including ones that fail local format checks, send
application/octet-stream. This stays opaque from upload to download:
save only, no inline preview or type inference from name or bytes.
Invalid declared formats are still rejected, not silently converted.
Treat names and content as untrusted data. Never auto-open documents or
use the supplied name as a path. Employee images use the existing outgoing
snapshot rather than reopening the original workspace file.

The employee run gets verified non-image copies in workspace/inbox-media.
Codex ChatGPT login and streaming Claude receive up to four images per run
(≤ 3 MiB each, longest side ≤ 8000). An unavailable input image produces
a chat notice. Supplying CLI input does not guarantee provider acceptance.
Uploaded material may reach the employee's model provider.

Each home charges inbound snapshots and staging against 256 MiB. Unused
reservations expire after an hour, reclaimed on subsequent upload. Bound
snapshots persist until removed; workspace copies use additional space.
Show the JSON message on upload refusal (413 size or storage, 415 type).
Removal unlinks only the private Desk snapshot,
invalidates the handles and releases quota. It doesn't retract the
message, stop in-flight reads, delete workspace files or recall other copies.
This is logical deletion, not secure erasure or isolation from local processes.

Satchel leaves Desk upload bytes and bindings on the original machine. A
restored home retains chat text, not the attached files; resend files needed
for pending work. An archive is not a backup of Desk media.

### Legacy protocol boundary (preparation only)

This distribution still ships the legacy protocol described above. There is no
protected pairing service or supported runtime toggle. The package must identify
itself explicitly as legacy; missing or unknown build markers refuse legacy Desk.
The marker is independent of employee homes, environment and pairing state.

For a nonlegacy build, existing cookies and codes do not work. In addition to
HTTP and CLI refusal, the engine blocks enrolled contracts, Desk chat grants,
channel question reads, and feeds in the lookout: namespace. The entire
lookout-desk credential and any channel with source prefixes overlapping
lookout: are retired for authentication, including backfill and mixed-use keys.
Move unrelated traffic to dedicated credentials and disjoint prefixes before
any future migration. Other channels still operate; their local events do not
become protected owner actions.

This is a compatibility guard, **not isolation**. A writable Python package,
old binary, home, or local auth stamp is not a trust anchor. A future protected
installation needs an independently provisioned runtime, scope and consumer;
loss of its service must leave Desk disconnected, never restore legacy pairing.

The guard stops new ingress, not work already accepted. Pending local sends
can still reach a worker, including attachment delivery and image failure
notices. Before switching installations, stop old writers and explicitly
drain or quarantine their queues; do not import local stamps as trusted
history or let the new consumer act on them.

## Owner groups: delivery and worker turns (off by default)

For disposable integration homes only. Upgrade the server and all workers
together before enabling. A waiting turn is a reserved slot, not a running worker.
The design scopes transcript routing, not an employee's knowledge or
tools. Do not enable for a second human or a non-owner.

Use an enrolled Desk with the exact company owner and at least two
compose-enabled employees. Stop and drain Desk and workers. From the
operator side, call `group_gate.enable(root, pin, owner=..., employees=...)`
with the enrollment manifest digest, independently confirmed owner and
ordered employee IDs. Keep identity, policy and enrollment writers stopped
while enabled. The root publishes answer-desk/groups.json **last**, after
creating a fresh private ledger and matching desk-groups.json grants and
desk-groups/ mirrors at every home. If interrupted, check the marker
before doing anything else. Do not copy, restore or edit grants by hand.

Start the enrolled server. Under /api/v1/chat:

* GET groups and groups/{id}/timeline use the normal newest-first pages.
  Restart from the first page on 409 (even a delivery update can invalidate
  history); bound retries. An absent grant or unverifiable pin can make the
  whole collection unavailable. Never fall back to sending individual DMs.
* GET groups/create for nonce and token, then POST both with request_id
  (UUID), name (1–80 UTF-8 bytes, nonblank) and members (two or more
  distinct enrolled employee IDs). Membership is fixed. Use a new group
  for a different audience; history does not transfer.
* GET groups/{id}/send then POST the same way with request_id, text
  (same limits as DM), and mentions (distinct member IDs, possibly empty).
  No implicit mentions, attachments or client-supplied sender. Both writes
  use the normal session and Origin checks. A 200 returns id and receipt
  "accepted". Reconcile uncertain writes by request_id only within the
  same pairing, grant, operation and target. Changed payload conflicts.
* Delivery is per employee. Delivered means committed at the home, not
  read. After 30 seconds queued becomes slow. Unavailable or failed
  delivery blocks later rows for that member in that group. The server
  retries in order, including after restart; an identical durable copy
  re-acknowledges without inserting another row. Investigate conflicting
  copies rather than deleting history.

Stop and drain before changing policy. Call `group_gate.disable(root)`
under the old policy first. This removes the central marker, not data.
Re-enabling creates a new epoch: old rooms, pending deliveries, tokens
and cursors do not carry over. Logout revokes session access but does
not withdraw already accepted posts. Keep retained databases private.

### What starts an employee turn

Only a human post creates a slot per member. The dispatcher offers one
turn at a time per group, oldest eligible post first. Members must have
received every row through the selected watermark. Mentions go first
among eligible members; starting order rotates with the human post count.
A running slot includes queue time. An attempt expires after 30 minutes;
the dispatcher may retry once. A provider pause or meeting interruption
can spend that retry within the same deadline. Rejected late replies
cannot replace a newer attempt. Retrying can repeat work outside the
ledger, so don't infer exactly-once execution from a single visible reply.

The worker claims a pointer alone, not alongside a DM or another group.
It receives the trigger and up to eight recent rows, with earlier history
available through desk_group_history for that active run. A local Unix
socket serves pages; the worker checks the grant and attempt again.
Return {"reply":"text"} (up to 8192 UTF-8 bytes) or {"reply":null}.
A pass on a mention or malformed output counts as failed. A reply adds a
post and deliveries but no more turns. Ordinary tools and memory remain
available: the transcript boundary is **not** confidentiality isolation.

A group turn isn't given the text of requests the employee opened elsewhere.
Its snapshot leaves out open questions, needs and approvals, and hides what
works wait for; `group_withheld` says so. need_list, docket, outbox_list,
work_list, work_get and the results of the need, question and work_put tools
hide the same text. What the turn asks itself stays readable. Requests from
an earlier turn in the same group are hidden too. Work titles and notes,
memory, conversation history (event_get, event_search, thread_history),
project boards and the shell are not trimmed.
work_put refuses the stand-in "(not shown in a group turn)" as waiting_for, so
it can't replace the stored text.
