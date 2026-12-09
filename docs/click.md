# Click (stage 2): one approved, named click

An employee asks to press **one named control** on the human's front browser page. It is pressed only after the
home's default human explicitly approves **that exact control**, and at most once. Code: `synthetics/click.py`.
Design: Rowan's P0 (realworld/click-P0, SHA256SUMS ab76386f), approved with conditions by Codex
(management/realworld/click-P0/review.md, owner-decisions.md). David's go: event-bcf48896.

**Slice status.** P1 (this code) is the engine only. Noteling's `--click` mode doesn't exist yet: it is P2, a
Noteling release ≥ 0.10.6. Until then the real launcher refuses to start Noteling (`noteling_too_old`, nothing
launched; 0.10.5 doesn't know `--click`, and an unknown flag would start the full app), so only the test reader
can answer. The live click (P3) waits on David's next sitting.

**Act policy.** By default a home's act policy (docs/act-policy.md, `act-policy.json`) decides each click with no
question: most go ahead at once, pay words are refused, and sign-in/password (and other confirm-class) controls ask as
described below. The question flow on this page is what mode `ask` (the owner's revoke) and the asking stops use.

## Opt-in (off by default)

The tools are offered only in a home whose `<home>/click.json` is `{"enabled": true}`. This is separate from
`glance.json`. The operator or manager writes it; a missing, unreadable or different file means off, the two tools
are left out of `tools/list`, and a call is refused as an unknown tool.

Honest limit: every home runs as the same OS user, so a process of that user could write the file. The file is an
off switch, not a security boundary. The boundary is the approval rule below, which needs an authenticated reply
from the human through a registered channel key the session doesn't hold.

## The two tools

`screen_click_request {name, why, role?, app?, work_id?}`

1. Values are checked as Glance checks them (nothing may start with `-` or contain control characters, `role` is
   an accepted kind word or AX role, sent to Noteling as the AX role; see docs/glance.md, `app` is a bundle ID), plus `why`: one line, at most 200 characters.
2. **Irreversible-looking names are refused outright, whatever any answer would say** (v1, Codex's call, not
   David's limit). Whole words, any case: Noteling's `IrreversibleGuard.confirmWords` (send, submit, pay, purchase,
   buy, checkout, confirm, delete, remove, discard, sign, approve, reject, publish, post, transfer, unsubscribe,
   reply all) plus order, book, donate, subscribe, place, reserve, agree, accept, check out. Noteling isn't launched
   and nothing is asked.
3. One live request per home (`request_open`).
4. Noteling `--click NAME [--role R] --prepare --json --token T [--app B]` checks the control. Refused, with no
   question, unless: match `exact`, count 1, unique, visible, enabled, no sheet open, Noteling's guard class `safe`
   (a `confirm` or `forbidden` class is refused too), and both opaque tokens present. `T` is a fresh random
   per-request key; Noteling returns `page_token` and `hit_token` as HMACs under it, so the URL path and DOM ids
   never leave Noteling.
5. The **engine** asks the home's `default_human` (humans.json) one tracked question in a fixed form, naming the
   employee, the kind of control (always the kind word, e.g. "button", even when the employee asked with
   `AXButton`) and name asked, the site's host, the why, the reply that allows it ("tap Reply on this message and send: yes <name>"), and the
   windows. The question is marked `click_id` and `approval_id`: since #181 the request is a Countersign
   approval (docs/countersign.md), decided once when the answer arrives. An employee's own `question_ask` never
   creates one.
   On a loopback page (`127.0.0.1`, `localhost`, `[::1]`) or on `the-internet.herokuapp.com` (the public test
   site), an owner-written standing grant can approve the request at this step instead, with no question
   (docs/countersign.md "Standing grants"; the result says `granted`).

`screen_click {request}` reads the decided approval and fires only when **all** of these hold (Countersign
applies the first three when the correlated answer is recorded, from records only, and never changes the decision
afterwards):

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
  once: it refuses when the page or control changed (`page_changed`) or the browser isn't frontmost (`not_front`).
  The stored role is mapped to its AX role at fire time; a stored role that is no longer accepted (e.g. a word
  asked before the mapping) is never sent raw: the request ends `failed` with reason `bad_role` before the
  compare-and-set, and nothing is launched.

## States

| state | meaning |
|---|---|
| `refused` | checked and refused before any question (reason says why; `no_human` when the home has no default human or it isn't configured as a human sender), or at the fire when the arguments changed (`args_changed`) |
| `asked` | the question is out; `screen_click` says `waiting` until it is answered |
| `declined` | answered with anything but `yes <name>` (`declined`), or the answer doesn't count (`not_approved`). The approval record (and its `countersign` event) says which: a clear `no`/`decline`/`deny` is `declined`, any other reply `not_an_answer`, and a withdrawn question `withdrawn` |
| `expired` | outside the 4-hour/10-minute windows. The clock tick settles it (Countersign `expired` or `lapsed`): an open question is withdrawn in the same transaction, so it leaves the human's Docket and its undelivered message is cancelled (#182), and a `countersign` event wakes the linked work at once, even while it waits on other questions (`woken_by_countersign` keeps the prior wait). An abandoned request is also settled before the next request and at the start of every session. A request whose approval is already decided (its question is gone or withdrawn) is settled at once. Requests asked before #181 (no `approval_id`) keep the older rules. A clicks row that can't be read is skipped and counted (audit `click.expire_skipped`); if settling fails at session start, the session still runs and the engine writes `click.expire_failed` {error class} |
| `firing` | the one fire is in progress |
| `done` | pressed (`result.pressed`, `result.changed` as Noteling saw it) |
| `failed` | Noteling refused or couldn't start, or the stored role is no longer accepted (`bad_role`); nothing was pressed (`page_changed`, `not_front`, `busy`, ...) |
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
