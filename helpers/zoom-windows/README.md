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
Zoom PID, launch time in epoch milliseconds (truncated), and layer-zero
window IDs, including minimized windows. No titles or other apps' details
are emitted. The worker checks for one new normal window relative to the
Noteling baseline and checks continuity around each mic action. This alone
cannot identify a meeting: Noteling must still verify the meeting number,
binding and mic state. An extra normal dialog can cause refusal.
