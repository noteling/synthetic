# Public meeting appearance

Each employee has a public drawing configuration for Stand's face renderer. It belongs to the employee
home and survives reasoning-session changes. It does not change the employee's name, role, voice, persona,
or private memories.

The default is an illustrated human face. SHA-256 of the permanent employee ID selects one of three bundled
portrait presets and an accent from a fixed palette: digest byte 0 selects the accent, byte 1 selects the
preset. Renaming the employee, restarting or moving its home keeps both. Reading the default creates no file.
An explicitly saved version-1 robot remains a robot; there is no automatic rewrite or migration.

```sh
python3 -m synthetics --home EMPLOYEE_HOME appearance show
python3 -m synthetics --home EMPLOYEE_HOME appearance set --style human --preset portrait-02
python3 -m synthetics --home EMPLOYEE_HOME appearance set --accent '#14B8A6'
python3 -m synthetics --home EMPLOYEE_HOME appearance set --style robot
python3 -m synthetics --home EMPLOYEE_HOME appearance reset
```

`set` writes `<home>/appearance.json` atomically with mode 0600. `reset` removes the override and restores the
identity's illustrated human default. Both are owner-only and audited; employee sessions have no appearance mutation tool.
Like the other owner-set home files, this is an application boundary rather than an OS sandbox against
arbitrary shell writes by the host account.

`set` requires at least one of `--style`, `--preset` or `--accent`. An accent-only change preserves the current
style and human preset. Selecting `--style human` keeps the current human preset or uses the identity's default
when switching from a robot. `--preset` alone selects human style. Selecting `--style robot` preserves the
accent and refuses `--preset`. There are no arbitrary image paths, remote avatar services, or independent skin,
hair or facial-feature fields; the three bundled presets define the illustrated portraits.

The versioned file and Floor wire object use exactly one of these schemas:

```json
{"v": 2, "style": "human", "preset": "portrait-02", "accent": "#14B8A6"}
```

Supported human presets are `portrait-01`, `portrait-02` and `portrait-03`. The frozen robot schema remains:

```json
{"v": 1, "style": "robot", "accent": "#14B8A6"}
```

The accent is a six-digit RGB color; lowercase hex is normalized to uppercase. Unknown fields, unsupported
versions/styles/presets, invalid JSON and files over 1024 bytes are invalid. Do not add fields or styles to
either version; schema changes require a new version.
The configuration must be a regular file; symlinks, pipes, directories and devices are refused without
reading their contents.
An invalid override uses the same stable human default so it cannot stop a meeting. `appearance show` and `doctor`
report a safe warning; they never print the invalid file's content. Fix it with `set` or remove it with `reset`.
Changes take effect at the next Floor attach. A meeting already in progress keeps the appearance it started with.

Floor's `ready` line adds an `appearance` object beside the existing public name and role. It never includes
the home path, local assets, a private view, self notes, memories or arbitrary file contents. Stand versions
that consume appearance use these drawing parameters; older consumers can ignore the new field. A new Stand
accepts an older Floor that sends no appearance by using the legacy robot fallback. Missing or invalid Floor
appearance uses that robot fallback; Stand's standalone default is an illustrated human.

Stand's decoder is strict. An older Stand that understands only version 1 displays its built-in robot when
receiving a version-2 human appearance; it does not stop the meeting. Use `appearance set --style robot` when
an explicit version-1 appearance is needed for that consumer. A new Stand accepts both schemas and still
accepts an older Floor that sends no appearance. No appearance setting changes the voice or persona.

Satchel includes `appearance.json` when present, so extraction and recreation preserve the chosen appearance.
The face renderer and Mac virtual camera live in Stand; configuring an appearance alone does not install or
activate a camera, join a meeting, or route meeting audio.
