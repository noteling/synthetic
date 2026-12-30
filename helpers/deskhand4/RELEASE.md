# Deskhand team release (macOS only)

**Block on fills:** from the first release that tolerates frames in a page from a plan, no kit and no GO may
allow a fill of a page with frames until a read-only look at real frames has been reviewed. The installed
helper could do such a fill; only kits and GOs prevent it (docs/deskhand4.md, "Frames").

Manager only after independent GO for this exact commit, tree and SHA256SUMS
digest. This is a local install with an Apple notarization submission, **not**
authorization to grant permissions, launch a job or use the old diag worker.
No concurrent writers, helper runs, shared directories, untrusted ACLs or
moving ancestors. Trust the private manager log and external pins, not an
incoming app. This is not protection against a malicious same-user process.

1. Use a dedicated clean full clone, trusted Git configuration and clean shell
   (no Git, SDK, compiler, injection or Python overrides). Verify the manifest
   digest against the independent GO and check every file with
   `shasum -a 256 -c SHA256SUMS` in the kit. Compare the two lines of
   `pin` to `git rev-parse HEAD HEAD^{tree}` in the clone. Verify release.py
   and check_dr.py against those blobs **before** executing either. Never
   generate a replacement pin or digest locally to make checks pass.
2. DESKHAND_ROOT defaults to /Users/david/projects/synthetics/.synthetics/management.
   The release goes to the exact reviewed
   /Users/david/projects/synthetics/.synthetics/management/screen-guard/deskhand4/Deskhand 4.app
   and is **not** installed there: the helper works only from /Applications/Deskhand 4.app (step 6).
   Release29 and earlier stay untouched in screen-guard/deskhand. An override must match the root exactly, even with copied
   history. Changing the pin requires owner clearance and fresh review,
   separate from AX and Screen Recording. Root, screen-guard and its deskhand4
   subdirectory must already exist, canonical absolute directories owned by
   the releasing user. Root must not be group- or other-writable (0755 OK).
   Both screen-guard and deskhand4 must be exactly 0700. Do not chmod
   existing shared directories. Leave
   Deskhand 4.app absent on the first release there. Keep the original verified first.dr
   outside the install directory, with its separately saved SHA256.
3. Export NOTARY_PROFILE (existing notarytool Keychain **profile name only**)
   and optionally DESKHAND_SIGNER (full Developer ID Application identity,
   default in release.py). No account details, passwords or keys. A corporate
   deployment requires its own reviewed root pin, signer and profile, and supplies an independently
   approved requirement pin for its own team (same identifier and Apple
   certificate constraints, different OU). No automatic enrollment or migration.
4. From the clone, with the four nonsecret inputs supplied by the manager:

       /usr/bin/python3 -IB helpers/deskhand4/release.py --dry-run "$KIT/SHA256SUMS" "$REVIEWED_SHA" "$FIRST_DR" "$DR_SHA"

   Dry run reads settings, pins, local Git and destination history only. No
   write, build, credential lookup, signature validation or network. Check
   the printed destination and replacement decision. After GO only, remove
   --dry-run for one real execution. There is no unsigned or skip-notary mode.
   A missing certificate fails codesign; a configured but invalid profile can
   fail after signing. A successful release requires Accepted, staple and
   validate, exact signer, strict DR checks and a successful JSON selftest.
5. Require exit 0 and compare release.log (JSON lines in screen-guard/deskhand4)
   with the reported hashes and the released Contents/MacOS/Deskhand. Bundle SHA
   uses the diag6 placement definition (sorted paths, modes, regular file hashes;
   excludes xattrs and timestamps). Preserve the private stage: on swap the
   previous path in the log points to the old app for manual rollback review.
   swiftc TMPDIR and module cache are staged; Apple-managed caches, logs,
   Keychain activity and notarization records can persist outside the stage.
   Keep the notarization archive private.
6. The file for other people is `archive` in the log, Deskhand-4.zip, with its SHA-256 (`archive_sha`).
   It was packed after stapling, unpacked again and compared. Take the program's SHA-256 for `form-prepare.json` only from
   `binary` in the finished line of release.log, never from a `.stage-` folder: an app that isn't notarized yet has the
   same SHA-256, and nothing later would notice. Installing on our own Mac goes the same way as anywhere else
   (docs/forms.md, "Setting it up on a Mac"): unpack this file and put the app into /Applications. Installing it,
   attaching it to a public release and any permission are separate decisions of the manager.

Any error, interruption, unexpected prompt or uncertain result: STOP. No
automatic retries, cleanup, rollback or rebaseline. Publication is atomic;
the log and publication are **not** one transaction. Inspect in-progress,
.stage-*, destination, log and Apple submission status manually; the new
app may already be installed. A lock or incomplete history requires manual
resolution before another release. Never launch a staging copy.

### Nested AgendaViewer

Use release.py only, not build.sh (local development). The release builds
both executables from the pinned blobs, each for arm64 and x86_64 and macOS 14 (MACOS in release.py). Check the unsigned child against
UNSIGNED in release.py; any rebuild drift requires new review. Sign
Contents/Helpers/AgendaViewer.app first (local.synthetics.deskhand4.viewer,
same Developer ID Application identity as parent, hardened runtime,
timestamp, no entitlements). Verify strictly against the expected identifier,
Apple anchor, certificate fields, OU and exact CN. Only then sign the parent,
verify its original DR and submit the outer app archive. Recheck the nested
signature and signed digest after staple and at destination. No deep signing.
Compare the new viewer field in the release log against the installed
Contents/Helpers/AgendaViewer.app/Contents/MacOS/AgendaViewer SHA256.
Preserve previous stages including legacy single-bundle releases. Report
both signed binary digests. Whoever starts a worker names them, so no source
repin is needed; approval to run a new release is still separate. No launch of the viewer during release.
