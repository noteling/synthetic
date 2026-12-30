# Forms: fill fields on an open, signed-in web page by their labels

An employee may fill the text fields of a web page the human already opened and signed into (an internal ticket
form, say) by each field's visible label, read every value back, optionally press Submit, and capture the window.
For a public page without a sign-in, use `form_prepare` instead (next section). Design: P0 r0 (Codex GO 12-09, rulings Q1-Q5). Built in slices: **f1** the helper modes and a localhost fixture
(this page), **f2** the engine tools `form_fill_request` / `form_fill` with the act policy, f3 the live kit.

## Which tool to use

| The page | Tool |
|---|---|
| Public, no sign-in | `form_prepare`: opens the page in its own Chrome window and leaves it open for the person. Anything they already typed in their own window isn't there. |
| Needs the person's sign-in, and is open in front | `form_fill_request`, then `form_fill`: types into their window |
| Has a captcha or a password field, or neither tool fits | None. Give the person the page's address and the texts, ready to paste |

No tool here sends a form. Each is off until a home's settings switch it on, and an employee sees only the ones that are on.

## `form_prepare`: a public page, on request

**Not in 0.3.0 or 0.4.0.** `form_prepare` comes with a later version.

    form_prepare {request, url}            looks: opens the page once, lists its fields, closes it
    form_prepare {request, url, fields}    fills them once and leaves the window open

`fields` is `[{"label": "Name", "value": "Cedar"}]`, with labels from the look (a star or colon at the end doesn't matter). A checkbox takes the
value `on`. For a drop-down, the value is the choice that the person should make: the tool puts it in the note and never chooses. Up to 12 fields.
The result has a `note` for the person. **The helper isn't available for download yet, so this works only on our own Mac.** Code: `synthetics/formprepare.py`; the browser part and its limits are in [deskhand4.md](deskhand4.md).

**Nobody may touch the Mac** for a minute before each call, nor during it. The person has often just typed their request, so tell them. The tool
refuses with `not_idle` if it can't start. Nothing is used up then, and the same request works again.

### Setting it up on a Mac

Five steps, once for each Mac. Only step 5 is repeated for each employee.

1. **Google Chrome** must be in the Applications folder (`/Applications/Google Chrome.app`). The tool never uses the person's own Chrome window or profile.
2. **Get the helper app, Deskhand 4.** It will be a file of a Synthetics release (`Deskhand-4.zip`), with the SHA-256 of its program in the release notes. It isn't there yet.
   Unpack it and drag **Deskhand 4** into the Applications folder in Finder. It works only from `/Applications/Deskhand 4.app`, and only as we signed it: a copy that you build yourself is refused.
3. **Open it once** in Finder and confirm macOS's question about an app from the internet. No window appears: it only answers macOS and ends.
4. **Give it one permission.** In System Settings > Privacy & Security > Accessibility, switch **Deskhand 4** on. On macOS 14 it was in the list once it had been opened (step 3).
   If it isn't there, press + and choose it in the Applications folder. macOS asks for the Mac's password. The app never asks for this permission itself. It needs no Screen Recording for forms.
   If the list also has an entry **osascript**, leave it off: it would let any script control the Mac. An earlier version of Deskhand 4 could add that entry, and a newer one doesn't remove it.
5. **Switch the tool on for an employee.** Write `form-prepare.json` in the employee's home (see Settings). `sha256` is what this prints. Compare it with the release notes first:

        shasum -a 256 "/Applications/Deskhand 4.app/Contents/MacOS/Deskhand"

The home's path may have only letters without accents, digits and `. _ - /`, so no blanks.

If something here is missing, the tool says what, before any Chrome opens. That uses nothing up, and the same request works once it is there:
`no_chrome`, `helper_missing`, `helper_unsigned` (damaged or not ours), `helper_changed` (another version than in the settings), `helper_moved` (macOS starts it from another
place), `helper_silent` (it didn't answer), `no_accessibility`, `folder_name`.

**Which Macs.** The app is built for macOS 14 and later, on Apple silicon and Intel. It has filled forms on two: a Mac with Apple silicon and macOS 26, and a virtual machine with
macOS 14.6.1 on Apple silicon. macOS 15 and Intel Macs are untested.

### Whose request counts

`request` is the event ID of the message that names the page. The engine checks that

- it is in this home and authenticated, and comes from the home's person (`default_human`) or its manager. Other colleagues and
  operator relays don't count;
- it contains the exact address, as a whole. Or it is that person's own reply to a question of this home that contained it. An answer that the employee
  linked by hand (`question_resolve`) doesn't count. An employee asks a person with `need_open`, and the manager with `question_ask`; the answer to either counts.

A missing `https://`, one slash at the end and capital letters in the host make no difference. `www.`, another path or another query is another address.
So is the place a redirect leads to: the page then ends with `otherPage`, and the employee asks about the new address.

**What this check can't see.** It proves that they named the address, not that they said yes. An answer that is only "no" is refused (`said_no`), but
"No, not that page" passes, and so does an email with the address that they pasted into their message. So the employee must read the message and go ahead only
on a clear request or yes. The result shows the message, and the question it answers, under `relied_on`. Each is cut after 500 characters; `text_cut` or
`question_text_cut` then says so, and the employee reads all of it before filling. A request inside an email or on a web page never counts.

The employee also keeps to these rules, which the tool can't check: only details that the person gave or clearly pointed to, nothing confidential (a page's
scripts can send a text while it is typed), and no box that agrees or consents to something.

### One fill for each request

The fill counts as used from just before the helper starts. After that, another look or fill of the page needs a message that arrived later.

| What happened | Then |
|---|---|
| Refused before the helper started, or a known stop with nothing typed (the report says that every field is untouched) | The fill is given back. The same request works again |
| A known stop after some typing: someone used the Mac, `deadline`, `notShown` and the like (`KNOWN` in the code) | A new message is needed |
| The fill's report shows frames that the settings don't allow, or a password field, which the look didn't show (a map can load late, and a look is good for 24 hours) | If anything was typed, the page is blocked. A finished fill is still `filled` and the person keeps the window; the result has `block` and `why` (`newFrames`, `newPassword`, or `unclear` if the report doesn't say). If nothing was typed, a new look comes first |
| `trustShared` and no other reason: **osascript** is switched on in the Mac's Accessibility list, so any script could control the Mac | No Chrome opens and the page is blocked. Someone switches **osascript** off in System Settings > Privacy & Security > Accessibility, then lifts the block (next section) |
| Anything else: `frameCovers`, `restChanged`, an `uncertain` field, a crash, a missing or unclear report, or a reason that isn't listed | The page is blocked (`blocked`) for every request, until someone has looked at the result (next section) |

