# Public-test Zoom observation (disabled)

Source checkout only, macOS with Command Line Tools. Build in this directory
with OUT set to a new private build directory:

    /usr/bin/swiftc Filter.swift FilterTests.swift -o "$OUT/filter-tests"
    "$OUT/filter-tests"
    /usr/bin/swiftc Filter.swift main.swift -o "$OUT/zoom-windows"
    shasum -a 256 "$OUT/zoom-windows"

Do not run the observer as a build test. Only filter-tests uses synthetic data.
A deployment review must pin the exact absolute path and executable digest
on the runner; a rebuilt binary needs a fresh review. Never accept either
from the meeting request. Hash verification assumes a trusted local account;
it does not protect against simultaneous replacement by another process.

The helper reads window metadata, not images. It returns a JSON array of
Zoom PID, launch time in epoch milliseconds (truncated), and window IDs
across all layers, including minimized windows. No titles or other apps' details
are emitted. The worker checks for one new window relative to the
Noteling baseline and checks continuity around each mic action. This alone
cannot identify a meeting: Noteling must still verify the meeting number,
binding and mic state. An extra dialog on any layer causes
refusal. Require matching PID, kernel start and window ID on every entry
and successful mic receipt; missing identity is not evidence of continuity.

Stage 1 requires a successful Noteling baseline (no meeting, prompt or
preflight; no "seen" counts on success) and exactly one already-running
copy. Empty and multi-copy tokens are valid native formats but ineligible
here. Exclude **all** baseline IDs, not just layer zero. Compare AppKit
launchDate only between helper snapshots. Compare native pid_started
against the token's kernel start digits, never against launchDate.
