# Glance (RW-1): an employee looks at the human's front browser page

`screen_glance {find?, role?, app?}` is a Synthetics MCP tool. It asks the installed Noteling, read-only, what
is on the human's front browser page. Without `find` it gets counts. With `find` it asks whether a named control
is there. It never clicks, types, speaks or reads page text. Code: `synthetics/glance.py`. Intent: pm-c12016e1.

## Opt-in (off by default)

The tool reads the human's screen, so no employee gets it implicitly. A home is offered `screen_glance` only when
`<home>/glance.json` is a JSON object with `"enabled": true`:

```json
{"enabled": true}
```

The operator or manager writes this file. A missing, unreadable or different file means off. Then the tool is
left out of `tools/list` and a call is refused as an unknown tool. Noteling is not launched and nothing is
recorded. For the live acceptance kit only Rowan's and Codex's homes opt in.

## What is read

Synthetics starts a second, background Noteling instance through LaunchServices:

    open -n -g -W -a /Applications/Noteling.app -o OUT --stderr ERR --args --read-page --json
    open -n -g -W -a /Applications/Noteling.app -o OUT --stderr ERR --args --find NAME [--role R] --json [--app B]

- `-n` starts a new instance, so the running app is untouched. `-g` keeps it in the background, so focus doesn't
  move. `-W` waits for it to exit.
- The instance reads with Noteling.app's own Accessibility grant. A Noteling exec'd straight from a worker shell
  has none.
- `--full` and `--contains` are never passed. There is no fallback to them.
- The employee's values are checked before anything launches, because Noteling picks its mode by looking for a
  flag anywhere in its arguments (`CommandLine.arguments.contains`), and modes like `--ask` are tested before
  `--find`. So `find` may not start with `-` or contain line breaks or other Unicode control, format or separator
  characters, `role` is one of the accepted kinds below, and `app` must look like a bundle ID (`com.google.Chrome`). A refused value is a tool error: no launch, no record.
