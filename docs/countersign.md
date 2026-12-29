# Countersign: guarded actions wait for human approval (#181)

A guarded action (v1: a click, docs/click.md) happens only after the home's human countersigns that one action.
Countersign is the general form of the click's request → answer → act flow. It doesn't add a new authority: it
adds one record per request, a decision written once, an event for every outcome, and (in later slices) cheaper
ways to give the same authenticated answer. Module `synthetics/countersign.py`.

Since the act policy (docs/act-policy.md), a click or app plan that the policy allows writes an approval that is
already `approved` (`decided_by_event` "policy:auto") with no question. A stop's refusal writes one that is
already `declined` (reason `stop_<name>`). Both carry `policy` {mode, stop}. Asking stops use the question flow
below, unchanged.

## The record

Store table `approvals`, written only by engine code (no model tool writes it):

| field | meaning |
|---|---|
| `id` | `approval-<32 hex>` |
| `kind` | the guarded kind: `click`, or `app` (a Deskhand plan, docs/deskhand.md). A new kind is its own reviewed change |
| `subject_id` | the kind's own record (`click-…` or `appact-…`) |
| `action` | the one line the human reads, built from checked values (`press the button "Add to cart" on shop.example`) |
| `args_digest` | sha256 of the canonical JSON of the exact arguments the act will run. The act re-computes it and refuses on a mismatch (`args_changed`) |
| `approver` | the home's `default_human` at ask time |
| `work_id`, `question_id` | the work it blocks (optional) and the engine-made question (mark `approval_id`) |
| `asked_at`, `answer_by`, `use_by` | `answer_by` = ask + answer window; `use_by` = decision + use window (set on approval) |
| `state`, `reason` | `asked` → `approved` / `declined` / `expired` → `used` or `lapsed` |
| `decided_at`, `decided_by_event`, `event_id` | the answer event that decided it (`clock` for a timeout), and the `countersign` event |

Windows: a click has **4 hours** to answer and **10 minutes** from approval to fire (the fire re-checks the page and
the front app). Future kinds default to 24 hours and 30 minutes.

## Decided once

The decision is written when it can first be made, and never changed afterwards:

