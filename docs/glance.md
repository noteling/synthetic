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
- Noteling 0.10.15 is planned to accept kind words too. Synthetics always sends the AX value, so nothing changes
  for it.
- One glance runs at a time on the Mac: each takes the lock `synthetics-glance.lock` in the user's own temp
  folder (`getconf DARWIN_USER_TEMP_DIR`, so every home and worker finds the same one whether or not `$TMPDIR` is
  set; not world-writable `/tmp`) and waits up to 15 s for it (`busy` otherwise). The lock is opened with `O_NOFOLLOW`, so a symlink planted there is refused
  (`lock_failed`), not followed. This matters because a timeout kills the instances that appeared since the
  glance began; without the lock, two homes glancing at once could kill each other's instance.
- Noteling ≥ 0.10.5 is needed (`--read-page --json` and `--find`, noteling #131/#132). It is browsers only.
- OUT and ERR live in a fresh 0700 temp folder that is removed on every exit path.
- The read is capped at 15 s. On timeout, `open` is killed, and so is the Noteling instance it started (found as
  this app's executable run with `--json` that wasn't there before the launch). There are no retries: one glance
  launches at most one instance. The lock wait and the read each have their own 15 s cap, so the worst case for
  one call is about 30 s (a glance that waited its full turn, then a read that timed out).

## What the employee gets back

The tool result has `ok`, `exit`, `status`, Noteling's page counts (including `site`), and, with `find`, Noteling's
hits: role, kind, label, visible, enabled and frame. It also has a sentence when the glance failed, and
`glance_id`.

A hit's label can carry page words, because an "alike" hit names the control as the page does. Only known
page-count fields are passed on; Noteling's page text (`text`, only with `--full`) and `contains` never are.

## Where things persist

| Where | What | Who can see it |
| --- | --- | --- |
| Store table `glances`, audit log (`glance.recorded`) | Whitelisted fields only: time, run, ok/exit/status, numeric counts and `kinds`, `site` as host only, the asked name and role, match kind, count, unique, visible/enabled per hit, browser bundle asked for | Shared: Lookout and status readers |
| `<home>/shared/status.json` → `glances` | The newest 5 stored rows | Shared |
| Lookout Team page, "Recent glances" | The same rows | Shared (localhost GET) |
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
| `no_browser` (exit 3) | There is no browser window with a page in front, so there is nothing to read. Don't retry until the human brings a browser page forward. |
| `no_permission` (exit 4) | Noteling has no Accessibility permission. Don't retry: tell your manager, who can ask the human to grant it. |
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
- timeout cleanup.

The live path needs a signed Noteling 0.10.5 and the human at an unlocked screen. It is the acceptance kit, not
the unit suite.
