# Team ask ("@here")

One question to a whole project team, answered once. Asked by David on 12-08 ("send question to all Synthetics on
the computer for help"); design P0 r0 with Codex's rulings u1-u6 and additions v1-v3 (12-09). This is slice T1:
the engine, on one host. T2 (the relay carries the same ledger between hosts) and T3 (a human "@here" adapter)
come later.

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
5. Once answered (first answer wins; later ones are refused with `already_answered`), every other member's input
   is consumed with no session.

The next holder's snapshot (`team_asks_held`) lists the earlier pass reasons. The asker's question record (to
`team:<project>`) shows who holds the ask and how many passed, on Lookout too; those updates never wake anyone.
The answer reaches the asker as an answer (urgent) and wakes the work linked with `work_id`.

## Levels

`normal` or `background`; `urgent` is refused (`urgent_needs_a_person`: ask one person). A background ask is
claimed only when a session starts anyway or after 4 hours.

## Reading and redaction

`team_asks` lists a project's asks with their state, holder, passes and answer, filtered by state, asker or
words. The operator can redact an `ask` or `ask_answer` entry: its text is removed in place and the ask leaves
`team_asks` and the member inputs. Ask entries can't be retracted; the asker withdraws with `team_close`.
