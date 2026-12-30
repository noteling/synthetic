# Changelog

## 0.4.0

**If you use Desk:** Synthetics 0.4.0 goes with version 0.5.0 of the Desk app. The two have their own version numbers.

**After updating:** restart each employee. If you use Desk, then run `synthetics desk setup` and choose Connect in the
app. The steps are in [docs/desk-setup.md](docs/desk-setup.md#update-synthetics). Employees keep their memory and their
work.

New in Desk
- **Approve or decline on the card.** When an employee needs your yes, for example to press a button on a website, the
  card in its chat has Approve and Decline. The app asks for Touch ID or your Mac password before every approval.
  `synthetics desk setup` turns this on, also when you update, and says so before you confirm. `--approvals off` leaves
  it out (docs/answer-desk.md, "Approving on a card"). The buttons need Desk 0.5.0 or later.
- **Set Desk up in the app, without Terminal.** The Set Up button needs Desk 0.5.0 or later. This is the Synthetics
  half: `synthetics desk plan` returns the setup plan as data and changes nothing, and `desk apply` does exactly that
  plan or refuses (docs/answer-desk.md, "Setting Desk up from the app"). `synthetics desk setup` still works.

Fixed in Desk
- One employee who was moved to another computer or can't be read no longer hides the others (#429, #434). A moved
  employee leaves the list and the Team view by itself. Someone who can't be read stays in the list, marked as
  unavailable, and the service's log names them. The list and the Team view wait at most 10 seconds.
- `desk setup` stops when anything it showed changed while you were reading, not only the list of employees. The same
  employees in another order no longer sign the app out.
- When you sign out, an answer or approval that Desk hasn't handed over yet is refused.
- The question before raising today's limit gives the time as 7:00 PM. A settings tab whose file is missing says which
  file it is and who can add it.

Employees
- Employees can take in colleagues' messages that arrive while they work, so a message they have already dealt with
  doesn't start another session. Your own messages always start their own ([docs/inbox-take.md](docs/inbox-take.md)).
- If the browser isn't in front when an employee presses a button you approved, nothing is pressed and the approval
  stays valid until its deadline. It used to fail for good.

For whoever runs the company
- Project logs: `project redact` and `project export --rebuild` now fail with an error when they can't rewrite
  `log.jsonl`; `redact` used to report success. The next write to the project finishes an interrupted redaction.
  A new or rewritten `log.jsonl` is readable by its owner only.
- Delegated `adapter install --review`: when the reviewed code or its review changes just before the install, the
  refusal comes at once and is recorded in the audit log. It used to block the employee's home and the company log for
  up to 30 seconds, and the record was lost.
- Bringing in a saved Codex chat (`handoff-codex`) no longer fails when the Codex command ends just before it is
  stopped.
- The trial scripts from November (`scripts/experiment_*.py`) are gone.

Known limits
- **More than 8 employees:** Desk reads 8 at a time. If 8 of them hang at the same moment, for example because another
  program has their files locked, others can show as unavailable too until the next read. With 8 or fewer, one that
  hangs doesn't affect the rest.
- **Approvals:** a program that runs under your own Mac account can approve without the app and without Touch ID. Don't
  use Desk on a Mac account you share with others.
- **Approved forms:** after approving, go back to the page and leave the mouse and keyboard alone for a minute. If the
  browser isn't in front when the employee starts, the request ends and it has to ask again.

Not tested
- The real Touch ID prompt, and a real button press after an approval in Desk.

## 0.3.0

- `synthetics desk setup` and `synthetics desk remove`: the owner connects the Desk app on this Mac with one command
  and one click, no code to type ([docs/desk-setup.md](docs/desk-setup.md)).
- `synthetics machine`: employees book this computer for work that must run alone, as a waiting line without clock
  times ([docs/machine.md](docs/machine.md)). Off until the manager runs `machine setup`.
- Owners can use [managed credentials](docs/secrets.md) for model gateways and
  single-home Telegram bots. The new `secret` command manages local values,
  employee grants and access roles independently of employee memory.
- Desk service, for Desk 0.3.0 (docs/answer-desk.md): the people list and the inbox ask every enrolled home at the
  same time instead of one after another, and sending a chat message starts one process instead of three.
- The owner can answer an open question on its Desk card. Done is offered only on `[do]` questions and tells the asker
  "<owner> pressed Done, no text". A question takes one answer, and approvals can't be answered here. It needs
  `owner_answers` in the home's desk-chat.json, on top of `owner_questions` and `compose`; without it nothing changes.
- The owner can fix two health states from Desk, each after a confirmation: Restart when an employee is down, and Raise
  today's limit when the daily limit is reached (docs/answer-desk.md, "Fix buttons"). No setting is needed.
- Needs from a human: an employee asks a person with `need_open`, which records a recommendation, what the answer
  changes and when the need is met, and stays open until the employee closes it. A plain `question_ask` to a human is
  now refused, except an idea that blocks no work and starts with "[suggest] " (docs/design.md).
- Settings tabs in Desk (#391): a deployment can register JSON files, one per employee home, that the owner edits in a
  form, with its own submit hook to accept, correct or reject a change (docs/answer-desk.md, "Settings tabs"). Nothing
  registered, nothing changes.
- Desk shows an employee without a company profile, as a plain `setup` makes, as up once the other checks pass. It
  used to say that it can't tell (docs/answer-desk.md).
- Project logs: two employees exporting the same project at once no longer write rows twice to `log.jsonl`, and
  importing an older export that has such repeated rows loads each once.

## 0.2.1

Cost defaults: cost-saving settings are on for new and upgraded employees (docs/corp-upgrade.md,
**0.2.0 -> 0.2.1: cost defaults**).
- context_budget defaults to enforce (the capped, layered snapshot); an explicit measure or off is still obeyed.
- `init`, `setup` and `hire` seed the dream and compact routines; `init --routines none` seeds nothing.
- `synthetics upgrade cost-defaults`: one owner step (dry run unless --confirm) for older homes; doctor warns
  `cost_defaults` and `upgrade check` lists the step until it has run.
- Idle skip: an hourly review re-arms without a session when nothing changed since its last review, with a full
  review at least every 4th due time (docs/routines.md "Idle skip"). Seeded on; `routine idle-skip KIND on|off
  [--full-every N]` is the owner switch; `upgrade cost-defaults` turns an unset one on (`--keep-idle HOME` holds a
  home back); `usage` and `routine list` show the skip count.
- A session may run the `upgrade cost-defaults` dry run: on its own home, and on other homes (`--all-homes`) only
  with worker.manage covering each of them. Its report lists only the home path, the routine changes and the
  context_budget mode change. `--confirm` stays owner-only.
- `synthetics usage` says why cost grew (`why` in its output, docs/usage.md): the last 7 days against the 7
  before ("partial week" with under 14 days of runs), what woke the runs (a person, a colleague, a routine by kind,
  jobs, due work, watched documents), the 3 most expensive works and the share not tied to one work, and how much
  of the tokens went to loading. Suggestions appear only when this week's numbers trigger them, each with its
  number and one command, or labelled advice when there is no one-step fix. Unknown costs are counted, never zero.
- Owners can compare weekly costs and tokens, the leading wake source and a suggested saving for each
  employee on this root with `synthetics usage --all-homes` (docs/usage.md).

Codex executor
- brain-config `executor.sandbox` (codex-cli only, owner-set and pinned): `workspace-write` (default) or
  `host-account` (`--sandbox danger-full-access`, the same reach as a Claude shell). An unknown value stops the
  worker at load with a message naming the allowed values; doctor shows the value in effect.
- Run records carry `tokens` and the requested `model` {requested, source}; `synthetics usage` splits each day
  `by_executor` (Codex cost stays unknown, not zero).
- Lookout shows "unknown" rather than "not loaded" when `launchctl list` gives no answer.
- docs/executors.md lists the known differences from Claude.

## 0.2.0 (2026-12-12)

The first release a company's IT can deploy on its own server and Postgres. Laptops running an earlier
build (0.1.0, 12-08 or 12-09) follow docs/corp-upgrade.md; `synthetics upgrade check` lists what is left.

Corp deploy
- `synthetics company join`: one owner step moves a host into company mode; the laptop's engine must match the
  relay's pinned files, and doctor checks the company setup (#261).
- `synthetics upgrade check` and docs/corp-upgrade.md: the steps that move a stale root to the company server (#262),
  with the two grant batches and their error lines (#263).

Shared storage (project memory and the company log on the company server)
- Project memory behind a backend contract, with a Postgres backend and company mode (#244, #245, #246).
- Host mirror of company projects; the company log on the server; owner-granted vouch; warrants re-checked on the
  server, where only the owner changes access (#247, #248, #250, #251).
- `roster company push` / `pull` and `project push` / `pull` move a host's logs to the server and back, with no split
  company log after a push (#252, #253, #254, #256, #257, #260).
- Narrower relay_app rights (#258, closes issue #255) and a public opener for one server project (#259).

Team work
- Team ask: one question to a project team, one holder at a time, also across hosts (#230, #235, #236, #237).
- Who's on it: one follow-up per human request that reached several employees, also across hosts (#238, #239, #241,
  #242, #243).

Acting in apps
- Act policy: no question by default for clicks and app acts; payment refuses, sign-in and passwords ask (#232).
- Browser forms: fill a signed-in web page's fields by label (#233, #234).
- floor_show meeting tool (#249).

Fixes
- doctor without a home says to run setup first; `--ready` no longer raises KeyError (#229).
- A final failed reconcile ends a message with one notice (#231).
- Tests keep off real LaunchAgents (#240); the Lookout snapshot test uses one fixed clock (#264).
