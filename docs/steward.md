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
There is no approval ledger, installer or service in this increment.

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
