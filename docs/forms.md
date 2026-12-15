# Forms: fill fields on an open, signed-in web page by their labels

An employee may fill the text fields of a web page the human already opened and signed into (an internal ticket
form, say) by each field's visible label, read every value back, optionally press Submit, and capture the window.
Design: P0 r0 (Codex GO 12-09, rulings Q1-Q5). Built in slices: **f1** the helper modes and a localhost fixture
(this page), **f2** the engine tools `form_fill_request` / `form_fill` with the act policy, f3 the live kit.

## What it never does

- Type into a password (secure) field. The helper refuses any target that is one, and checks again before every
  key that the focused element is not one.
- Fill a page that shows a password field at all: a visible password field means a sign-in page, and the whole
  fill is refused (`password_page`). A password field that isn't rendered (hidden, zero size) doesn't count.
- Start a sign-in, open a page, or switch tabs: the page must already be open, frontmost, in the front tab.
- Read or return the page's other text. `--fields` reports labels, roles and value lengths, never values.

## Helper: Deskhand.app browser modes (f1)

The allow-list grows from Calculator to two browsers, `com.apple.Safari` and `com.google.Chrome`. In a browser only
`--fields`, `--fill` and `--capture` are accepted; `--open`, `--press`, `--type`, `--read` and `--dump` stay
Calculator-only.

- `--fields BUNDLE`: the browser must be frontmost with a focused window. Reads that window's top web area (the
  front tab; frames inside it included) and prints the page `host` and, for each editable element (roles
  `AXTextField` with any subrole, `AXTextArea`, `AXComboBox`; at most 200, `more` counts the rest): `role`,
  `subrole`, `labels`, `visible`, `enabled`, `value_len`. Also `secure_visible` and `secure_hidden`, the password
  fields seen. Read-only.
- `--fill BUNDLE --host H (--label L --role R --text T){1,20}`: strictly positional, so a label or text that looks
  like a flag is just text. For each field in order: re-read the page; refuse `host_changed` if its host isn't
  `H`, `password_page` if it shows a password field, `no_such_field` / `not_unique_field` unless exactly one
  visible, enabled editable element carries the label, `role_changed` unless its role is `R`. Then focus it
  (`AXFocused`; `focus_failed` if the focus doesn't land there), press Cmd-A and type `T` with real key events
  (an empty `T` deletes the old value with one Delete). Before every key: the browser is frontmost, has a focused
  window, the focused element is not a secure field (as `--type` checks) and is still the field being filled
  (`focus_moved`). Then read `AXValue` back; anything other than `T` stops the plan with `value_mismatch` before
  the next field. The result lists per field `label`, `role`, `typed`, `prior_len`, `replaced` (the field held a
  different non-empty value; only its length is reported, ruling Q4) and `read_back_ok`. A refusal carries `field`
  (its index) and `done` (the fields already filled).
- `--capture BUNDLE --out PATH`: for a browser, the front layer-0 window of the browser, only while the browser is
  frontmost (Calculator keeps its one-window rule).

Rules checked before anything touches the screen (all in `--selftest`):

| | rule |
|---|---|
| fields | 1 to 20, each label once |
| label | 1 to 120 characters, no control characters, no bidi marks; compared after whitespace runs become one space and one trailing `:` and required-mark `*` are dropped. Case and every other character must match exactly. |
| label sources | the element's AX title, description (aria-label or `<label>` in Chrome), placeholder, and its title element's text (`<label for>` in Safari) |
| text | 0 to 2000 characters; no control characters except a newline, and a newline only in an `AXTextArea` (Return in a text field can submit the form); no bidi marks |
| host | ASCII letters, digits, `-`, `.`, `:`, `[`, `]`; at most 253 |

Chrome builds a page's accessibility tree only after an assistive app says it is listening. The helper sets
Chrome's own switch for that, `AXManualAccessibility`, and leaves it on (it has no visible effect); it then waits up
to 3 s for the tree. Safari needs nothing. Combo boxes (autocomplete pickers) get their text typed; choosing from
the list is out of v1.

Typing uses virtual key 0 with the character set as the event's Unicode string (so the page's own scripts see a
typed value), and Return (key 36) for a newline in a text area. About 16 ms per character: 2000 characters take
about 32 s.

## Engine tools (f2): `form_fill_request` and `form_fill`

Offered only to a home whose `deskhand.json` is valid (the same opt-in and helper hash as Deskhand plans).
Code: `synthetics/formhand.py`.

    form_fill_request {browser: safari|chrome, fields: [{label, value}], why, submit?, out?, work_id?}
    form_fill {request}

Plan one request and one approved fill for up to 20 independent fields on the same form. For example,
send Caller and Location together if both are authorized and already visible. If Caller changes the available
locations, wait and inspect the new state instead. Don't combine unrelated tasks, skip approval, split around
a refusal or replay a partially completed batch. This guidance is in the tool description for the model;
the engine never combines separate requests or approvals.

