# Act policy ("Free hand"): no question by default, two stops

An employee's clicks (`screen_click_request`, docs/click.md) and app plans (`app_act_request`, docs/deskhand.md)
need **no question** by default. A short list of stops either refuses an act or asks the human once. Code:
`synthetics/actpolicy.py`, with the wiring in `click.py` and `deskhand.py`. Design: P0 r1 (Vesper,
reviews/no-ask/P0-r1.md, sha256 df400e9f), GO by Codex (event-217a14cc) with rulings O1-O3. David's scope: no
permission for routine clicks, typing or sending; payments are a hard stop; a password or new sign-in asks him.

## The setting

Each home has its own `act-policy.json`. With no file, the defaults apply:

```json
{"mode": "auto",
 "stops": {"pay": "refuse", "credentials": "ask", "send": "off", "destructive": "off"},
 "excluded_hosts": []}
```

`synthetics setup` writes this default file into each new home it creates, so the owner can read and change it.
It never touches an existing home's file. Changes go through the owner-only CLI. A session is refused
(`owner_only`) and can't loosen its own policy.

    synthetics act-policy show                        # read-only: effective policy, file valid or not
    synthetics act-policy mode auto|ask               # ask = every act asks, as before this policy (the revoke)
    synthetics act-policy stop pay|credentials|send|destructive refuse|ask|off
    synthetics act-policy hosts add|remove HOST       # sites where every click is refused

An unreadable or invalid file **fails closed**: it reads as mode `ask`, `doctor` reports `act_policy_invalid`,
and the next `act-policy mode|stop|hosts` rewrites the file from the defaults. Satchel carries the file as-is.
Honest limit: as with `click.json`, every home runs as the same OS user, so the file is the owner's setting, not
a security boundary.

## What decides an act

`actpolicy.classify` checks these in order, on every name the act involves (the control's name for a click; every
press label of an app plan). **Typed text is never word-checked** (d11, Codex 12-09): ticket text such as "please
order more paper", "sign off by Friday" or "remove the old printer" must not refuse or ask. Only where text goes
counts: typing into a password/secure field, or into a field whose label has a credentials word, asks (step 3).
A Mac app's type step (Calculator) has no target field, so it is never stopped by what it types. A form fill
(docs/forms.md) passes each field's label and role as `typed_into`, plus its submit name.

1. **excluded host**: the page's host is on `excluded_hosts`. Refuse.
2. **pay** (default refuse): pay, purchase, buy, checkout, check out, order, place order, donate, subscribe,
   transfer. **book** and **reserve** ask once instead (O3). A sort or filter control named "Order" is matched
   too. That false positive is accepted and logged.
3. **credentials** (default ask): log in, login, sign in, signin, sign up, signup, sign, password, passcode,
   forgot, continue with, create account, verify, 2fa. A password field (Noteling's kind "password field",
   `AXSecureTextField`) counts whatever its name says, both as a click target and as a field text is typed into.
4. **send** (default off): send, reply, reply all, post, publish, submit, share, comment, tweet, plus the other
   words the pre-policy engine refused: approve, accept, agree, confirm, place.
5. **destructive** (default off): delete, remove, discard, unsubscribe, reject.
6. **confirm**: Noteling's guard says the control needs confirmation, and no word above explains why (for example
   a "Continue" button whose DOM id says checkout). Ask once (O1).
7. Otherwise **auto**.

Words match whole words, case-insensitively, on NFKC text. A stop set to `off` lets its own words through: with
`pay` off, a "Pay" control that Noteling marks as confirm presses. "forbidden" controls (window chrome, menu items)
and an open sheet or dialog stay refused in both modes, as before.

What each outcome does:

- **auto**: the request writes an `approvals` row that is already approved (`decided_by_event` "policy:auto",
  `policy` {mode, stop}). No question, message or event. The result says `policy: auto`. Then the employee
  calls `screen_click` / `app_act` within 10 minutes. The existing fire path runs unchanged: the once-only
  compare-and-set, the args digest, Noteling's page and hit tokens, `--require-front`, and the host-wide screen
  lock (Codex holds it when David wants the Mac). A click the policy allowed also waits until nobody has
  touched the keyboard or mouse for a minute (`not_idle`; the approval stays unused and good until `use_by`).
  App plans already had that check. A "confirm" control is fired with `--named-approval` set to its exact
  name, so Noteling presses it.
- **refuse**: the request is refused with reason `stop_<name>`. A declined approvals row records it
  (`policy:stop:<name>`, audit `approval.refused`), and the engine queues ONE line to the default human: "<Employee>
  was stopped before pressing "<name>" on <host>: payments are a hard stop. Nothing was pressed." Nothing is
  asked.
- **ask**: today's Countersign question (docs/countersign.md), unchanged: a correlated, authenticated
  "yes <name>" from the default human, 4 hours to answer and 10 minutes to use, one act. The question adds one
  line that says why it asks, e.g. "It asks because it looks like signing in or a password."

Mode `ask` is the behaviour from before this policy, for every act. The pre-policy refuse words (`click.DENY`)
and Noteling's confirm guard refuse outright, everything else asks, and standing grants (countersign.json) still
apply. In mode `auto` standing grants are not consulted. A later small PR (s1b) removes them.

## Scope: only the engine's own acts

The policy covers only the acts the engine performs for an employee: `screen_click` and `app_act` today, and
every future pressing or typing path, which must call `actpolicy.classify` before it acts (tests pin each call).
It reads nothing but its own `act-policy.json`. It **never reads, blocks or inspects** the owner's channel adapter,
brain-config, Keychain or SSO. When David's work adapter sends Slack or email as him, that is his adapter's
business, not an act of this engine (David's constraint, event-61c231c5 via Codex). A test checks that the module
opens only its own file.

## Where to see it

- `click.recent` keeps `policy` {mode, decision, stop} per request; Lookout's recent clicks show a policy column (auto, asked or stopped). App plans have no Lookout table yet: their approvals rows carry the same `policy`.
- `approvals` rows carry `policy` and `decided_by_event` (policy:auto, policy:stop:<name>, or the answer event).
- `doctor` reports `act_policy` {mode, stops, excluded_hosts count, valid}.
