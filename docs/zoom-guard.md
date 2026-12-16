# Zoom dispatch guard

Worker wiring calls `synthetics.zoom_launch.guarded_join(home, run_id,
meeting_ref, start, number, password)` in a worker thread after checking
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
even refusal. Dispatched means only OS acceptance. An uncertain result or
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
