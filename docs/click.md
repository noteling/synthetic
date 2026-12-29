# Click: one named browser or Zoom control

An employee requests **one named control** on the front browser page. Synthetics
checks the home's act policy and records the decision. Noteling presses at most
once. Receipts identify the backend (`noteling`) and route (`browser_control`).
There is no fallback to Deskhand or a coordinate click.

**Requires Noteling ≥ 0.10.38** for both prepare and fire. An older or unreadable
version returns `noteling_too_old` without launching. Browser reads are unchanged.

If Noteling reports exit 12 `app_ambiguous`, more than one copy of the
app is running. Stop rather than choosing a process or retrying. Fire
requires explicit `pressed=false` to report refusal instead of unknown.

**Act policy.** By default a home's act policy (docs/act-policy.md, `act-policy.json`) decides each click with no
question: most (including send and submit) can go ahead after idle, pay words are refused, and sign-in/password (and other confirm-class) controls ask as
described below. The question flow on this page is what mode `ask` (the owner's revoke) and the asking stops use.

## Native Zoom controls (#300)

Use the same opt-in and two tools below. For example, request
`{"name":"Mute","app":"us.zoom.xos","why":"Mute my microphone for this meeting."}`
then pass its request ID to `screen_click` after approval. Name only a button the
task explicitly requests. The provisional English labels (not yet live-verified) are **Mute**, **Unmute** and
**Leave Meeting**. Never substitute End Meeting for All or press a nearby control.
If the button is missing or different, stop. A press receipt is not proof of
audio state or departure. When Noteling reports `pressed=true`, the request
is spent. Neither that report nor `changed=false` tells you whether Zoom
reacted. Never press again to check. Before reporting
a mute state, independently verify it (for example, check for the opposite
button in the same Zoom window); otherwise report only what Noteling returned.

Internal callers can use `click.zoom_press_receipt(store, request)` to read
a recorded Zoom press report (name, pressed, changed, exit, hit_token), otherwise
`None`. The opaque prepared hit token is scoped to this request. Keep it
internal: it cannot identify a meeting or match a subsequent request.
A historical receipt does not establish current state or authorize a retry.

Both phases require Noteling ≥ 0.10.40. Prepare must identify the Zoom bundle
and one exact visible enabled AXButton with the requested label. Approval binds
the bundle, name, role and tokens; the receipt route is `zoom_control`. The
normal policy stops still apply, with no standing browser grants. Unmute always
requires an explicit request and human approval, even in auto mode. Both calls pass
`--require-front`; exit 9 means stop, not retry. Fire also requires the usual idle guard. Exit 7 is terminal; only an explicit
unspent `user_active` receipt (10) allows the same request to be tried later.

**Capture requires a verified disclosure post + readback first.** A send attempt
is not a receipt. If the disclosure cannot be read back in the meeting chat,
do not capture. These controls do not post, read chat or start capture.

## Opt-in (off by default)

The tools are offered only in a home whose `<home>/click.json` is `{"enabled": true}`. This is separate from
`glance.json`. The operator or manager writes it; a missing, unreadable or different file means off, the two tools
are left out of `tools/list`, and a call is refused as an unknown tool.

Honest limit: every home runs as the same OS user, so a process of that user could write the file. The file is an
off switch, not a security boundary. When a question is required, it needs an authenticated reply
from the human through a registered channel key the session doesn't hold.

## The two tools

`screen_click_request {name, why, role?, app?, work_id?}`

1. Values are checked as Glance checks them (nothing may start with `-` or contain control characters, `role` is
   an accepted kind word or AX role, sent to Noteling as the AX role; see docs/glance.md, `app` is a bundle ID), plus `why`: one line, at most 200 characters.
2. In explicit ask mode, **irreversible-looking names are refused outright, whatever any answer would say** (v1, Codex's call, not
   David's limit). Whole words, any case: Noteling's `IrreversibleGuard.confirmWords` (send, submit, pay, purchase,
   buy, checkout, confirm, delete, remove, discard, sign, approve, reject, publish, post, transfer, unsubscribe,
   reply all) plus order, book, donate, subscribe, place, reserve, agree, accept, check out. Noteling isn't launched
   and nothing is asked.
3. One live request per home (`request_open`).
4. Noteling `--click NAME [--role R] --prepare --json --token T [--app B]` checks the control. Refused, with no
   question, unless: match `exact`, count 1, unique, visible, enabled, no sheet open, Noteling's guard class `safe`
   (auto mode also accepts `confirm` for policy evaluation, never `forbidden`), and both opaque tokens present. `T` is a fresh random
   per-request key; Noteling returns `page_token` and `hit_token` as HMACs under it, so the URL path and DOM ids
   never leave Noteling.
5. Auto mode applies the policy above. If a question is needed, the **engine** asks the home's `default_human` (humans.json) one tracked question in a fixed form, naming the
   employee, the kind of control (always the kind word, e.g. "button", even when the employee asked with
   `AXButton`) and name asked, the site's host, the why, the reply that allows it ("tap Reply on this message and send: yes <name>"), and the
   windows. The question is marked `click_id` and `approval_id`: since #181 the request is a Countersign
   approval (docs/countersign.md), decided once when the answer arrives. An employee's own `question_ask` never
   creates one.
   In explicit ask mode, on a loopback page (`127.0.0.1`, `localhost`, `[::1]`) or on `the-internet.herokuapp.com` (the public test
   site), an owner-written standing grant can approve the request at this step instead, with no question
   (docs/countersign.md "Standing grants"; the result says `granted`).

`screen_click {request}` reads the decided approval and fires only when **all** of these hold (Countersign
applies the answer checks only for approvals requiring a question; grants and automatic decisions need no reply):

- The request's own question has status `answered` through a **correlated** reply: the answer event's `reply_to`
  is that question (Telegram reply or the answer desk). `question_resolve` and `question_close` with an `event_id`
  refuse click questions outright (Codex C1), and `screen_click` re-checks the event's `reply_to` itself, so a
  model can never bind an unrelated "yes" as the approval. A proxy answer never counts. The one exception is made
  by the engine at intake, not by any tool: the human's authenticated plain `yes <name>` (no Reply) is bound when
  this is the only open click approval (docs/countersign.md, "A plain `yes <name>`"); with two or more open it
  binds nothing and the human is asked to Reply.
- The answer is a message from the home's `default_human`, with non-null `auth`, and its role is `human`: operator
  and secretary channels (for example a desktop relay) never count, even when the sender field says the human
  (Codex C2).
- The text reads `yes <name>`: case and spacing are ignored, and so is punctuation the human adds (`Yes, add to
  cart!`), but every punctuation mark or symbol **in the name** must be typed, in order (`yes C` doesn't approve
  `C++`; curly and straight quotes count as the same). Anything else (`no`, a bare `yes`, another name)
  **declines, finally**. A new click needs a new request.
- **Limits:** the answer came within **4 hours** of the ask (#181 ruling b; was 30 minutes), and the fire starts
  within **10 minutes** of the answer. The fire still re-checks the page and the front app, so a late answer can't
  press a changed page.
- The arguments that will run hash to the approval's `args_digest`; otherwise the request ends `refused` with
  reason `args_changed` and nothing is launched.
- Compare-and-set `asked → firing` inside one write transaction. Exactly one caller gets past it. Then Noteling
  `--click NAME --fire --json --token T --expect PAGE,HIT --named-approval NAME --require-front` presses at most
  once: it refuses when the page or control changed (`page_changed`) or the browser isn't frontmost (`browser_behind`, which can be tried again).
  The stored role is mapped to its AX role at fire time; a stored role that is no longer accepted (e.g. a word
  asked before the mapping) is never sent raw: the request ends `failed` with reason `bad_role` before the
  compare-and-set, and nothing is launched.

## When someone is using the Mac

For automatic policy approvals the engine first checks for a minute of idle time
(`not_idle` means wait). For **all** approvals the launcher adds `--quiet-for 60`
on fire, not prepare. This runtime idle check is separate from the approved target
arguments. Noteling 0.10.38 checks again after reading the page, before spending
the token. Input during the later element lookup can still race the press.

Only a clear pre-spend yield (exit 10, `ok=false`, `user_active`, `pressed=false`)
can release a fire claim. If still `asked`, retry **the same request** after idle.
The token, approval and deadline do not change. The same holds in a browser when
Noteling finds it isn't the frontmost app (exit 9, `not_front`, nothing pressed):
the request stays `asked` with reason `browser_behind`, because approving in Desk
puts Desk in front. In Zoom exit 9 stays final. Do not retry a guard refusal
(exit 7), spent token, timeout or ambiguous result. If Noteling reports input
after token spend (exit 6, `user_active_after_spend`, `pressed=false`), nothing
was pressed but the request is final. Read again and prepare a fresh request.

## States

| state | meaning |
|---|---|
| `refused` | checked and refused before any question (reason says why; `no_human` when the home has no default human or it isn't configured as a human sender), or at the fire when the arguments changed (`args_changed`) |
| `asked` | awaiting approval or ready to fire; `waiting` means an answer is outstanding |
| `declined` | answered with anything but `yes <name>` (`declined`), or the answer doesn't count (`not_approved`). The approval record (and its `countersign` event) says which: a clear `no`/`decline`/`deny` is `declined`, any other reply `not_an_answer`, and a withdrawn question `withdrawn` |
| `expired` | outside the 4-hour/10-minute windows. The clock tick settles it (Countersign `expired` or `lapsed`): an open question is withdrawn in the same transaction, so it leaves the human's Docket and its undelivered message is cancelled (#182), and a `countersign` event wakes the linked work at once, even while it waits on other questions (`woken_by_countersign` keeps the prior wait). An abandoned request is also settled before the next request and at the start of every session. A request whose approval is already decided (its question is gone or withdrawn) is settled at once. Requests asked before #181 (no `approval_id`) keep the older rules. A clicks row that can't be read is skipped and counted (audit `click.expire_skipped`); if settling fails at session start, the session still runs and the engine writes `click.expire_failed` {error class} |
| `firing` | the one fire is in progress |
| `done` | pressed (`result.pressed`, `result.changed` as Noteling saw it) |
| `failed` | Noteling refused or couldn't start, or the stored role is no longer accepted (`bad_role`); nothing was pressed (`page_changed`, `busy`, ...) |
| `unknown` | a fire started but never finished (timeout, crash, any unexpected reader error, `firing` older than 2 minutes). **Never retried**: the employee tells the human and may glance |

Every later `screen_click` on a used request answers `already_used`.

## Where things persist

| Where | What |
|---|---|
| Store table `clicks`, audit log (`click.*`) | asked name, role, browser, why, host, state, reason, question ID, guard class, find summary (match, count, unique, visible/enabled), result codes, and the per-request key and opaque tokens. Never a hit's label, frame, URL path or DOM id |
| The question and its outbox message | the fixed-form body above, which names the host (owner-decisions Q6) |
| `<home>/shared/status.json` → `clicks`, Lookout `/e/<home>` "Recent clicks" | the newest 5 without key, tokens or why |

## Who presses vs who approves

The approval gate is the engine's and doesn't depend on who presses. `click.reader` is the actor (today a second,
background Noteling instance launched like Glance). If the employee later gets its own OS-level identity (its own
account or machine, David's longer direction), that replaces the actor; the gate stays in front of it.

## Sharing a Noteling launch (internal)

Inside one synchronous operation, use `with click.LaunchReader().session():` around adjacent
`glance.screen_glance`, `click.screen_click_request` and, only when approved, `click.screen_click`
calls. These are still separate tool decisions. The scope does not approve a request or verify
the effect of a press. Standalone calls do not start a session.

Never nest scopes, hand a reader to another thread, yield to an event loop, or keep the scope
open for a human, another model turn or a delayed retry. The host lock runs from the first
session command through cleanup. Asking for approval, returning a pending approval or waiting
for Glance's spaced retry closes the stream early. Subsequent calls use single launches.

The caller tries the session protocol from Noteling 0.10.45 onward. It uses private FIFOs and
expects one flushed JSON line per command in order. On a known bound, it switches to single
launches. A lost read or prepare can use a single launch too. Once any fire bytes were sent,
a missing or ambiguous receipt means unknown, never a second launch for that fire. Closing
the input signals EOF; on timeout the caller can reap the open wrapper, not independently
confirm that the native app exited.

Noteling rejects `--ensure`, nested `--session` and `*-stdin` options with exit 2 for
that line only. The native session exits 0 at EOF or 15 on a signal or a limit
(30 seconds idle, 120 seconds total, 50 commands). The reason goes to stderr,
which we discard. Neither the reason nor the wrapper's exit status is a command receipt.
