# Corp upgrade: from a single-box laptop to the company server (corp deploy CD5)

For a company whose people run Synthetics on their own laptops, each laptop a single box (its project and company
memory in local SQLite files), and whose IT now runs a relay on its own server and Postgres. After this sheet every
laptop reads and writes project and company memory on that server.

- **IT** deploys the relay once (relay repo `docs/operating.md`) and issues tokens and grants for everyone.
- **The owner of each laptop** (the person at the terminal, never inside an employee session) runs the per-laptop
  steps. `synthetics upgrade check` tells them what is left at any point and changes nothing.
- The steps and their order are the ones the storage rehearsal kit ran end to end on a throwaway root (12-11, 37/37
  under kit.run). The corp proof kit (CD7) runs this sheet itself, including the rollback.

## Known and assumed

| | known (after `upgrade check` runs on the laptop) | assumed until then |
|---|---|---|
| engine | the `engine:` line: version, commit when run from git, Python | a 12-08/09 build, before storage P1 (#244): no `upgrade`, no `company join` |
| homes | every home on the root, each one's worker running or not, company.json or not | one root per laptop, several homes on it, no company.json anywhere |
| project memory | each local project log: entries, grants on or off, which homes have no grant | local SQLite only (`<root>/projects/<P>/memory.sqlite3`) |
| company log | entries in `<root>/company/memory.sqlite3` | local, with entries |
| backups | with `--backup-dir`: the newest Satchel per home and whether it is from today (UTC) | none |

`upgrade check` makes no network call; `synthetics doctor` checks the server (health, pin, token) once a home has
company.json.

## IT, once

1. Deploy the relay on Postgres (relay `docs/operating.md`, **Deploy with Postgres** and **Running the copies**).
   Put `connect_timeout=10` in the superuser's conninfo file; `init` carries it into both files it writes, reads the
   superuser file once and never stores it:
   `python -m relay --pg-conninfo-file su.conninfo init --owner-conninfo-out owner.conninfo --app-conninfo-out
   app.conninfo`. Then run the copies with the systemd unit or the container. What we tested: the systemd unit's
   start commands (`ExecStartPre`, `ExecStart`) run for real in the relay's tests; its hardening lines are checked
   by text only. The container image (`Dockerfile.postgres`): **we have not built or run it** (no docker or
   podman on the team's host; its files are checked by text only), so treat it as untested.
2. Check it: `GET /v1/health` answers 200 with `"ok": true`. Its reason codes are in the relay's `docs/operating.md`
   (**Health check**); they are not repeated here.
3. Tenant, company log, tokens (owner file): `python -m relay --pg-conninfo-file owner.conninfo tenant add T`, `... company add T`, then one file `employees.csv` (columns
   `person,employee-id`, one row per home on every laptop) and `python -m relay token issue-batch T --employees employees.csv
   --out-dir D`. That writes `D/<person>/<employee-id>.token` for everyone, all or none. Hand each person their
   `D/<person>` folder (0700) by your usual secure route.
4. Two grant batches, at two points of the laptop steps below. `grant-batch` never lowers a grant (a write it finds
   stays write, shown `kept write (asked read)`), is idempotent, and a rerun completes a batch that stopped:
   - **project grants**, after the project imports (laptop step 7), with `--project` only and no `--company`, so the
     company log is not touched before its own import: `python -m relay --pg-conninfo-file owner.conninfo grant-batch
     T --employees employees.csv --project P:write ...`
   - **company read**, after the company import (laptop step 10): `python -m relay --pg-conninfo-file
     owner.conninfo grant-batch T --employees employees.csv --company read`. Anyone whose company grant came in the
     bundle (the root's delegate holds write) keeps it.

   To lower or remove one grant on purpose, use the per-grant path, never a batch: `company grant T EMPLOYEE read`,
   `project grant T P EMPLOYEE read`, or `company revoke` / `project revoke`.

Per person that is no IT command at all beyond the shared batches: 3 commands cover everyone (issue-batch, and the
two grant-batches). The laptop's owner runs 1 join command.

What IT's batch commands can refuse, one line each:

- `grant-batch` with neither `--company` nor `--project`: `usage_error`, nothing is granted. Give one or both.
- `company import` says `grant_conflict` (the server already grants someone another mode than the bundle): a company
  grant was made before the import, against this order. The import wrote nothing; `company revoke T EMPLOYEE` for the
  named person, import again, then rerun the company read batch.

## Per laptop, in order

`H` is any home on the laptop's root. `D` is a new 0700 folder outside any git tree. Each step names its rollback.

1. **stop** every worker on the root and anything that reads homes (`launchctl list | grep com.synthetics`;
   `launchctl bootout gui/$(id -u)/<label>` for each); step 4 lists any still running under `stop_workers`.
   Rollback: load them again.
2. **Satchel** backup of each home with the old engine, before anything changes: `synthetics --home <each home>
   home extract --out D/backup`, then check each archive with `home verify`:

       synthetics --home H home verify D/backup/satchel-EMPLOYEE-STAMP.tar

   Rollback: none needed; this is the rollback of last resort (reinstall the old engine, `home recreate` from the
   archive).
3. **install** the new engine, one install per laptop, from the release the relay pins (`engine_version` in
   `/v1/health`). Upgrade pip first (stock macOS pip 21.2.4 installed a broken `UNKNOWN-0.0.0`; README):
   `python3 -m pip install --user --upgrade pip`, then `python3 -m pip install --user
   git+https://github.com/noteling/synthetic@<release tag>`. Rollback: reinstall the old build.
4. **upgrade check**: it reads every home and log read-only and lists what is left, in this sheet's order:

       synthetics --home H upgrade check --backup-dir D/backup

   It exits 0 whenever it could read the root: it is a report, not a pass. Its first line (and `summary` in
   `--json`) says `N steps remain` or `nothing remains`; read that, not the exit code. A backup line names the
   newest archive by file name and date only and says `not verified: run synthetics home verify <file>`.

5. **project push --all --out**: one bundle per project with entries; nothing is renamed yet.

       synthetics --home H project push --all --out D/projects

6. **project import**, IT on the relay, one per bundle: `python -m relay --pg-conninfo-file owner.conninfo project import T P
   D/projects/P.bundle --by NAME`. Rollback before step 8: nothing on the laptop has changed.
7. **project grant** for every home on a project that had grants off on the laptop: the import closes it with no
   grants (rehearsal finding 12-11). IT runs the project grants batch (IT step 4, `--project` only, no `--company`).
   Without a read grant, step 9's `--confirm` refuses with `no_read_grant`, prints the `project grant` line
   IT runs, and renames nothing. `upgrade check` also names each missing one under `grant` (`python -m relay project grant T P
   <employee-id> write`): use those lines as a fallback, for one or two homes, not as the main path. A project that
   had grants on keeps them; a home with no grant there loses read in company mode unless IT grants it.
8. **company join** puts company.json (0600) in every home, all or none. Dry run first, then `--confirm`:

       synthetics --home H company join --server https://relay.corp.example --tenant T --token-dir D/person --all-homes
       synthetics --home H company join --server https://relay.corp.example --tenant T --token-dir D/person --all-homes --confirm

   It never grants or pushes; it prints the next commands. Rollback: remove company.json from every home.
9. **project push --confirm D/projects**, for each project: checks server head = bundle head = local head and the
   folds, then renames the local file to `memory.sqlite3.pushed-<head>-<utc>` (kept).

       synthetics --home H project push P --confirm D/projects/P.bundle

   Rollback (no server writes yet): rename the pushed file back to `memory.sqlite3`, remove company.json from every
   home, then rebuild the project folder:

       synthetics --home H project export P --rebuild

10. **roster company push --out**, then IT's `python -m relay --pg-conninfo-file owner.conninfo company import T
    D/company.bundle --by NAME`, then `--confirm` (it refuses while a project is unpushed):

        synthetics --home H roster company push --out D/company.bundle
        synthetics --home H roster company push --confirm D/company.bundle

    After the import, IT runs the company read batch (IT step 4); it keeps the write grants the bundle brought.
    Rollback: rename `company/memory.sqlite3.pushed-*` back to `company/memory.sqlite3` and remove company.json from
    every home.
11. **start** the workers again.
12. **doctor** in each home: `company_ok` means health ok, pin matches, token accepted.

        synthetics --home H doctor

13. **cost defaults** (required; see **0.2.0 -> 0.2.1: cost defaults** below). `upgrade check` now says
    `nothing remains`.

**Back to a single box after real writes on the server:** the server's log is exported by IT
(`python -m relay project export T P --out D/P.bundle`, `python -m relay company export T --out D/company.bundle`), company.json is
removed from every home, then:

    synthetics --home H project pull P --from D/P.bundle
    synthetics --home H roster company pull --from D/company.bundle

## 0.2.0 -> 0.2.1: cost defaults

Required on every laptop, whether or not it moves to the server. Older homes ran with the full, uncut snapshot
(context_budget `measure`) and no compact routine, so each session's context grew without limit.

What changed in 0.2.1:
- context_budget defaults to `enforce`: a home that never set the key gets the capped, layered snapshot at its next
  session, with no command. An explicit `measure` or `off` is still obeyed; that is how to keep a home off.
- `init`, `setup` and `hire` seed the dream and compact routines (`init --routines none` seeds nothing).
- A home on enforce without a compact routine has a capped snapshot that is never compacted. `doctor` and
  `upgrade check` name it: "enforce but no compact routine".
- An hourly review may skip a due time when nothing changed since its last review (docs/routines.md "Idle skip").
  New routines have it on; an older hourly-check or team-review routine shows "idle skip not set".

The one command (owner, at the terminal; a dry run unless --confirm, one line per home, before -> after):

    synthetics --home H upgrade cost-defaults --all-homes --by NAME
    synthetics --home H upgrade cost-defaults --all-homes --by NAME --confirm

A manager employee may run the dry run (without --confirm) from its session, so it can show the owner what will
change: on its own home always; with `--all-homes`, or another `--home`, only while it holds worker.manage covering
each of those homes (otherwise it is refused, naming worker.manage and the homes left uncovered). A session's report
lists only the home path, the routine changes and the context_budget mode change. `--confirm` is refused in every
session.

It seeds the missing dream/compact routines and, for a home set explicitly to `measure` or `off`, queues one runtime
request for `enforce` (its other context_budget fields kept; recorded with --by; the worker restarts through the usual
path). A worker started without --runtime-config gets an instruction line instead: set `"context_budget": {"mode":
"enforce"}` in its runtime.json, or remove the key. It turns the idle skip on for an hourly routine that never set
it (an explicit `off` is obeyed). `--keep HOME` (repeatable) leaves a deliberately-off home alone. `--keep-idle HOME`
(repeatable) applies everything else but leaves that home's idle skip unset, for a home whose owner has not agreed
yet. A second run changes nothing.

Check: `synthetics --home H doctor` shows no `cost_defaults` warning, and the next run record's `context_budget.mode`
is `enforce`.

Cost limits: `--budget` (per session, USD) stops only Claude sessions. The Codex executor has no per-session cost
cap yet (it reports tokens, not USD); a home on `--brain codex` is bounded only by its timeout and daily limits.

## 0.2.1 -> 0.3.0: idle skip

One step, at the owner's terminal, after installing 0.3.0 and restarting the employees. It lets an hourly review skip
a due time when nothing changed (docs/routines.md "Idle skip"). Employees set up with the v0.2.1 release don't have
it on. Until then everything works, but every hourly review starts a session, which costs more.

It is the same command as above. The first line only shows what would change; the second changes it. If you installed
with `/usr/bin/python3`, use that instead of `python3`:

    python3 -m synthetics --home H upgrade cost-defaults --all-homes --by NAME
    python3 -m synthetics --home H upgrade cost-defaults --all-homes --by NAME --confirm

## One engine per laptop, one per relay

The relay checks the engine installed beside it file by file (`relay/PROJECTS_PIN`) and a laptop checks its own
engine against the relay's `pin_files`. Each side imports one `synthetics` package: keep exactly one install per
laptop (and one in the relay's venv). Two installs can mix: the code imported is not the code hashed. The checks that
catch a mismatch: on the relay, `/v1/project...` answers `projects_disabled` naming the file; on a laptop,
`company join` and `doctor` fail with `pin_mismatch`, which names the side to upgrade.

## Failure codes

What `company join`, `doctor` and `upgrade check` print, one line each. The relay's own health reasons are in its
`docs/operating.md`.

| code | means | do |
|---|---|---|
| **usage_error** | a missing or conflicting option (`--token-file` with `--all-homes`, both or neither of `--token-file`/`--token-dir`, `--backup-dir` not a folder) | fix the command line |
| **owner_only** | run inside an employee session | run it at the owner's terminal |
| **home_missing** | `--home` has no `state.sqlite3` | point `--home` at a home on the root |
| **home_unreadable** | a home's `state.sqlite3` could not be read | check that file; nothing was guessed |
| **server_not_https** | `--server` is not an https URL | use the relay's https name |
| **token_missing** | the token file (or `<employee-id>.token` in the token dir) does not exist | ask IT for that home's token |
| **token_unusable** | the token file is empty, too long or holds spaces | ask IT to issue it again |
| **token_file_unsafe** | the token file is not yours, is group/world readable, or can't be read | `chmod 600` it, owned by you |
| **token_dir_unsafe** | the token dir is missing, not yours, or group/world accessible | `chmod 700` it, owned by you |
| **company_json_exists** | a home already has a company.json for another server, tenant or token | remove it on purpose (the message names the path), then join again |
| **health_missing** | the server has no `/v1/health`: a relay older than CD2 | IT upgrades the relay |
| **server_not_ready** | `/v1/health` answered but not ok; the message carries the relay's reason | IT: see the reason in operating.md |
| **server_timeout** | the server did not answer within 30 s (above the relay's 10 s database connect timeout) | check the network path and the relay |
| **project_unreachable** | the server could not be reached, or answered 5xx/429 | retry; IT checks the relay |
| **token_refused** | the relay refused the home's token (401) | IT checks the token was issued to this tenant and not revoked |
| **pin_unverifiable** | the relay's health lists no pinned engine files | IT upgrades the relay to a release that lists them; there is no override |
| **pin_mismatch** | this laptop's engine is not the one the relay pins | the message says which side to upgrade; install the same release on both |
| **company_config** | a home's company.json or its token file is unsafe or does not parse | fix the named file, or join again |
| **projects_unmigrated** | a home is in company mode but a local project log still has entries | finish steps 5-9 for that project |
| **project_unreadable** | a local project log could not be read; it is never taken as empty | check the named file (restore from the Satchel) |
| **company_unmigrated** | in company mode, the local company log still has entries (or can't be read) | finish step 10 |
| **company_unreadable** | `upgrade check` could not read the local company log | check the named file |
