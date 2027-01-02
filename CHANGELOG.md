# Changelog

## Unreleased

- If Claude can't be reached, for example because the internet is down, employees now pause, keep trying, and go on by
  themselves once it's back. Each tells its owner once that the internet connection, a firewall or a proxy may be the reason.
  Before, an outage of about ten minutes stopped every employee on the Mac until someone ran a command
  ([docs/provider-pause.md](docs/provider-pause.md#no-connection)).
- If a saved Claude login can't be renewed, employees now pause, tell their owner once to sign in again, and go on by themselves
  after that. Before, each stopped after three tries and stayed paused until someone ran a command. Not covered: employees with
  `stream_output: false` ([docs/provider-pause.md](docs/provider-pause.md)).
- Desk: **Restart** now really gets an employee going again after three failed sessions. Before, it stayed paused until someone
  ran a command. If it runs but is paused, for example after the Mac restarted, its chat shows **Resume**. The question
  quotes the last error ([docs/desk-setup.md](docs/desk-setup.md)).
- When an employee stops or is paused after three failed sessions, its message now starts with what to press in Desk.
  The last error and the Terminal command come after that.
- Setup checks that someone is signed in to Claude before it creates the employee, and ends by saying what to do next, such as
  opening Synthetics Desk. If Claude works for you only through an API key or cloud account that employees don't get, it
  says so ([docs/setup.md](docs/setup.md#is-claude-signed-in)).
- If nobody is signed in to Claude yet, an employee now says so in its chat, waits, and goes on by itself after the sign-in.
  Before, it stopped after three tries and stayed paused until someone ran a command. And setup says what to do when Claude
  isn't installed ([docs/desk-setup.md](docs/desk-setup.md)).
- The commands that `setup` and `desk setup` print now work when `python3` is another Python than the one with Synthetics, such
  as Homebrew's ([docs/desk-setup.md](docs/desk-setup.md)).
- If the Python an employee uses was removed, `worker restart` and **Restart** in Desk now say so, and to install it again.
  Before, the command hung and Desk only wasn't sure whether it had worked.
- Employee browser: an employee can now read a report that opens as a PDF or downloads, as well as CSV files and logs, with
  `open_file`. The file is deleted as soon as its text is read, and the message that asks a person to sign in mentions that it
  can read reports. PDFs need macOS; scans, Office files and PDFs with a password aren't read
  ([docs/browser-session.md](docs/browser-session.md#files), #301).
- Employee browser: an employee can now work in a page that its own click opens in a new tab, and go back with `close_tab`.
  Before, such a tab was closed at once. If the tab closes or isn't followed, nothing more is clicked until the employee has
  checked where it is ([docs/browser-session.md](docs/browser-session.md), #301).
- Employee browser: the message that asks a person to sign in now also asks them to write when they're signed in. And a click
  that did nothing is no longer reported as done when a tab from something earlier appears at that moment
  ([docs/browser-session.md](docs/browser-session.md), #301).
- Employee browser: `near` picks one of several buttons, links or fields with the same name by a text in the same list item,
  table row or card, such as the product next to "Add to cart". If none or several fit, nothing is clicked. On some pages it can
  still pick another item's button, so read the page afterwards ([docs/browser-session.md](docs/browser-session.md), #301).
- Employee browser: an address that couldn't be reached locked the signed-in window until the human opened a page in it. The
  employee can now go back to a known page with `goto` ([docs/browser-session.md](docs/browser-session.md), #301).
- Employee browser: a click or address that led to a page without the expected text locked the signed-in window until the human
  clicked in it. The employee now sees `"landmark": "missing"` and can go to a known page with `goto`
  ([docs/browser-session.md](docs/browser-session.md), #301).
- `worker start` and `adapter start` now work after `worker stop` and `adapter stop`. Before, they failed with a launchd error
  until the next login. `restart` of a stopped one now says to use `start`
  ([docs/channel-contract.md](docs/channel-contract.md#6-installing-workers-and-adapters)).
- `form_prepare`: when their person asks, an employee can fill in a public web page's form in a separate Chrome window, which
  stays open for the person to check and send. Off unless a home has `form-prepare.json`; tried live once,
  on our own page. The helper isn't available for download yet, so this works only on our own Mac.
  ([docs/forms.md](docs/forms.md))
- `form_prepare` is ready for other Macs, once the helper app Deskhand 4 can be downloaded: the app belongs in the Applications
  folder and is built for macOS 14 and later, Apple silicon and Intel (so far used only on Apple silicon with macOS 26).
  If Chrome, the app or its permission is missing, the tool says so and nothing is used up. A block says who can lift it and how.
- `synthetics job watch-pr OWNER/REPO#N`: an employee's work wakes when a GitHub pull request is reviewed, its checks finish,
  or it is merged or closed, instead of at a guessed time. No session runs while nothing changed. It needs `gh`, logged
  in, in the employee's shell ([docs/jobs.md](docs/jobs.md), "Waiting for a pull request", #178).
- `inbox_take`: a session can take in colleagues' messages that arrive while it runs, so a message it has already
  dealt with no longer starts another session. Messages from people always start their own
  ([docs/inbox-take.md](docs/inbox-take.md)).
- Project logs: `project redact` and `project export --rebuild` now fail with an error when they can't rewrite
  `log.jsonl`; `redact` used to report success. The next write to the project finishes an interrupted redaction.
  A new or rewritten `log.jsonl` is readable by its owner only.
- Answer desk: the session is checked again right before an answer, context or approval is handed over to be stored, so
  one whose session `logout-all` or a disconnect ended on the way is refused (docs/answer-desk.md).
- Delegated `adapter install --review`: when the reviewed code or its review changes just before the install, the
  refusal is now recorded in the audit log and comes at once. It used to block the employee's home and the company log
  for up to 30 seconds, and the record was lost.
- Desk shows the other employees again when one was moved away with `home extract --move` (#429). `desk setup` leaves a
  moved employee out and says so, and moving one after setup only takes that one off the list. When an employee's chat
  can't be read for another reason, they stay listed, marked `unavailable`, and the service's log names them. One
  whose files another program holds no longer delays the list or the Team view past the app's limit, and a moved employee is gone from
  the Team view too, without running setup again (#434).
- Desk service: the question before raising today's limit gives the time as 7:00 PM, like the rest of Desk. A settings
  tab whose file doesn't exist and can't be started from Desk says who to ask and which file is missing.
- Git started by an employee in a folder that is no repository no longer picks up a checkout its home happens to sit in, such
  as the one the engine runs from; it says "not a git repository". Clones inside the workspace work as before
  ([docs/executors.md](docs/executors.md), "Git in a session").
- Desk service: when an employee's own message connection (a `com.synthetics.adapter.*` launch agent) is stopped, Desk can
  offer "Start connection". It never replaces a running one, and an adapter shared by several employees gets no button
  (docs/answer-desk.md, #392).

- The Desk app can set itself up: `synthetics desk plan` returns the setup plan as data and changes nothing, and
  `desk apply` does exactly that plan or refuses (docs/answer-desk.md, "Setting Desk up from the app"). For a coming
  version of the app; `synthetics desk setup` works as before. It now also stops when anything it showed changed while
  you were reading, not only the list of employees. The same employees in another order no longer sign the app out.
- The owner can approve or decline an employee's request on its Desk card. The app asks for Touch ID or the Mac
  password before every approval. `synthetics desk setup` turns this on (`--approvals off` leaves it out), so after an
  update run setup again and choose Connect. Homes without `owner_approvals` in desk-chat.json are unchanged
  (docs/answer-desk.md, "Approving on a card").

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
