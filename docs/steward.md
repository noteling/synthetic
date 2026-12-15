# Steward: inspect a proposal

    python3 -m synthetics steward inspect 0123456789abcdef0123456789abcdef

This reads an existing local proposal and prints JSON. It **cannot approve,
install or run anything**. Success (exit 0) means the bundle passed structural
checks at inspection time. The digest identifies bytes, not a trusted author
or an execution. Contributors are claims, not verified identities. Review
evidence separately as untrusted text; the report includes its name, byte
count and SHA-256 but not its contents. On refusal (exit 1), check the ID,
account, tree, manifest, evidence or expiry according to the error code.
No successful digest is returned on refusal.

The only proposal is to create Synthetics-meetings directly under the account
home. The report describes required future checks; **none of the target
checks run now**. A matching owned real directory with mode 0700 would need no
change. Links, mismatches and races must stop the action. An independent
postcheck must verify type, ownership and mode. No reading contents or
removing a directory on rollback. Any future approval needs actual provenance,
runtime and policy pins, fresh expiry and host checks, and separate review.
Inspection has no execution authority. For the separate installer see below.

## Bundle format (v1)

Account home means pwd.getpwuid(os.geteuid()).pw_dir, not the working
directory, HOME, SYNTHETICS_HOME or --home. Root and homes not owned by
the effective UID are refused. Below this trusted directory the exact layout is:

    .synthetics-steward/inbox/<artifact>/manifest.json
    .synthetics-steward/inbox/<artifact>/evidence.txt

All three child directories must be 0700. Both files must be nonempty,
regular, 0600 and single-link. All must be owned by the account. No symlinks
or other entries inside the bundle. Inspection creates nothing. The reader
opens relative to held directories and rechecks names and metadata to catch
changes. This helps prevent mistakes, **not** tampering by a process under
the same account. It is neither an atomic snapshot nor an OS security boundary.

Evidence is UTF-8 text up to 65536 bytes (LF allowed; no other Unicode
control or format characters). The manifest is a UTF-8 JSON object up to
8192 bytes, with exactly these keys and no duplicates:

* v: integer 1
* artifact: the supplied ID, 32 lowercase hexadecimal digits
* operation: the string meetings.mkdir
* contributors: 1–16 distinct strings, each employee- and 32 lowercase hex digits
* expires: a future UTC instant formatted YYYY-MM-DDTHH:MM:SSZ
* evidence_sha256: 64 lowercase hex digits hashing the exact evidence bytes

No caller-specified paths, commands, effects or extensions. The external
digest is SHA-256 over ASCII steward-v1 followed by one NUL byte, then
evidence.txt and manifest.json in that order. Each record is filename length,
ASCII filename, permission mode (384 decimal), content length and exact file
bytes. All integers are unsigned 64-bit big-endian. Whitespace counts.

## Optional rehearsal: two independent reviews

This is a disposable local exercise, **not an installation step**. All
responses are dry_run=true, executable=false and approved=false. Nothing
consumes a positive result. The separate installer must start with fresh IDs,
installed pins, reviews and checks at start time. Never promote a dry ledger.

Use a prepared private inbox as above. The owner at a terminal, outside
an employee session, selects an active local company member home and
2–16 distinct active employee IDs (not aliases):

    python3 -m synthetics --home MEMBER_HOME steward dry-init REVIEWER_ID REVIEWER_ID

Use dry-reset with the same syntax to replace the list for that company,
invalidate all earlier reviews and retain history. No delegated grant
substitutes for this list. Company mode over a remote server isn't supported.

In running employee sessions, use these subcommands after
`python3 -m synthetics steward`. The session identifies the employee, not
--home. ARTIFACT and DIGEST come from inspect; ID and REVIEW_DIGEST come
from dry-submit. Use the full lowercase hex strings.

    dry-submit ARTIFACT DIGEST --all-contributors-listed
    dry-show ID
    dry-approve ID REVIEW_DIGEST --reviewed-provenance-and-effects
    dry-verify ID REVIEW_DIGEST
    dry-revoke ID REVIEW_DIGEST

