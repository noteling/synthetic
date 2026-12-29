# inbox_take: messages that arrive during a session

A session starts with the messages that are waiting at that moment. A colleague's message that arrives later used
to wait for the next session, even when the running one found it with `event_search` and dealt with it. The next
session then started only to find nothing left to do. In one 24-hour count (Vesper, 12-29) that was about 18 of 185
sessions.

`inbox_take` hands the running session the colleague messages that have arrived since, urgent first.

- **Same rules as at the start.** A taken message is one of the run's inputs. It is processed when the run finishes
  and stays pending when the run fails, so nothing is lost. The run record lists it in `taken`, and the audit log
  has `run.inputs_taken`.
- **It also frees the work.** `work_put` refuses to set a work to waiting while an answer or message for it is
  unread. Once that message is taken, the work can wait.
- **Colleagues only.** Authenticated messages from employees. A person's message, an operator's or secretary's relay,
  Board posts, team asks (also from another host), live and imported meetings, Desk group turns, scheduled work, job
  endings, engine notices and messages that name a routine always start a session of their own.
- **Costs.** `usage` still credits the session to whatever started it; a taken message counts for nothing there.
- **Bounds.** At most 20 messages per session and about 30 KB per call. `left` counts what still waits. `too_long`
  lists messages that don't fit in one result; they are never taken. If a result was lost, `taken_earlier` in the
  next one names the events, and `event_get` reads them.
- **Refused** in a floor meeting, in a Desk group turn, when a meeting has asked the session to end, when
  `humans.json` can't be read, and in a session that a usage limit started for selected messages only.

Nothing changes for a session that never calls it.