- `role` (and Click's `role`): Noteling compares `--role` with the element's AX role only (`NoteAnchor.roleAgrees`
  in Noteling 0.10.5-0.10.14), never with the kind word it reports. So the employee asks with a kind word and
  Synthetics sends its AX role (`glance.ROLE_WORDS`, a copy of Noteling's `kinds` table): button, link, text field,
  text area, checkbox, radio button, pop-up button, combo box, menu button, menu item, disclosure, slider, heading,
  text, image. Case and extra spaces in a kind word are ignored. One of Noteling's 17 AX roles (`AXButton`, ...,
  `AXTab`, `AXSearchField`) is also accepted and passed unchanged, exact case; any other AX role can never match, so
  it is refused. `tab`, `switch`, `search field` and `password field` are refused as kind words: Noteling makes
  those kinds from a subrole, which `--role` can't select, so the refusal points to the base kind or to leaving
  role out. Any other word is refused with the accepted list. The stored record keeps the role as asked.
- Noteling 0.10.15 accepts kind words too (`roleFits`, which tries `roleAgrees` first). Synthetics always sends
  the AX value, so nothing changes for it.
- One glance runs at a time on the Mac: each takes the lock `synthetics-glance.lock` in the user's own temp
  folder (`getconf DARWIN_USER_TEMP_DIR`, so every home and worker finds the same one whether or not `$TMPDIR` is
  set; not world-writable `/tmp`) and waits up to 15 s for it (`busy` otherwise). The lock is opened with `O_NOFOLLOW`, so a symlink planted there is refused
  (`lock_failed`), not followed. This matters because a timeout kills the instances that appeared since the
  glance began; without the lock, two homes glancing at once could kill each other's instance.
- Noteling ≥ 0.10.5 is needed (`--read-page --json` and `--find`, noteling #131/#132). It is browsers only.
- OUT and ERR live in a fresh 0700 temp folder that is removed on every exit path.
- The read is capped at 15 s. On timeout, `open` is killed, and so is the Noteling instance it started (found as
  this app's executable run with `--json` that wasn't there before the launch). The lock wait and the read each
  have their own 15 s cap.
- One retry, only for a page that wasn't read yet (exit 3 with `reason: "page_not_read"`, Noteling 0.10.15).
  Synthetics waits `glance.RETRY_WAIT` = 12 s after the first launch ends, then launches once more with the same
  arguments; the second answer is final, whatever it says. Nothing else is retried: not `no_browser_window`, not an
  exit-3 report without a reason (Noteling 0.10.14 and older), not any other exit, not `busy`/`timeout`/`no_answer`.
  `heldNow` true or false gets the same retry. The lock is held for each launch only, so it is free during the wait
  and another home's glance can run then. So one glance launches at most two instances.
- Time for one call (estimated from the caps, not measured end to end): without a retry at most about 30 s (a full
  lock wait, then a read that timed out). With the retry at most about 72 s (15 + 15 + 12 + 15 + 15). The case seen
  live is about 24 s: a cold read that took 11.6 s, the 12 s wait, then a 0.3 s read
  (rowan/workspace/glancediag/live/logs/live-015-run1.log).

## What the employee gets back

The tool result has `ok`, `exit`, `status`, Noteling's page counts (including `site`), and, with `find`, Noteling's
hits: role, kind, label, visible, enabled and frame. It also has a sentence when the glance failed, and
`glance_id`.

With Noteling 0.10.15, exit 3 (`status: "no_browser"`, unchanged) also says why:
- `reason`: `"no_browser_window"` (no on-screen browser window, or `app`'s browser isn't running) or
  `"page_not_read"` (a browser was found, but its page wasn't read in time). Any other value is left out.
- `bundle` (only with page_not_read, only if it is a bundle-ID shape): the browser Noteling found.
- `heldNow` (only with page_not_read, only a real boolean): true when that call switched the browser's page tree on
  and re-read it up to 6 times 0.5 s apart; false when the tree was already on and the page was read once.
- `retried` (only when the retry happened): `{waited_s: 12, first: {reason, heldNow}}`, the first answer. The
  rest of the result is the second answer.

A find can succeed with only hidden copies. Noteling's exit 0 means at least one match in the read, hidden
included (Quill's ruling on noteling#219), so a hidden carousel copy of "Add to cart" passes while the real
button lies outside a truncated read. Every find with hits (exit 0) therefore also has:
- `visible_hits`: how many matches are on screen. It is Noteling's own count `find.visible` when that is a plain
  integer from 0 to `count` (planned in Noteling, name not final; see Known limits); otherwise the hits whose
  `visible` is true. With neither (no usable count, `hits` not a list) it is left out and nothing is flagged.
- When `visible_hits` is 0: `status: "found_hidden_only"` and `ok: false`; `exit` stays 0 as Noteling said. The
  sentence is "Noteling matched N copies of that name, but none is on screen (all hidden or off-screen), so don't
  tell the human it's in view." ("1 copy" for one), followed by one of: the read stopped at Noteling's element
  limit and the one on screen may be in the part not read (`page.truncated`); the page was still loading
  (`page.loading`); or it may be further down the page, behind a closed menu, or a hidden carousel copy.

For existing callers only finds with at least one hit and none visible change (`ok`/true → `found_hidden_only`/
false). Exit codes, stored and status.json keys, and `screen_click_request` (which already refuses a hit that
isn't visible) are unchanged.

A hit's label can carry page words, because an "alike" hit names the control as the page does. Only known
page-count fields are passed on; Noteling's page text (`text`, only with `--full`) and `contains` never are.

## Where things persist

| Where | What | Who can see it |
| --- | --- | --- |
| Store table `glances`, audit log (`glance.recorded`) | Whitelisted fields only: time, run, ok/exit/status, numeric counts and `kinds`, `site` as host only, the asked name and role, match kind, count, unique, visible/enabled per hit, browser bundle asked for. With Noteling 0.10.15, only when present: `reason`, `held_now`, `browser_seen` (the bundle Noteling found) and `retried {waited_s, first_reason, first_held_now}`. One row per call, retried or not | Shared: Lookout and status readers |
| `<home>/shared/status.json` → `glances` | The newest 5 stored rows (the 0.10.15 fields only when the row has them) | Shared |
| Lookout Team page, "Recent glances" | The same rows; the status reads e.g. `no_browser (page_not_read), after a 12 s retry` or `ok, after a 12 s retry` | Shared (localhost GET) |
| The calling session's model context. Sessions run with `--no-session-persistence`, documented (read 2026-11-22, not tested here) as not saving the session to disk. A result too large to show would be saved to a file outside the home (README, "Execution and limits") | The full tool result, **including hit labels and frames** | The calling session; a saved file would be readable by the host account |
| `<home>/runs/*.mcp.jsonl` | The receipt only: tool name, arguments (`find`, `role`, `app`) and success. No result. (`synthetics/mcp.py` `Server.receipt`) | Private to the calling home |

**The asked name is stored as given.** `find` is the employee's own words, so the `glances` table, status.json and
Lookout show it. If an employee copies a label from an earlier "alike" hit into a new `find`, those page words
land on the shared surfaces. Ask by the name a person would say ("Add to cart"), not by a label read off the page.

The private run files are home data, like any other tool result. The leak expectation is 0 page words on the
shared surfaces: the project logs, status.json, Lookout and the `glances` table. On the private run files the kit
reports counts and doesn't fail.

## Refusals

| status | sentence |
| --- | --- |
| `noteling_missing` | Noteling isn't installed at PATH, so the screen can't be read. |
| `noteling_too_old` | Noteling too old (need ≥ 0.10.5). This covers an Info.plist version below 0.10.5 and output that has no JSON report (0.10.2 silently ignores `--json`; its human line is never parsed). |
| `no_answer` | Noteling exited without answering (it crashed or was stopped). A later glance may work. |
| `busy` | Another glance is still running on this Mac. Try again shortly. |
| `lock_failed` | The glance lock couldn't be opened safely (for example, a symlink sits at its path), so nothing was read. Tell your manager. |
| `timeout` | Noteling didn't answer within 15 s. |
| `launch_failed` | Noteling couldn't be launched. |
| `not_found` (exit 1) | The page was read, but no control by that name is on it. |
| `usage` (exit 2) | Noteling rejected the request as a usage mistake. |
| `no_browser` (exit 3), no reason (Noteling ≤ 0.10.14) or `reason: no_browser_window` | There is no browser window with a page in front, so there is nothing to read. Don't retry until the human brings a browser page forward. |
| `no_browser` (exit 3), `reason: page_not_read`, after the retry | A browser (BUNDLE) is open, but its page couldn't be read yet: a browser that was just opened or just switched on for reading can need several seconds to build it. Synthetics waited 12 s and tried once more. You may try one more glance a minute later; if that also fails, tell the human what you were trying to read. ("(BUNDLE)" is left out when Noteling gave none.) |
| `no_permission` (exit 4) | Noteling has no Accessibility permission. Don't retry: tell your manager, who can ask the human to grant it. |
| `found_hidden_only` (exit 0) | Noteling matched N copies of that name, but none is on screen (all hidden or off-screen), so don't tell the human it's in view. + why (element limit, loading, or further down / closed menu / hidden carousel copy). |
| `partial` (exit 5) | The page was only partly read (still loading, or too large to walk). A later glance may see more. |

Every refusal is a normal tool result with `ok: false` and is recorded like a successful glance.

## Testing

`tests/test_glance.py` replaces the reader seam (`glance.reader`) with a fake, and `open` with a stub script. It
checks these behaviours:
- the opt-in switch;
- argument building (no `--full`/`--contains`) and refusal of values that could be Noteling flags;
- kind word → AX role (`tests/test_glance_role.py`), with fakes that match `--role` as Noteling does, AX role only
  (`tests/noteling_roles.py`);
- the host-wide lock and the `no_answer` status;
- whitelisting into the table, status.json and Lookout;
- host-only `site`;
- the shape-based version gate;
- timeout cleanup;
- exit 3's reason and the one spaced retry (`tests/test_glance_reason.py`), with fakes built like Noteling
  0.10.15's `HeadlessRead.report()` (`noteling_roles.exit3`, checked against a live 0.10.15 line), including that
  the lock is free during the wait;
- hidden-only finds (`tests/test_glance_hidden.py`): `found_hidden_only`, `visible_hits`, the sentence and which
  count wins.

## Known limits

- The 12 s retry spacing rests on three live samples: Rowan's 0.10.14 runs (calls ~0.3 s apart never succeeded in
  96 s; 12 s apart the second succeeded) and one 0.10.15 run (cold read failed after 11.6 s, the next call 12 s
  later succeeded), plus one success after a 7 s gap in Codex's diag. One Google Chrome 158, one Mac. Untested on
  Safari, Edge or Brave. `held_now` is stored so live data can tune it.
- Chrome for Testing and Chromium aren't in Noteling's browser list, so with either in front the reason is
  `no_browser_window` (noteling #181 limits).
- `screen_click_request` has no retry: a click on a cold Chrome can still fail with `no_browser`. Click's exit 3
  carries no 0.10.15 reason on the no-page path, and a click retry needs its own decision before the first live
  click.
- Belief, not checked: the Claude CLI's MCP tool-call timeout is well above the ~72 s worst case. Nothing in
  Synthetics' code or docs sets one (searched `synthetics/`, `docs/`, README for MCP_TOOL_TIMEOUT/tool_timeout).
- The retry itself is untested live: no glance has run on Noteling 0.10.15 through Synthetics yet.
- `find.visible` is the field name proposed on noteling#219 (issuecomment-7335161487) for Noteling's visible-hit
  count; it isn't final or shipped. If Noteling ships another name, the per-hit fallback keeps working and the
  name is a one-line change.
- A truncated read that has some visible copy is reported `ok`, even when the copy the human sees wasn't read
  (it lay past the element limit). Only `page.truncated` tells; nothing flags it.

The live path needs a signed Noteling 0.10.5 and the human at an unlocked screen. It is the acceptance kit, not
the unit suite.
