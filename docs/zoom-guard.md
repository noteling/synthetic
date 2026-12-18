# Zoom dispatch guard

Worker wiring calls `synthetics.zoom_launch.guarded_join(home, run_id,
meeting_ref, start, number, password, meeting=…)` in a worker thread after checking
the private calendar target and permission to act. Never call the low-level
`launch_zoom` directly from wiring. This guard does not grant permission,
resolve a ref, or confirm a join.

The home stores an opaque attempt ID and HMAC-SHA256 of the UTC occurrence
start (offset-aware ISO input) and canonical Zoom number (9–11 ASCII digits).
The key is random per home in its private SQLite database, not in audit.
This protects logged digests, not against readers of the entire private DB.
A hash of the random browser ref is for correlation only. Another lookup,
password change, new event or worker restart cannot lift a claim. Another
occurrence start is independent, including a rescheduled meeting.

A claim commits before dispatch. Every outcome blocks another attempt,
even refusal. Managed dispatches require muted readback (below); older
dispatch records attest only OS acceptance. An uncertain result or
an outstanding claim found at worker recovery queues one urgent notice to
the human configured at claim time, even if the crash preceded dispatch.
Queueing does not guarantee delivery. No configured human means no claim.

After checking Zoom, microphone state, and outstanding work, an operator
can release a **settled** guard by exact ID from the alert or join audit:
`synthetics --home HOME zoom-clear join-…`. This does not dispatch anything.
Clear only when it is safe for another request (including pending redelivery)
to dispatch. Unknown, unresolved and already cleared IDs are refused.

Satchel keeps attempt records but never exports the home HMAC key. Without
that key, the restored home refuses **all** joins while any attempt remains
uncleared. Check each one before using zoom-clear; worker recovery settles
interrupted claims. Only after all are cleared can a new claim create a key.

## Managed audio (offline only)

Live launch remains disabled. Without a Stand sender the worker refuses
before checking the binary, collecting a baseline or claiming a join.
`zoom_launch._AUDIO_SHA256` pins the Noteling 0.10.50 **executable**,
not the DMG. A different build requires a reviewed pin update. Set the
constant to `None` to disable audio again. This is not a per-meeting permission prompt;
requests cannot choose an executable or enable dispatch. The worker
checks the fixed absolute executable (no symlinks) and digest before
baseline. As with other desktop actions this assumes a trusted host:
it does not prevent replacement during a call.

The browser checks the calling run supports Claude Floor before spending
the reference. The worker repeats this check before baseline. A legacy run
without executor metadata uses the effective brain, as at Floor attach.
Tests use fake native calls, not a real meeting:

1. Capture a private baseline. Never read or change Zoom preferences.
2. Claim, then dispatch once. Bind only to a new meeting matching the
   target number. After OS acceptance observe read-only `--ensure audio`
   for at most 10 seconds (20 observations, half-second pauses). Only
   exit 3 with a clean unbound `no_app` or `no_meeting` permits waiting.
   Require a verified-number, no-press `not_joined` receipt before the
   deadline, then require a fresh matching read before proceeding.
   Already joined, ambiguous, unknown or late stops entry. The bound
   is an offline policy, not a measured Zoom startup time.
3. `--ensure audio_joined` may press Join Audio at most once and report mic
   state. Accept `muted`; on `unmuted` immediately require verified
   `--ensure muted`. Missing readback (including exit 13) is not success.
4. On possible dispatch without complete confirmation, attempt one bound
   leave and settle uncertain, including if leave itself fails. Do not
   retry or touch an unrelated window. A worker crash can prevent cleanup;
   recovery alerts are not proof of leaving.