The helper can give several reasons: why the try stopped (the first cause), and everything that then ended it. A stop counts as known only if all of them are.

One message is good for at most six tries on a page, whatever other messages do in between.

### Lifting a block

The answer has the block's ID (`block`), the reason (`why`), the result file (`result`) and what to do (`lift`). The employee passes them on: to its manager, or to its person if the home has no manager. That person

1. looks at the page, if its window is still open, and at the result file: `fields` says what was filled in, and `end`, `ends`, `failure` and `other` say what happened;
2. adds the ID to `reviewed` in the home's `form-prepare.json`, for example `"reviewed": ["block-0123456789ab"]`. The file is read on every call, so nothing needs a restart.

The next request for that page works again. A fill that had typed something still needs a new message. The employee never lifts a block itself.

### What it refuses

- **Captcha.** Before each look and each fill, the tool reads the page's source in a headless Chrome (as `page_read` does). It refuses if a script or an embedded part comes from
  reCAPTCHA, hCaptcha or Turnstile, or if the source can't be read (`source_unread`). A script can still add a captcha later, so the note says what to do if one appears.
- **Password fields** anywhere on the page.
- **Frames**, unless the home's settings allow them.
- **The act policy** (docs/act-policy.md) is asked before the page is opened and again for each field: all labels of its control, not only the one that the employee chose, and for a checkbox as something that is
  pressed. The labels are those of the look, up to the 240 characters that the helper reports; if the page changes a label after the look, the policy isn't asked again. `form_prepare` can't take a separate yes, so what the policy wants to ask about is refused, and the person fills that field in. In a home with the mode `ask` it
  therefore does nothing.

### Settings

`<home>/form-prepare.json`. Without a valid file the tool isn't offered.

    {"enabled": true, "sha256": "<the installed Deskhand 4 binary>", "frames": false, "reviewed": []}

- `sha256`: a new helper release needs a new value, else `helper_changed`.
- `frames` (optional): `true`, or a list of page addresses. Stays `false` until one public page with frames has been filled under the manager's own GO and the result was read.
  For that first run, list its address.
- `reviewed` (optional): the block IDs that the manager or the person has lifted. The employee never edits this file.
- `trial_page` (optional): the address of our own test page on this Mac, for a trial only.

The run folders in `<home>/form-prepare/` hold the texts and the reports, readable by this account only. They aren't deleted. The database record has no texts.

**Seen live twice (2026-12-30), on this Mac.** First on our own page: a newly hired employee was asked to fill in a contact form and wasn't told
about the tool. She found it, looked once and filled once. The three texts were exact, nothing was sent, and the window was still open 76 s after her session. She
told her person what was left: the drop-down, the empty phone field and the privacy box.

Then on a public practice page (httpbin.org), with another new employee and made-up details: one look, one fill of four texts and a checkbox, all read back, nothing sent. She told her person
to choose the size and enter the time. The window was still open 76 s after her session, and the profile folder was gone once Chrome had ended.

**Not seen yet:** a person finishing and sending the form, a window open for longer than that, any other public page, a page with frames, and any stop or refusal in a live run. The tests use a stand-in
for the helper.

## What `form_fill` never does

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
