# Public meeting appearance

Each employee has a public drawing configuration for Stand's face renderer. It belongs to the employee
home and survives reasoning-session changes. It does not change the employee's name, role, voice, persona,
or private memories.

The first version draws a robot face with one accent color. Without configuration, SHA-256 of the permanent
employee ID selects a color from a fixed palette; renaming the employee or moving its home keeps the color.
Reading the default creates no file.

```sh
python3 -m synthetics --home EMPLOYEE_HOME appearance show
python3 -m synthetics --home EMPLOYEE_HOME appearance set --accent '#14B8A6'
python3 -m synthetics --home EMPLOYEE_HOME appearance reset
```

`set` writes `<home>/appearance.json` atomically with mode 0600. `reset` removes the override and restores the
identity's default. Both are owner-only and audited; employee sessions have no appearance mutation tool.
Like the other owner-set home files, this is an application boundary rather than an OS sandbox against
arbitrary shell writes by the host account.

The versioned file and Floor wire object have exactly this schema:

```json
{"v": 1, "style": "robot", "accent": "#14B8A6"}
```

Only `robot` and a six-digit RGB color are accepted in this increment. Lowercase hex is normalized to
uppercase. Unknown fields, unsupported versions/styles, invalid JSON and files over 1024 bytes are invalid.
The configuration must be a regular file; symlinks, pipes, directories and devices are refused without
reading their contents.
An invalid override uses the same stable default so it cannot stop a meeting. `appearance show` and `doctor`
report a safe warning; they never print the invalid file's content. Fix it with `set` or remove it with `reset`.
Changes take effect at the next Floor attach. A meeting already in progress keeps the appearance it started with.

Floor's `ready` line adds an `appearance` object beside the existing public name and role. It never includes
the home path, local assets, a private view, self notes, memories or arbitrary file contents. Stand versions
that consume appearance use these drawing parameters; older consumers can ignore the new field. A new Stand
must also accept an older Floor that sends no appearance and use its own default.

Version 1 is frozen. Stand's decoder is strict: an added key or a different style inside `v: 1` makes the
whole appearance fall back to Stand's own default, silently rather than as an error. Never add keys or styles
under `v: 1`; any new field or style means `v: 2`, and an older Stand will then show its default face.
Stand's default (#8B5CF6) differs from this home's ID-derived default; that difference only shows with an
older Floor that sends no appearance.

Satchel includes `appearance.json` when present, so extraction and recreation preserve the chosen appearance.
The face renderer and Mac virtual camera live in Stand; configuring an appearance alone does not install or
activate a camera, join a meeting, or route meeting audio.