There may be a short **unmuted interval** on connection. This sequence
cannot guarantee silent entry. Live use remains blocked pending native
readiness and a consented check of controls and actual entry state (#298).

### Stand handoff (offline only)

The browser controller owns one meeting across tabs and turns. The guard
requires a dedicated Stand transport **as well as** the pin and readiness
rule. The worker constructs the transport only on macOS with
an exact match on both canonical employee home and employee ID against
`stand_transport._RUNNER` (None until separately reviewed deployment).
The sender rejects Attend and End for any other home. It contacts
only an already running, opted-in Stand via ~/.stand-ipc/control.sock.
Check effective user ownership and exact directory/socket modes 0700/0600
on each request. These checks assume trusted same-user processes, not peer
authentication. Send one JSON request through write EOF and require exactly
`accepted\n` through read EOF within a shared two-second socket deadline.
No retry, app launch, settings change or fallback to a manual link.
A lost response can still mean Attend was acted on; attempt matching End.
Stand rechecks home and opt-in. An unavailable or disabled receiver may
prevent cleanup; inspect the panel manually on uncertainty.

After confirmed mute, send Attend with the absolute home and a fresh
`stand-<lowercase UUIDv4>` (Stand 0.3.1 protocol). Never use manual
links. Require explicit acceptance and, within five seconds, the same
home's authenticated Stand pending session naming this ID and this
still-running turn as yield target. Only then report **dispatched**
to the tool. Yield now: the meeting cannot attach during this turn.

The durable attempt remains claimed. A worker thread allows 75 seconds
from pending confirmation (including the default 45-second yield grace).
Floor marks the lease after emitting ready. The worker checks the live
lease, matching meeting, yield target and running meeting run together
with settlement. This proves local Floor readiness, not room playback.
No proof before timeout, shutdown before proof or failed Attend: request
End for that exact ID and attempt bound Zoom leave even if End fails.
Before Attend, leave on uncertainty without contacting Stand. One urgent
uncertainty notice, no automatic retry. A confirmed session stays bound
until browser-controller shutdown (not tab close), which requests End
and leave once. Teardown failure raises locally, not a second settlement.
Crash recovery settles outstanding claims uncertain but cannot send End.
Automatic room-end detection and live teardown checks remain outstanding.

### Noteling provider (fixture tests only)

`noteling_audio.prepare` defaults off. The guard passes an explicit opt-in
only after checking the pin.
Each command runs separately, never in a shared session. Noteling owns
baseline authentication and window binding. Require a single Zoom process
at baseline and a verified number receipt on subsequent commands. Pass
the meeting number on stdin only.

The guard asks for cleanup on uncertainty, but this provider refuses to
press anything if the initial read found joined or unknown audio. It
also stops on Join Audio exit 13 `no_readback`: the provider sets a boolean.
Settlement adds “Join with Computer Audio may be showing” to the same
urgent message, never the provider output. A crash before settlement
leaves only the generic recovery warning. No confirmation,
retry or bound leave in that case. These stops can leave the meeting open;
check the mic manually.

Only Join Audio exit 12 `state_changed` with no press and prior state
`not_joined` indicates an autonomous change. Any other exit 12 or
`app_ambiguous` stops all further bound actions, including bound leave.
The receipt has no new mic state, so read audio once more without pressing.
Only a verified joined state with mic readback can complete this step.
Other uncertain outcomes after attempting Join Audio permit one bound
leave attempt, never a retry of the join or mute.

**Independent Leave (disabled public-test runner only).** If dispatch
is uncertain or cleanup cannot verify a bound leave, the scoped worker
can ask pinned Noteling once for `--ensure recover` with a fresh token,
no baseline and no meeting number. This is not another bound action:
Noteling must independently enforce eligibility and check user activity.
Never enable on a shared desktop. The worker requires exit zero, success,
a press and a left receipt within 15 seconds. Even that receipt is not
an independent window-clear check. The worker records the cleanup result
in `join.cleanup` even before Floor confirmation; it does not clear an
uncertain ledger entry or authorize a retry. A late OS dispatch, worker
crash or native refusal can still leave a meeting open. Keep an independent
supervisor and verify window clearance before live activation.