### Reading the timing

Each MCP result includes a temporary `timing` trace. Subtract `start_ms` from `end_ms` for tool time.
The next call's start minus this end on the same Mac is a **round-trip gap**, not inference time.
It includes transport, planning, intervening tools and any deliberate wait. These monotonic times
are not dates; compare only within the same session.

Each entry in `steps` measures one helper call (fields, fill or capture). With older helpers only
`wall_ms` is available. With the timed helper, `native_ms` runs from Swift startup to the report,
and `launch_overhead_ms` is the remainder of wall time (including process checks, startup, serialization,
exit and cleanup, not pure startup). Within native time, `typing_ms` counts selection and key posting
including focus checks but excluding sleeps; `sleep_ms` counts measured waits for page readiness,
focus, key spacing and read-back. The rest includes AX queries or capture. Allow for millisecond rounding.
Missing or inconsistent helper timings are omitted, not zeros. No timing is used for authorization.

### Request and execution

- **Request.** The plan rules above are checked first (1-20 fields, each label once after the label rule, values
  up to 2000 characters, a line break allowed only for a text area). Then ONE read-only `--fields` launch, under
  the host-wide screen lock (nothing is typed, so no idle rule). The request is refused, nothing asked, when a
  label matches no visible enabled field (`no_such_field`) or more than one (`not_unique_field`), a target is a
  password field (`secure_field`; role or subrole `AXSecureTextField`), the page shows a visible password field
  (`password_page`; a hidden one doesn't count), the target isn't a text field, text area or combo box
  (`unsupported_role`), or a value with a line break targets anything but a text area (`role_not_text_area`). A
  refusal names the field's index and label. Another open app plan or form fill refuses (`request_open`): one
  screen act at a time.
- **Act policy** (docs/act-policy.md). `classify` gets the submit name (when given) and, for each field, where
  the text goes: its label and role (`typed_into`). The values are never word-checked (Codex d11): ticket text
  such as "please order more paper" is just text. A label with a credentials word (Password, Sign in, ...) asks
  the human; a payment-like submit name refuses, and the human gets one line. Otherwise auto: no question.
- **Values stay private.** A value lives only in the home's own record (until the run ends, then it is blanked)
  and in the approval's args digest (sha256 per value). The action line, the question and every tool result carry
  labels, roles and lengths, never a value. A question to the human (only when the policy asks) lists "type N
  characters into <label>" and is approved with "yes Safari" / "yes Chrome".
- **Run.** `form_fill` runs once, like an app plan: approval checked and used once, the idle rule
  (nobody touched keyboard or mouse for a minute) before and again under the lock. ONE `--fill` launch for the
  whole plan (timeout 20 s + 0.03 s per character + 3 s per field). A helper refusal ends the run and is passed
  on unchanged: `reason`, `field` (its index) and `fields` (the ones already filled). Every field must read back
  (`value_mismatch` otherwise). Then `--capture` of the browser's front window into the workspace (`out`, default
  `form-<id>.png`), checked by sha256 like Deskhand's capture; send it with `message_send(image=...)` if useful.
  A capture failure doesn't undo the fill; it is reported as `capture_reason`.
- **Submit.** `form_fill` never presses anything. With `submit` named: when this home has clicks set up
  (`click.json`, which needs Noteling), the result says to call `screen_click_request` with that name next, so
  the press goes through Noteling's guard, its page and hit tokens and the act policy like any click. Without
  clicks, the submit is refused in plain words (`no_click_path`): the fields stay filled and the human presses
  Submit. Filling never needs Noteling (Q3: the corporate Mac may not have it).
  A fill can reset the system idle timer. If the next automated Submit click or fill requires 60 seconds
  of idle time, wait at least 60 seconds without input after the fill.

## Fixture (f1)

`helpers/deskhand/fixture/form.html` holds one field of each label kind: `Caller *` (`<label for>` with a
required mark), `Short description:` (prefilled, to report `replaced`), `Category` (aria-label only), `Location`
(placeholder only), `Details` (text area), `Assignment group` (combo box), two fields labelled `Phone` (refuses
`not_unique_field`), `Ticket number` (disabled: `no_such_field`) and a hidden password input (doesn't count).
`signin.html` has a visible password field (`password_page`). Serve them on 127.0.0.1 only, under the standing
localhost OK (pm-8df304a1):

    python3 -m http.server 8765 --bind 127.0.0.1 --directory helpers/deskhand/fixture

## Owner step

A rebuild changes Deskhand's code hash, so it needs the owner's Accessibility (and Screen Recording) grant again
and a new `sha256` in the home's `deskhand.json` (ruling B3). The f1 build is frozen with its hash before the
owner's next sitting so that one grant covers it. Until then the live read-back on the fixture can't run: the
tests compile the helper and run only its self-test and argument refusals, which touch nothing on screen.