The submitter must list themselves and **every** contributor. Reviewers:
compare the show report with the proposal, evidence bytes, actual authors
and intended effect independently. If provenance is uncertain or the list
incomplete, do not attest. The software checks membership and conflicts
against the list, not the truth of those assertions. Two different listed
reviewers outside the contributor set must attest. Only dry-verify exit 0
means the quorum checked out at that instant. Show can succeed with a
stale or revoked record. Look at reason: two_reviews_required means more
reviews are needed; expired, policy_changed or pins_changed require a new
submission; inactive_employee requires a roster check. Either recorded
reviewer in a running session at their original home and company may
permanently revoke, even after retirement, rotation or loss of the bundle.
Repeating revocation is safe.

REVIEW_DIGEST hashes ASCII steward-review-v1, one NUL, then compact
key-sorted ASCII JSON of the submit pins (omit review_digest, audited,
dry_run, approved and executable at top level, and status). It binds the
inspect report, contributor list, employee/run, hashed home identities,
account, random ID, local policy and generation, timeout and on-disk
Python and module fingerprints. It does not prove what code was loaded.
External changes are not atomic with the SQLite transaction.

Only the private account ledger .synthetics-steward/dry.sqlite3 (0600)
records decisions and refusals. Parser errors precede auditing. If
audited=false, do not assume anything committed or rolled back: check
dry-show and the ledger before retrying. Check clock, locks, ownership,
schema and unexpected sidecars; preserve suspect files for inspection,
don't delete a journal to force progress. Same-account processes can
alter files or strip session variables. This is an audit aid, not isolation.

If the very first dry-init failed and a retry reports wrong_schema, stop
all dry clients. Only if the owner confirms dry.sqlite3 is a newly created,
empty regular file with no sidecars and no prior history, move it aside
for inspection and repeat dry-init. Never apply this to a live ledger.

## Installed decisions (opt-in macOS GUI service)

Checking out or upgrading the engine does not install or enable Steward.
Dry approvals cannot authorize an installed request. The separate private
live.sqlite3 starts disabled. Stop prevents new starts; it does not cancel
an operation that already committed START. A stopped installation must
drain and rotate to a new disabled generation before enabling again.
Rotation preserves history and spent IDs but invalidates old queued work.

The submitter lists all contributors and explicitly consents to automatic
notices from their home to themselves and the configured manager. Review
the entire returned pins object: in particular the report and provenance,
operation (only meetings.mkdir), target metadata or absence, account and
company, installed generation, release and interpreter, employee homes and
reviewer scope, submitter and run, request ID, consent and 30-second limit.
Two distinct eligible non-contributors attest to that same review digest;
the submitter must then explicitly queue it. Status is historical, not a
guarantee it remains eligible. Revocation before START blocks execution.

Hash only the complete pins object, not its response envelope. Use SHA-256
over ASCII steward-live-v1, one NUL byte and Python json.dumps(pins,
sort_keys=True, separators=(",", ":"), allow_nan=False) encoded as ASCII.
Small encoding vector (not a valid request; no trailing newline):

    printf 'steward-live-v1\0{"consent":true,"timeout_seconds":30,"v":1}' | shasum -a 256
    9cc4c1756a228c1d9b5d1869b9abce0ced34101b411a3e8a993c4b5125b42441

After staging, BEGIN IMMEDIATE rechecks the source, installed pins,
reviewers, target and expiry. A *_changed refusal means inspect the drift
and submit afresh; *_unavailable means restore access and verify status.
For invalid_history or invalid_record stop processing and preserve the
ledger and sidecars. With audited=false even commit status may be unknown.
Never infer that a missing reply means the operation did not run.

START spends the ID even on failure. The child may only create the private
Synthetics-meetings directory under the account home or leave a matching
one unchanged. Parent checks identity independently; this is not atomic with
filesystem changes. Lost proof or orphan recovery leaves uncertain: inspect
the actual target and audit before owner reconciliation. Reconciliation
clears the block, never repeats or undoes the effect. Local status is
authoritative. Receipt retries reuse outbox keys; enqueued does not mean
delivered. Same-account tampering remains outside the trust boundary.