- **A correlated answer arrives** (the human's reply to that question, Telegram reply or the answer desk). The same
  rules as before apply (C1: the event's `reply_to` is the question; C2: `auth` set, sender is the approver and the
  default human, role `human`; operator and secretary channels never count). Then the kind's text rule: a click
  needs `yes <name>`.
  - An approving reply → `approved`.
  - A clear no (trimmed, case-insensitive `no`, `decline` or `deny`) → `declined`, reason `declined`.
  - Any other correlated reply → `declined`, reason `not_an_answer` ("Can you do it yourself? I am afk"). It is
    final too, but the employee can tell "the human is away" from "no" and decide whether to ask again later.
  - A reply that doesn't count (C1/C2) → `declined`, reason `not_approved`.
- **A plain `yes <name>` when it is the only open ask** (kit-r2 A). A message that isn't a correlated reply
  (no Reply, a Reply to another of the employee's messages, or a late Reply to a closed approval question) is
  bound to an approval question at intake (`Store.feed`) only when all of these hold: the channel is
  key-authenticated, the source is under one of humans.json's `channel_prefixes`, the sender is the home's
  `default_human` with role `human` (all C2 checks are made before binding, so a bound answer can't be declined
  `not_approved`), exactly one click approval of that human is open (state `asked`, its question open and
  addressed to them, not past `answer_by`; other kinds never count), and the text is that ask's `yes <name>`.
  The stored event then carries `reply_to` (that question) and `reply_bound: "sole_open_approval"`, the audit has
  `approval.uncorrelated_bound`, and the answer is decided as a correlated one. With two or more open, nothing is
  bound: a message starting with `yes` gets one fixed reply listing the open requests' action lines and asking the
  human to tap Reply on the one meant (`approval.uncorrelated_ambiguous`; a redelivery sends nothing new). Any
  other text, a wrong name or a bare `yes` binds nothing and stays a plain message. Known limit: with the
  multi-home Telegram router, a plain message reaches only the home the human has selected, so a plain yes sent
  while another manager is selected doesn't bind; a Reply always reaches the asking home.
- **The question leaves `open` without such an answer** (withdrawn → `declined`/`withdrawn`; any record that says
  answered without a correlated answer → `not_approved`).
- **Nobody answers by `answer_by`** → `expired`: the clock tick (`due_events`) withdraws the question in the same
  transaction, which cancels its undelivered outbox message (#182), so a late ask never reaches the human.
- **An approval isn't used by `use_by`** → `lapsed`.

Two answers racing can't both decide: only the first reply answers the open question, and a record that is no
longer `asked` is never decided again.

## Waking

Every decision (`approved`, `declined`, `expired`, `lapsed`) writes one private event, kind `countersign`, sender
`runtime`, with a fixed-template body and no human text:

    approval-… for click-…: approved | declined | declined (not_an_answer) | expired | lapsed

Like `job_exit`, it wakes the linked work even while that work waits on other questions; `woken_by_countersign`
keeps the prior wait (`prior_waiting_for`, `prior_wake_at`, `prior_waiting_question_ids`) for a cheap re-wait. The
other questions stay open. `used` is recorded but not announced: the act's own result says what happened.

## Authority: who approves, and no self-yes

- v1: only the home's `default_human`, and only if that ID is configured as a human sender in humans.json (not an
  operator). Otherwise the ask is refused with a clear error, and no record or question is made.
- The employee can't approve its own request. Approval needs an inbound, correlated (or, as the only open ask,
  engine-bound at intake), key-authenticated event from that human. `question_resolve` and `question_close(event_id)` refuse any question with an `approval_id`; no model
  tool writes `approvals`; `question_ask` can't set `approval_id`; the employee's own messages are outbound and
  never answer a question.
- Honest limit (as docs/click.md): every home runs as one OS user. The boundary is the channel key not being in the
  session, not the filesystem.

## The snapshot

`approvals` lists open requests (`asked` or `approved`) with `id`, `kind`, `action`, `state` and `answer_by` only.
No arguments, tokens or digests. It is left out when there are none.

## Answering from the answer desk (s2)

`channel question` (the desk's keyed read) carries `approval` for an approval question whose record is still
`asked`: `id`, `kind`, `action`, `answer_by` and `approve_text`, the exact reply that approves it (`yes <name>` for
a click). Any other question has `approval: null`. The desk page for it shows the action, the answer-by time and two
buttons, **Approve** and **Decline**, plus a context box ("ask back", the question stays open). It has no "send as
the answer" box, so typed text can't decline by accident; the desk refuses a typed answer to an approval question.

Approve sends `approve_text` and Decline sends `no`, read from `channel question` at the press, as the correlated
answer (`question_id`, `source` `lookout:desk`, sender the question's `to`). The form's own fields never become
the reply. Countersign then decides exactly as for a typed reply: C1/C2 and the kind's text rule are unchanged, and
the desk decides nothing. A form already on record (same nonce) is never sent again: pressing it again goes to its
status page, and pressing the other button on it is refused, so an answer can't be switched.

**The buttons help only at the Mac where the desk runs (F3).** The desk is a local page on `127.0.0.1`; it is not
a phone one-tap. From a phone, the human taps Reply on the ask and sends `yes <name>` (v1 keeps the named form for clicks,
ruling c) or `no`; a plain `yes <name>` without Reply also counts when it is the only open ask (above).

The Desk app can also carry the owner's decision, after Touch ID or the Mac password, when the home's
`owner_approvals` is on (docs/answer-desk.md, "Approving on a card"). It sends the same `approve_text` or `no`.

Lookout shows an approval ask as one: the Docket item carries `approval` (`kind`, `action`, `answer_by`; no
arguments or digests, F4), Needs-you reads "asks you to approve: <action> … answer by …" with an "Approve or
decline here" desk link, and the employee page's Docket table marks it **approval**.

## Standing grants for test clicks (s3)

So that a test run doesn't page the human for every press, the owner can approve some clicks in advance.
`synthetics countersign grants set --file F` (owner-only: a session is refused `owner_only` and audited) validates `F`
and writes `<home>/countersign.json` at 0600:

```json
{"grants": [{"id": "fixture-local", "kind": "click", "host": "127.0.0.1", "names": ["Add to cart"],
             "until": "2026-12-04T18:00:00Z", "max_uses": 20}]}
```

Every key is required and nothing else is allowed. `kind` is `click`; `host` is one of `GRANT_HOSTS`: a loopback
host (`127.0.0.1`, `localhost` or `[::1]`, the fixture on this Mac) or `the-internet.herokuapp.com`, the public test
site the owner cleared for test clicks (2026-12-07). The list is in code, not in the file: another host takes a
reviewed change, and a file naming any other host is invalid as a whole; `names` are control names, compared after
the same normalization as `yes <name>`; `until` is an ISO time with a timezone, at most 7 days ahead; `max_uses` is 1 to 100; ids are unique.
`countersign grants show` (read-only, sessions too) says whether the file is valid and lists each grant with its
uses so far; `countersign grants clear` (owner-only) removes it. Both owner writes are audited
(`countersign.grants_set` with the ids, `countersign.grants_cleared`). Satchel never archives `countersign.json` (`docs/satchel.md`): a
restored or moved employee has no standing grants until the owner runs `grants set` on the new host.

When a `screen_click_request` passes every check that would otherwise lead to a question (not a `DENY_WORDS` name,
Noteling's guard `safe`, one exact match, a `default_human` configured, no other open request) and a grant covers
it (same kind, the page's host exactly equal to the grant's host, so `www.` or longer look-alikes ask, the name
listed, before `until`, uses left), the approval is written already `approved`, with `decided_by_event` `grant:<id>` and `granted` `<id>`. No question, no
message and no `countersign` event are made; the tool result says `granted: <id>`, and the click row in Lookout
carries `granted`. The match and the count happen in the transaction that saves the approval, so two asks can't
both take the last use. A granted approval counts as a use whether or not it is pressed, and is then used or
lapses (10 minutes, with its `countersign` event) exactly like an answered one; the act still re-checks the
argument digest, the page and the front app.

Anything a grant doesn't cover asks as before. A missing, unreadable or invalid file grants nothing (fails closed).
A grant never covers a `DENY_WORDS` name or a guard other than `safe`, because those are refused before any grant
is read. Honest limit, as above: the file is the owner's, but a process of the same OS user could write it; the
boundary is the session's rule (and the owner-only CLI), not the filesystem.

### App grants (slice B)

Two more grant kinds cover Deskhand plans (docs/deskhand.md): `app_press` and `app_type`, with the keys `id`,
`kind`, `app`, `until`, `max_uses` (no `host`, no `names`). `app` is one of `GRANT_APPS` in code (v1:
`calculator`); the labels and characters allowed are the app's policy in code, not the grant's. A plan is granted
only when every kind of guarded step it has is covered (a press needs an `app_press` grant, a type an `app_type`
grant), each for the same app, unexpired and with uses left; the approval then records `granted` (the first) and
`grants` (all of them), `decided_by_event` `grant:<id>+<id>`, and the plan takes one use of each. A plan with no
press and no type always asks. Owner order (ruling B1): the first live plan is approved by one reply; an app grant
is proposed to the owner only after that run passed.

## Out of v1

Harness permission prompts, `authority.owner_only` paths, outbound message holds (#14), purchase/send kinds
(`DENY_WORDS` stay refused whatever the answer), Telegram inline buttons, editing arguments at approval time (a
changed action is a new request), per-kind approvers and two-person approval.
