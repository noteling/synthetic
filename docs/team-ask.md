# Team ask ("@here")

One question to a whole project team, answered once. Asked by David on 12-08 ("send question to all Synthetics on
the computer for help"); design P0 r0 with Codex's rulings u1-u6 and additions v1-v3 (12-09). Slice T1 is
the engine on one host. T2 (below) reaches members on other hosts through the relay. T3 (a human "@here" adapter)
comes later.

## Who is asked

Every employee holding any grant on the project (read, post or write), minus the asker, fixed when the ask is
made. The asker needs a post grant. A human asks through the home that receives their words: that home calls
`team_ask` with `origin_event` set to the human's event and relays the answer back.

## How it runs

The ask and everything that happens to it are entries in the project log (`ask`, `ask_claim`, `ask_pass`,
`ask_answer`, `ask_close`), so every home on the host sees the same state, and each step is one `BEGIN IMMEDIATE`
transaction.

1. Each member home gets one input (source `board:<project>`, so Board rules hold: never a human's words, never
   captured, no limit bypass). The input never starts or joins a session by itself.
2. Before a session starts, the engine claims the open asks among its inputs (lease 30 min). Only one home wins a
   claim; the others' inputs stay held and cost nothing. A claim made when no session then starts is given back.
3. The holder answers (`team_answer`), or passes with a reason (`team_pass`). A session that ends still holding
   the ask passes it with reason `session_ended`; a session the model never ran (meeting yield, provider refusal)
   gives it back without a pass. The lease only matters when the engine itself died.
4. A member that passed is never asked again. When every member has passed, the ask closes and the asker gets
   "nobody could answer" as its answer.
   A member may hold a grant without having a home on this host (a grant can name any employee ID). Such a member
   never claims or passes, so once the ask is 30 minutes old (one lease) the asker's home records it as passed
   with reason `not_on_this_host`. Before that, or while it holds a live claim, it is left alone, so a leg routed
   to it from elsewhere still has time to claim. "On this host" means a sibling home whose engine has published
   the member's ID in `shared/status.json` (the file Lookout reads). An employee whose engine has never run on
   this host therefore counts as not here.
5. Once answered (first answer wins; later ones are refused with `already_answered`), every other member's input
   is consumed with no session.

The next holder's snapshot (`team_asks_held`) lists the earlier pass reasons. The asker's question record (to
`team:<project>`) shows who holds the ask and how many passed, on Lookout too; those updates never wake anyone.
The answer reaches the asker as an answer (urgent) and wakes the work linked with `work_id`.

## Across hosts (T2)

A member whose home is on another host is reached through the asker's relay client, as one *leg* per member
(channel feature `team_ask`, docs/channel-contract.md §4.3). The asker's project log stays the only ledger: the
client records each leg it sent, and brings back the member's answer or pass, which the asker's home records for
that member. Only the members the client routes get a leg; nobody else gets the text.

- The remote member gets the ask as an ordinary message. Replying answers it. `team_pass` with `event` passes it
  with a reason; that pass travels as a structured pass, never as text, so a reply from a home without the
  feature is always an answer.
- A member that was sent a leg is never counted `not_on_this_host`; its reply decides. If the relay can't deliver
  the leg, it counts as passed with reason `leg_failed`.
- A member the client routes (the latest `asks-out --member` list, kept in the asker's home) is never counted
  `not_on_this_host` either, even before its leg is recorded, so a slow or stopped client doesn't cost a remote
  teammate the ask. The wait still ends: with no leg recorded 7 days after the ask (the relay's envelope expiry),
  the member is passed with reason `leg_failed`, so "nobody could answer" still comes. A member that is not on
  the list keeps the 30-minute `not_on_this_host` rule above. Only the latest list counts, not every list ever
  recorded: taking a member off it says this relay can't reach them from here, so a removed member can't hold
  an ask open for 7 days.
- There is no remote lock. A remote answer is taken even while a member on this host holds the ask, and the first
  answer is final; the other one is refused (`already_answered`) and its text reaches the asker as a plain message.
- When the ask ends, the client tells each other leg's home that it was handled, and an unstarted leg is
  consumed with no session. The client runs on a timer. If a remote member's session starts before that pass,
  it can still spend one session on an ask someone else already answered.

## Levels

`normal` or `background`; `urgent` is refused (`urgent_needs_a_person`: ask one person). A background ask is
claimed only when a session starts anyway or after 4 hours.

## Reading and redaction

`team_asks` lists a project's asks with their state, holder, passes and answer, filtered by state, asker or
words. The operator can redact an `ask` or `ask_answer` entry: its text is removed in place and the ask leaves
`team_asks` and the member inputs. Ask entries can't be retracted; the asker withdraws with `team_close`.
