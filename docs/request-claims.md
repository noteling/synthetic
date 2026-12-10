# Who's on it: one follow-up per human request (claim C1, same host)

When a human's request reaches several employees, only one of them should send the outward follow-up. In real
use at a company, a manager employee and a developer employee both sent the same follow-up to one human request
at the same moment. C1 makes that impossible for employees on the same host. C2 carries the same claim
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

Advisory: there is no lock across hosts, and only the outward follow-up is gated. A human's words always
reach every addressee; each employee may still do its own non-outward work on the request.

## Across hosts (C2)

A company names one **claims coordinator** in its relay client config (`claims_via`, an employee ID). The
coordinator's host ledger is the one ledger for the company's human requests. The relay client tells each home who
it is on every pass (`channel claims-via`, feature `request_claim`, channel-contract.md §4.4). With no coordinator
set, nothing hops: each host's own gate (above) is all there is. `synthetics doctor` notes this (`claims_via_unset`,
info) on a home that has the relay client's channel record but no coordinator, because two hosts can then both
follow up one shared request.

- **On the coordinator's host:** the gate works as above, and a follow-up to a request no colleague here received
  is still *recorded* as a claim (never refused for that), so a claim from another host later finds it taken.
- **On any other host:** a follow-up to a human request waits in the outbox (`awaiting_claim`; no channel lists or
  claims it). This applies to every request, not only ones shared here, because only the coordinator can know that
  another host received it too. A local claim is still taken first; if a colleague here holds it, the send is
  refused at once, as above. The client sends a `claim` (the request's keys and the time it arrived, never the
  words) to the coordinator, whose home records the claimant as having received it and runs the same claim:
  - **granted:** the follow-up is released and sent (usually one or two client passes, about 1-2 minutes at a
    1-minute timer);
  - **held_by:** the follow-up is cancelled and never sent. The employee gets one notice: "<holder> is on it, so
    your follow-up … was not sent", with the same advice as a refusal. Its stand-down is logged
    (`held_by_remote`), and the host's ledger shows the remote holder.
  - **no answer** within the client's wait (`claim_wait_seconds`, default 600): the follow-up is released and
    marked `claim_unconfirmed`. A follow-up is late, never lost. Once a claim has timed out, the client treats
    the coordinator as **known silent** (its host may simply be asleep): later follow-ups still send their claim
    but are released at once, until the coordinator answers again (synthetics-relay docs/client.md).
- Hand-off works only between homes on the coordinator's host. `request_hand_off` refuses ("… hand-off across hosts
  isn't supported yet") when the holder, the coordinator or the new holder is on another host; nothing is recorded.
- A remote claimant's `seen` row and every claim the coordinator records fall under the same 7-day prune as C1's rows.
- **Team-ask legs (C2b):** a remote member's relay client claims the ask from the asker's home before it feeds the
  leg (`channel ask-claim-in`), so a remote member never starts while a local member holds the ask, and the reverse.
  An asker host that stays silent for the client's `claim_wait_seconds` doesn't freeze remote members: the leg is
  fed with `claim_unconfirmed` noted (synthetics-relay docs/client.md).
- A team ask keeps its own claim in the asker's project log. The two claims are separate: a human request that
  also became a team ask has a follow-up (this claim) and an answer (the ask's claim), and neither blocks the
  other.

The relay sees only keys (sha256), message IDs, employee IDs and times in a claim, never a body.

## Fallback rule

Where no claim applies (a miss above, or no `claims_via` across hosts), the tie-break in roles/manager.md and
roles/developer.md decides: the manager among the addressees follows up or names who's on it. When two managers
are both addressed (for example Quill and Codex), "the manager" is ambiguous: the company names one as its
`claims_via` coordinator, and whoever claims first then holds the request across hosts. Without it, the human names
one, or the managers agree between themselves before either sends.
