# Deskhand: one approved plan in one allow-listed Mac app

An employee may open an allow-listed Mac app (v1: Calculator), press its buttons, type into it, read its display
back and capture its one window, as ONE plan that the home's human approves once. Code: `synthetics/deskhand.py`
(the engine's guard) and `helpers/deskhand/` (the helper app). Slice B of the 12-07 goal "open a Mac app, type a
number, send a picture of that window"; the picture is sent with slice A's `message_send(image=...)`.

**Act policy.** By default a home's act policy (docs/act-policy.md, `act-policy.json`) decides each plan with no
question: most go ahead at once, pay words are refused, and sign-in/password (and other confirm-class) steps ask as
described below. The question flow on this page is what mode `ask` (the owner's revoke) and the asking stops use.

## Why a helper app

macOS attributes a process to its responsible app. Anything an employee runs as a plain child (python, osascript,
`screencapture`) is attributed to the worker's `/usr/bin/python3`, which holds no Accessibility or Screen Recording
grant, and must not: every script of every employee would inherit it. Deskhand.app is a small Swift program
launched only through LaunchServices (`open -n -g -W -a Deskhand.app -o OUT --stderr ERR --args ...`, as Glance
launches Noteling), so it alone needs the two grants, which the owner gives once in System Settings.

TCC ties an ad-hoc signed app's grant to its code hash, so every rebuild needs the grants again. Deskhand is
therefore frozen and placed like a kit (a fixed path, SHA-256 recorded), and rebuilt only for a real defect.

## Opt-in

The tools are offered only in a home with `deskhand.json`:

```json
{"enabled": true, "helper": "/abs/path/Deskhand.app", "sha256": "<sha256 of Contents/MacOS/Deskhand>"}
```

Before every ask and every run the engine hashes the helper's binary (opened without following links) and refuses
`helper_missing` or `helper_changed` unless it equals `sha256`, so only the build the owner granted is launched.

## The tools

`app_act_request {app, steps, why, work_id?}` checks the whole plan against the app's policy, then asks the default
human one engine-made question (Countersign kind `app`) that lists every step and ends "send: yes Calculator".
Nothing on screen is touched. Steps:

| action | fields | rule |
|---|---|---|
| `open` | | the first step, and only the first |
| `press` | `label` | exactly one of the app's labels (Calculator: `0`-`9`, `All Clear`, `Clear`, `AC`, `C`) |
| `type` | `text` | 1 to 16 characters, each one of `0123456789.+-*/=%`; never Return |
| `read` | `expect`? | the display must show `expect` (default: the last typed text) |
| `capture` | `out` | the last step, right after a checking `read` when anything was pressed or typed; `out` is a new `.png` path relative to the workspace, in an existing folder inside it |

The app policy is reviewed code (`APPS`), not a home file: a new app, label or character takes a change. At most
12 steps. One open plan per home.

`app_act {request}` runs an approved plan once:

1. The approval must be `approved` (one correlated, authenticated `yes Calculator` from the default human, or app
   grants, see docs/countersign.md) and unexpired (4 h to answer, then 10 min to run).
2. The helper hash, then idle: nobody touched keyboard or mouse for `MIN_IDLE` = 60 s (IOHIDSystem
   `HIDIdleTime`, read without any grant; ruling B4, lowered from 600 s to 120 s and then 60 s by Codex on 12-07:
   the laptop is the team's by default). It is a backstop: when David wants to use the Mac, Codex holds the
   glance lock (`screen.lock`, owner "david") until he is done, and app_act waits on that lock. Unreadable idle refuses. These leave the approval unused, so the plan can run later inside
   the 10 minutes.
3. The host-wide glance lock (one screen actor on this Mac), then the approval is used and the record moves
   `asked` → `running` by compare-and-set, so a plan runs at most once, ever.
4. Idle again under the lock, then each step in order through the helper. The first failing step ends the plan
   (`failed` with the helper's reason code; free text from the helper is never stored). A `read` that doesn't
   equal its `expect` stops it with `display_mismatch` before any capture. A capture must be a regular PNG inside
   the workspace whose SHA-256 equals the helper's report, else `capture_mismatch`. A crash mid-plan is `unknown`
   and never retried.

What owner activity stops, and what it doesn't (D7, Codex 12-07): idle is checked twice, before the lock and under
it, and both come before any step. Once steps start there is no idle check. Mid-run, only an app or window switch
stops the plan: before every keystroke the helper checks that the app is frontmost, owns the focused window and
has no secure field focused, and refuses the burst (`not_frontmost`, `no_focused_window`, `secure_field`), which
ends the plan with no further step (test r7b). A mouse move or click that leaves focus alone does not stop it.
Whether our own posted key events reset `HIDIdleTime` is a belief; it has not been probed. Accepted because a plan
is 12 steps or fewer and runs in seconds; revisit (probe HIDIdleTime) if a plan ever runs longer than about 30 s or
the target app can do something that matters.

The result lists each step's outcome, the read value and, for a capture, `path` (workspace-relative), `sha256`,
`bytes`, `width`, `height` and `window_id`. Records live in the `app_acts` table; every state change is audited.

## The helper

Commands (each prints one JSON line, exit 0 when every check held):

- `--preflight`: `accessibility`, `screen_recording`, `post_event` for itself (never prompts).
- `--open BUNDLE`: opens and activates the app, waits up to 10 s for a window and for the app to be frontmost.
- `--press BUNDLE --label L`: AXPress on the one enabled button whose AX description (or, when that is empty, its
  title) equals `L` exactly; 0 or several matches refuse.
- `--type BUNDLE --text T`: before every character, checks the app is frontmost, has a focused window, and the
  focused element is not a secure text field; then posts the key's down/up events (ANSI key code plus the
  character) to the HID tap.
- `--read BUNDLE`: the one numeric static text in the app's windows, normalized (bidi marks, spaces and thousands
  separators removed, U+2212 as `-`); 0 or several candidates refuse.
- `--dump BUNDLE`: button roles, descriptions and titles, and numeric static texts, for the read-only first phase.
- `--capture BUNDLE --out PATH`: exactly one on-screen layer-0 window owned by the app's pid, captured with
  `/usr/sbin/screencapture -x -o -t png -l <window number> PATH`; never full screen. Refuses an existing PATH.
- `--selftest`: the policy and path rules, without AX, events or the screen.
- Browsers (Safari, Chrome): only `--fields`, `--fill` and `--capture`, for filling web forms; see docs/forms.md.

The helper repeats the allow-list (bundle, labels, characters, length) as a second fence. Build:
`helpers/deskhand/build.sh OUT_DIR` compiles, ad-hoc signs, runs `--selftest` and prints the binary's SHA-256.

### Signed diag4 — owner steps (only after approval)

1. Use an existing Developer ID Application identity with its private key on this Mac.
2. Run the reviewed signed build once in a fresh private output directory.
3. At the expected codesign Keychain prompt choose **Allow**, never **Always Allow**.
4. After manager verification and placement, grant that Deskhand 4 Accessibility and Screen Recording once in System Settings.

First signed build: `helpers/deskhand/build.sh OUT_DIR "Developer ID Application: FULL NAME (XXXXXXXXXX)"`.
Use the complete name including the ten-character uppercase alphanumeric team.
Partial selectors are rejected before signing. The build separately checks the signed
leaf CN against the full selector. The default requirement pins the team, not the name.
Only use output after exit 0. Keep OUT_DIR/first.dr with its checksum under manager control
outside the app; it contains certificate identity information. For every later signed build
use a fresh directory and append the absolute path to the **original verified first.dr**
as argument three. Never rebaseline to make a failure pass.

The build prints `codesign -dr-`, accepts only the expected identifier, generic Apple anchor,
Developer ID intermediate and application leaf markers and matching team OU, and checks the signature against
the first requirement with `codesign --verify --strict -R` before self-test. Unknown syntax,
including other certificate templates, stops for review. No self-signed certificate or trust
changes. Check the selected identity and binary SHA-256 before placement. A matching
requirement does not prove TCC carryover: always verify preflight. Use the manager-only
worker procedure below, not live opt-in, for diag4.

## Owner steps (live opt-in, separate from diag4)

1. The manager places the frozen build and records its SHA-256 in the home's `deskhand.json`.
2. The owner grants Accessibility and Screen Recording to that Deskhand.app (one question, asked by the manager).
   `--preflight` must show both before any plan runs.
3. Read-only first phase: open Calculator and `--dump` to confirm the labels and the display.
4. The first live plan goes by one reply from the owner. App grants are proposed only after it passed.

### Fixture AXValue revision (offline only)

Release4 trial consumed. **Do not run the historical command below.**
The release4 pins remain for review, not authorization; the old helper
lacks the required fixture_value preflight capability. A new reviewed
release, matching pins, grants and explicit manager decision are needed.

Reveal focuses the fixed input in the page. The fixture helper requires
a focused, writable, readable empty field and checks the fixture again
before one AXValue set. Both finite idle ages must reach 600 seconds and
both flag words must be zero before writing and around exact readback.
No key posts, AX focus repair, retry, rollback or capture after a stop.
The worker requires a single AXValue/read_back_ok receipt. This does not
test general typing or prove page event delivery. AX reads and the write
are not atomic: changes can race checks, and even a failed call may have
changed the field. Inspect manually on any uncertainty.

This candidate also requires value_receipt at preflight. Both general
--fill and --type refuse with 5 typing_disabled (key paths compiled out).
Other non-key commands are not disabled. Fixture fill status:
not_attempted before setter entry (original exit), write_uncertain from
entry until exact readback (6), acted_then_stopped on later failure (6);
reason retains the cause. Success needs 0 verified and exact fields.
Worker input/idle stops after verified success retain helper exit 0 with
acted_then_stopped. Missing receipt after invocation means unknown.
Never infer no action from a timeout or repeat a stopped command.

Offline checks: run `sh tests/deskhand-block.sh` (stubbed dispatch),
`sh tests/deskhand-value.sh` (real fill branch
against recording doubles) and the Deskhand Python tests. The old
deskhand-input.sh exercises legacy typing directly, not fixture dispatch.

### Historical Release4 worker acceptance (manager only; stopped)

Grant only the placed Deskhand.app shown as Deskhand 4 (`local.synthetics.deskhand4`).
From the reviewed checkout, after verifying the placed bundle, owner grants and
self-test authorization, run from the manager worker using absolute paths:

    synthetics job start --work WORK -- /absolute/python3 -m synthetics.deskhand_trial /Users/david/projects/synthetics/.synthetics/management/screen-guard/deskhand/Deskhand.app 46df171b58655f9a1b18e8f95141c48902174eec2febc080a78220e708c2e0c1

The binary digest and exact path are fixed. Each step also checks the
designated requirement against the pinned first.dr digest and verifies
the strict signature. Do not change the app or its directories during use.
The first row is a distinct non-prompting --preflight invocation; all
three grants must be true. No permission requests or repair steps.
Keep v2 and the live opt-in unchanged. The worker must import the reviewed
module (job cwd is inherited). The job uses the Darwin stdout file path to
locate its private job directory; a terminal or pipe isn't a supported target.
It starts a temporary loopback-only page on a random port and path. Under the
host glance lock, with at least ten minutes HID idle before and after each step:
check all three grants, open Safari, press Reveal sample via AX, fill the one
revealed Sample note field via Formhand and verify its value, capture the
whole main display. No submit, coordinate fallback or retry. It leaves the
Safari tab open; manual cleanup only. Owner input stops further steps; checks
cannot undo an event already dispatched. A stopped or interrupted run may
have acted or left a partial file: inspect before any new authorization.

Require exit 0, all five JSON records in log.txt showing ok, and a verified
main.png in that directory. Treat the whole display as sensitive; keep it
private, never include it in a report or commit. Only capture has a non-null
capture_path. The URL, field contents and raw helper output are not logged.
The Swift selftest and Python fixture tests do not establish Safari AX behavior,
TCC attribution, or that synthetic keys preserve HID idle on the installed OS.

For release4, stopped rows record stage (helper_check,
idle_before, input_before, perform, input_after or idle_after), the helper exit when available, and
the exact recognized refusal reason. Exit -1 denotes a launcher failure.
A successful fill followed by an input or idle stop has helper exit 0
but is inconclusive. The job stops nonzero.

Both IOHIDSystem HIDIdleTime and CG HID any-input age must reach
600 seconds. In this Safari worker any nonzero HID or combined flags stop,
even non-modifier bits. The agenda worker and the helper's value gate ignore
only 0x100 (kCGEventFlagMaskNonCoalesced: movement events not coalesced, not
a held key; seen in both sources after 7.9 h idle, 2026-12-27). Every other
bit still refuses. No attribution or exception for synthetic events.
Fill records both raw flag words and HID seconds before its launcher
call and immediately on return (null for unknown). On failure field=0
and done=[] are the only valid single-field stop values; null means
unavailable. Exit -1 is a launcher failure, not a known child status.

Limit: the worker checks per invocation, NOT per key pair. Launch,
focus and delivery race owner input. Inside fill the helper checks
HIDIdleTime and fixture identity between pairs, not both flags.
Neutral A-up is posted before after_cmd_a, but delivery is not
guaranteed: a kill between events can prevent posting it, and a
post has no delivery receipt. Never send repair keys or retry.
Backlog for a later signed release: check both flag sources and
HID age immediately before each fixture pair, never inside a pair.
A perform stop with fixture_changed alone cannot distinguish an idle reset
from a changed window, page, URL or target. Neither case permits retry.

On that fill refusal only, record a second HID sample as idle_on_stop
(ready = at least 600 seconds, below, or unknown). This is later than the
Swift check, not proof of its result or the source of activity. Report
bounded Swift sleep_ms and typing_ms if available. Focus sleeps 150 ms,
Cmd-A and each character sleep 2 x 8 ms, and readback sleeps another
150 ms. Actual sleep durations vary; positive typing_ms means the helper
entered the typing span, not that any particular key reached Safari.
The trial still stops immediately without another action.

With the instrumented helper, fixture_changed (exit 5) on click or fill
also reports fixture_input and fixture_point. A missing final web area
(missing_web_area) prevents the combined check. Otherwise report its
first failing input in order: url, window, web_area, prior_target,
hardware_idle (includes an unavailable reading). Later predicates may
also have failed.

Before the first click candidate only, if the web area is absent, the
helper waits up to five additional 500 ms intervals. Each new lookup
requires ten minutes HID idle and the same focused front Safari window
(a window change reports initial/window). This cannot prove tab continuity.
Once an area appears, the usual full fixture checks apply without polling.
No action is retried. Fill acquisition is unchanged.

Both actions start at initial. Click rechecks before_press and after_press.
Fill rechecks before_focus, after_focus, after_cmd_a (the same check as
before character zero), before_key (zero-based key_index 1–4), and
readback (before reading the result). A point marks a check, not proof
of key delivery. Neither the fixture URL nor any field content is logged.
Missing diagnostic fields, including from v4b, are not evidence of success.

### Which release the worker accepts

The worker holds no release hashes. The caller names the approved helper SHA-256,
and the worker reads the installed pair (helper and viewer) from the last line of
`release.log`, which `release.py` writes beside the app. It runs only when the two
agree and both installed binaries hash to that pair. A new release needs no source
change here. The team identity requirement (`DR_SHA`) stays fixed in the source.

The worker refuses if the log is missing, not private, linked, cut short or for
another identity, or if `in-progress` exists. It never falls back to an earlier
line. The same user can write this log, so it shows which release is installed; it
is not a defence against that user. Agreement is not approval to run.

Only `passive18` can be dispatched. The older Safari steps stay for their offline
tests and have no entry point.

### Private agenda viewer exit status

The helper reaps the viewer itself and reports `child`: `none` (not
spawned), `running` (still alive about 200 ms after a stop), `exit:N`,
`signal:N` or `unknown`. The settle loop samples it between turns and stops with
failure `dead` as soon as the viewer has exited. A pass requires `exit:0`.
An earlier failure still wins, for example a pump veto. `child` is read before
the helper exits, and only that exit closes the lease. A reported `exit:11`
therefore means the lease check failed while the helper was still running.

Each viewer exit site has one status:

| Exit | Site |
|---|---|
| 10 | 20 s lifetime limit |
| 11 | parent lease lost while running |
| 12 | no parent lease at start |
| 13 | unexpected arguments |
| 14 | stdin or stdout is not a pipe |
| 15 | parent path or signature refused |
| 16 | wrong executable path |
| 17 | bad challenge |
| 18 | agenda PDF refused |
| 19 | parent refused on the second check |
| 20 | lease lost before AppKit |
| 21 | app became active |
| 22 | a window became key |
| 23 | a window became main |
| 24 | activation policy is not accessory |
| 25 | app already active at start |
| 26 | lease lost after finishLaunching |
| 27 | not passive when the window was ordered in |
| 28 | value set before the viewer was ready |
| 29 | value refused (not passive, not empty, wrong or repeated) |
| 30 | not passive after the value was set |
| 31 | close refused (not passive, no result or repeated) |
| 32 | not cleanly closed after close |
| 33 | unexpected window close |
| 34 | close receipt not written |
| 35 | not passive after the close receipt |
| 36 | run loop returned |

LSUIElement already makes the viewer accessory. AppKit returns false when
asked for the policy already in force, so check the resulting policy, not
the return value of setActivationPolicy.

### Private agenda viewer window checks

AppKit reports a titled window that cannot become main as `AXDialog`, whatever
its style mask. The viewer never becomes main, so the helper requires exactly
that subrole. AppKit windows always have `AXDocument`, and `NSButton` always has
`AXChildren`; `noValue` there means none. Only the window and leaf nodes
may answer that way. Any other element must report the attribute as unsupported.

A stop may carry `detail`, the first refused check:

- `window:`, `node:` or `query:` with the subrole read, from a fixed list;
- `windows:`, `windowOwner:`, `identifier:` or `minimized:` for the window itself;
- `children:` or `press:` with the AX status;
- one fixed word for any other node check;
- past stage `open`, `check:` with an open failure name.

`other` means the read worked and the value was wrong or not listed. Otherwise
the read's own status follows: `unsupported`, `noValue` or `error` and its number.
It never contains window text. `failure` still appears only at `open`.

`tests/deskhand-window.sh` runs the production checks, fill and close against the
real viewer window in one process without showing it. It does not prove
behavior across processes or for a shown window.

### Private agenda viewer settle (disabled trial)

Only the private two-second settle uses repeated zero-timeout default-mode
polls. Each 10 ms request still has one pre/post quiet pair, one continuous
wall and CPU measurement and one debit. A poll must have one observer entry
and exit; only timeout can continue. The 23-field receipt aggregates activity
counts, so a nonnested site 2 row may have multiple equal entry and exit
counts and a longest gap from exit to the next entry (6 → 1). Per-pass
ordering is checked in the helper, not inferred from aggregate counts.
Other sites still make a single blocking call.

Expect nearly one CPU core during settle. This can interfere with other
work, including the viewer itself. The 80 ms pump and combined limits
still apply; a pump veto can collect further settle diagnostics but never
authorizes action. No fallback, retry, installation or launch is implied.