### Release and activation

Only Root via Board runs the reviewed local paste in an owner terminal,
never an employee session. This is audit and accident protection, **not
isolation** between programs on the same account. Trust the OS, Python
installation and reviewed paste. There is no download or pip step.

Release reviewers: from the clean reviewed commit, run
`python3 -I -S -B scripts/steward_release.py FULL_COMMIT PRIVATE_PATH`
with umask 077 in a canonical private location outside the checkout.
Compare independent builds, inventory and hashes. Set the archive to 0400
in a 0700 directory. Generate the line with
`synthetics.steward_boot.paste(pins)` from that same revision. Pins are:

* archive and executable: canonical absolute paths; release and runtime:
  corresponding SHA-256 hex digests, independently checked.
* policy: ASCII JSON string using the compact sorted encoding above with
  v=1, manager employee ID, homes mapping employee IDs to canonical absolute
  home paths, scope array of eligible reviewer IDs. config: SHA-256 hex of
  that ASCII string. Check company, identities, homes and Fieldpost routes
  (including submitter self-route). Paths and policy are not secrets.

Review the **entire** line and compare the terminal preview. INSTALL runs
two disabled service checks with fresh generations, unloading the first.
Only type ENABLE if both pass and the policy still matches. The GUI job
com.synthetics.steward.v1 runs on load and every 30 seconds. No GUI or
unexpected loaded definition: stop and investigate; never run it manually.
If interrupted or the reply is lost, check status, not the lifecycle file.
Cancellation at ENABLE leaves a disabled installation; uninstall before retry.

### Installed commands

Use the absolute account path to ~/.synthetics-steward/steward-live.
Session commands, in order (revoke is optional before START):

    submit ARTIFACT SHA256 --all-contributors-listed --consent-to-automated-notices
    show ID
    approve ID REVIEW_DIGEST --reviewed-provenance-and-effects
    revoke ID REVIEW_DIGEST
    queue ID REVIEW_DIGEST

Owner operations:

    ~/.synthetics-steward/steward-live status
    ~/.synthetics-steward/steward-live stop
    ~/.synthetics-steward/steward-live reconcile ID REVIEW_DIGEST --inspected-target-and-audit
    ~/.synthetics-steward/steward-live uninstall

Stop first for updates. Allow in-flight work to finish; inspect uncertain
effects before reconciliation. Check outstanding notices before uninstall:
they warn but do not block retirement; automatic retries cease with the job.
Uninstall stops, waits for drain, verifies and unloads the job and removes
its matching plist. It retains the wrapper, release, config, ledger, audit
and meetings directory. Check status again. A fresh reviewed paste rotates
the retired installation; never swap code under a running service.

### Emergency recovery (owner only)

If the wrapper or interpreter is damaged, verify the account and job identity
against the reviewed definition first. Do not unload a foreign job. In the
affected GUI account, prevent relaunch and then unload:

    target="gui/$(id -u)/com.synthetics.steward.v1"
    /bin/launchctl print "$target"
    /bin/launchctl disable "$target"
    /bin/launchctl bootout "$target"
    /bin/launchctl print "$target"

Confirm service not found in a working GUI domain; other errors do not
prove absence. Emergency unload may interrupt an action and **does not
stop the ledger**. Preserve the plist, entire private directory including
SQLite sidecars and lifecycle.json, and target. Treat possible starts as
unresolved. For interrupted publication or drift, arrange reviewed repair
of the exact pins and inspect audit and target before reconciliation.
Do not delete locks, reset history, bootstrap or clear the persistent
launchctl disable override as a shortcut to recovery.
Reinstalling does not clear that override: bootstrap will fail while it
remains in effect. If the reviewed repair calls for reinstalling, it must
explicitly clear the override for the verified GUI service before bootstrap.
