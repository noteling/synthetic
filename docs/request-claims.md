# Who's on it: one follow-up per human request (claim C1, same host)

When a human's request reaches several employees, only one of them should send the outward follow-up. In real
use at a company, a manager employee and a developer employee both sent the same follow-up to one human request
at the same moment. C1 makes that impossible for employees on the same host. C2 (later) carries the same claim
across hosts through the relay.

Module `synthetics/requestclaims.py`; design P0 r0 with Codex's rulings c1-c7 and c3b (12-10).

## One request

Every authenticated message from a configured human (humans.json `senders`; never an operator, secretary or
board input) gets up to two keys when a home receives it:

- **K1, the same provider message:** `source`, thread and `external_id`. Two homes that read one provider
  conversation must feed it with the same `source` and the provider's own message ID (channel-contract.md §3).
- **K2, the same words:** the sender and the normalised body, matched only within **10 minutes**. Normalising
  case-folds, collapses whitespace, drops leading `@name` / `for x` addressing and strips trailing punctuation.
  A body shorter than 12 characters after normalising gets no K2 key, so "ok" or "status?" never coordinates.

A request is **shared** once a second employee on the host has received it. Only shared requests are gated.

Known misses (the fallback rule below covers them): paraphrases ("follow up with Acme" / "ping Acme again"); a
request inside a longer or forwarded message; copies sent more than 10 minutes apart; two adapters that read one
conversation under different `source` names and also change the words. A false merge (the same text sent twice on
purpose within 10 minutes) is harmless: only the follow-up is coordinated, and the holder still answers.

## The gate

`message_send` and `question_ask` claim the request before the row is queued when the message is an outward
follow-up:

- **Route A:** `in_reply_to` names the shared request's event, and `to` is not a colleague (the human, or a third
  party such as a customer address).
- **Route B:** `to` is the request's sender, with no `in_reply_to` to an unshared request, and exactly one shared
  request from that sender is among this session's events. With none, or with two or more, nothing is gated.

A message to a colleague (an employee ID, or a roster name that resolves to an employee) is never gated, nor is a
message to the current holder, a team-ask pass, or a reply to a request only you received.

The claim is taken in one `BEGIN IMMEDIATE` transaction:

| The request is | Result |
|---|---|
| free, or already yours | claimed (lease 30 minutes); the queued row makes it `followed_up` |
| held by a colleague with a live lease, or followed up by a colleague | **refused**: "<name> is on it…", with `held_by {employee, name, since, until, state}` |
| claimed by a colleague whose lease ran out with nothing sent | taken over; the ledger logs `lease_lost` for the old holder |

A followed-up request never expires: only its holder sends more. Refused? Send your news to the holder as an
ordinary message, or ask the holder to hand it to you.

## Tools

- `request_claim(event_id)`: claim early, before long work, so colleagues see you are on it.
- `request_stand_down(event_id, reason)`: leave it to the holder, on the record. The holder can't stand down; it
  hands off instead.
- `request_hand_off(event_id, to_employee)`: only the holder. The new holder (an employee who received the request,
  or one on the company roster) gets a fresh lease and keeps the state, so after a follow-up it may follow up
  again. The old holder is refused from then on. There is no override flag.

When a session ends, every shared request among its events that this employee received but doesn't hold gets a
stand-down with reason `session_ended_not_holder`, once. Nothing is silent.

## What people see

- **Employees:** each event of a shared request carries `request {state, holder, holder_name, until, shared,
  seen_by, stood_down}` in the snapshot, so a session sees who is on it before writing anything.
- **The human:** Lookout's overview has a "Who's on your requests" section for the last 24 hours: sender,
  channel, when it arrived, who is on it or followed up, and who stood down. Never the body.

## The ledger

One host file, `<host root>/requests/claims.sqlite3` (the host root is the parent of every home, beside
`projects/`), 0600 in a 0700 directory, WAL. Tables `seen`, `claims` and `log` hold keys, IDs and times only,
never a body. Every open prunes rows older than 7 days. A home records `seen` after a feed commits and again
when a session starts, so a failed write at feed time is repaired; failures are audited
(`request.seen_failed`, `request.end_failed`) and never block the feed or the session. Claims and refusals are
audited as `request.claimed`, `request.refused`, `request.stood_down` and `request.handed_off`. The ledger is
host state, not part of any home: Satchel doesn't archive it (docs/satchel.md).

Advisory: there is no lock across hosts in C1, and only the outward follow-up is gated. A human's words always
reach every addressee; each employee may still do its own non-outward work on the request.

## Fallback rule

Where no claim applies (a miss above, another host before C2), the tie-break in roles/manager.md and
roles/developer.md decides: the manager among the addressees follows up or names who's on it. When two managers
are both addressed (for example Quill and Codex), "the manager" is ambiguous: the company must say explicitly
which one follows up, as C2's `claims_via` setting will. Until then, the human names one, or the managers agree
between themselves before either sends.
