"""0.2.1 cost defaults (plan r0, Codex GO 12-12 q1-q5, h1-h3): which homes miss the cost-saving settings, and the
one owner step that fills them in.

A home is on the cost defaults when (a) its context_budget mode is enforce (since 0.2.1 an absent key means enforce;
an explicit ``measure`` or ``off`` is the operator's off-switch and is obeyed), and (b) it has an open dream routine
and an open compact routine. The compact routine matters only under enforce: without it the snapshot is capped but
the working layer is never compacted ("enforce but no compact routine", ruling h1).

``state(home)`` is read-only (runtime files plus ``sqlro.connect_ro``, never ``Store()``), so doctor and
``upgrade check`` can call it on any home. ``run(...)`` is ``synthetics upgrade cost-defaults``: a dry run unless
``--confirm``, and --confirm is owner-only. A session may run the dry run on its own home, and on other homes only
while it holds worker.manage covering each of them (Codex ruling event-44b6acaa); its report keeps only the home path,
the routine changes and the context_budget mode change (``session_row``). With --confirm it seeds the missing routines (idempotent ``routine_seed``) and, for an explicit
measure/off home not named by ``--keep``, queues one runtime request that sets context_budget mode enforce (the
home's other context_budget fields are kept), recorded with --by.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROUTINES = ("dream", "compact")
SEED_KINDS = ("dream", "compact")  # what init seeds by default (ruling q3); hire/setup add hourly-check
REQUEST_KEY = "cost-defaults-0.2.1-enforce"
NO_COMPACT = "enforce but no compact routine"
# Cost visibility S1 h4: an open hourly review routine that has never had its idle_skip switch set (absent) is turned
# on by upgrade cost-defaults. An explicit false is the owner's off-switch and is obeyed; a --keep home is untouched.
NO_IDLE_SKIP = "idle skip not set"
COMMAND = "synthetics --home H upgrade cost-defaults --all-homes --by NAME (dry run, then --confirm)"


class CostDefaultsError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _routine_kinds(home: Path) -> tuple:
    """(open kinds, done kinds, open hourly review kinds whose idle_skip was never set). A done routine still counts
    as existing for routine_seed, so it is never re-seeded; the owner restores it (`synthetics routine restore
    KIND`). A torn-down one is cancelled and is seeded again."""
    from . import routines
    from .sqlro import connect_ro
    conn = connect_ro(home / "state.sqlite3")
    try:
        rows = conn.execute("SELECT data FROM works").fetchall()
    finally:
        conn.close()
    kinds, done, unset = set(), set(), set()
    for (data,) in rows:
        work = json.loads(data)
        if routines.is_routine(work) and work.get("status") in ("ready", "waiting"):
            kinds.add(work["routine"].get("kind"))
            if work["routine"].get("kind") in routines.IDLE_SKIP_KINDS and "idle_skip" not in work["routine"]:
                unset.add(work["routine"].get("kind"))
        elif routines.is_routine(work) and work.get("status") == "done":
            done.add(work["routine"].get("kind"))
    return kinds, done - kinds, unset


def state(home) -> dict:
    """One home's cost settings and what misses the defaults. Raises CostDefaultsError when it can't be read."""
    from . import contextbudget
    home = Path(home)
    raw = contextbudget.raw_setting(home)
    config = contextbudget.parse(raw)
    explicit = raw.get("mode") if isinstance(raw, dict) and raw.get("mode") in contextbudget.MODES else None
    try:
        kinds, done, unset = _routine_kinds(home)
    except Exception as exc:  # noqa: BLE001 - unreadable is named, never taken as "no routines"
        raise CostDefaultsError("home_unreadable", "home %s's routines could not be read (%s)"
                                % (home, type(exc).__name__))
    problems = []
    if config["mode"] != "enforce":
        problems.append("context_budget explicitly %s (the snapshot is never capped)" % config["mode"])
    for kind in ROUTINES:
        if kind in kinds:
            continue
        hint = " (closed as done: `synthetics --home %s routine restore %s`)" % (home, kind) if kind in done else ""
        if kind == "compact" and config["mode"] == "enforce":
            problems.append(NO_COMPACT + (hint or " (the snapshot is capped but never compacted)"))
        else:
            problems.append("no open %s routine%s" % (kind, hint))
    for kind in sorted(unset):
        problems.append("%s: %s (every idle due time starts a session)" % (kind, NO_IDLE_SKIP))
    return {"home": str(home), "mode": config["mode"], "explicit_mode": explicit,
            "routines": {kind: kind in kinds for kind in ROUTINES}, "done": sorted(k for k in done if k in ROUTINES),
            "idle_unset": sorted(unset), "problems": problems}


def _employee(home: Path) -> str:
    from . import authority
    try:
        return authority.home_identity(home) or home.name
    except Exception:  # noqa: BLE001 - a name for the report only
        return home.name


def plan(home, all_homes=False, keep=(), keep_idle=()) -> list:
    from . import companyjoin
    home = Path(home).expanduser().absolute()
    if not (home / "state.sqlite3").is_file():
        raise CostDefaultsError("home_missing", "%s is not a home (no state.sqlite3)" % home)
    kept = {Path(k).expanduser().resolve() for k in keep}
    kept_idle = {Path(k).expanduser().resolve() for k in keep_idle}  # S1 h4: the home's owner has not agreed yet
    rows = []
    for h in companyjoin.homes_of(home, all_homes):
        s = state(h)
        s["employee"] = _employee(h)
        s["kept"] = h.resolve() in kept
        s["seed"] = [] if s["kept"] else [k for k in ROUTINES if not s["routines"][k] and k not in s["done"]]
        s["restore"] = [] if s["kept"] else list(s["done"])
        s["enforce"] = bool(not s["kept"] and s["mode"] != "enforce")
        s["idle_kept"] = h.resolve() in kept_idle
        s["idle_skip"] = [] if (s["kept"] or s["idle_kept"]) else list(s["idle_unset"])
        rows.append(s)
    homes = {Path(r["home"]).resolve() for r in rows}
    for flag, named in (("--keep", kept), ("--keep-idle", kept_idle)):
        if named - homes:
            raise CostDefaultsError("usage_error", "%s names no home on this root: %s"
                                    % (flag, ", ".join(sorted(str(u) for u in named - homes))))
    return rows


def run(home, *, by, all_homes=False, keep=(), keep_idle=(), confirm=False, env=None) -> dict:
    from . import authority
    a = authority.owner_only("upgrade cost-defaults", env=env) if confirm else _dry_run_gate(home, all_homes, env)
    if not (by or "").strip():
        raise CostDefaultsError("usage_error", "--by names who is asking; it is recorded on the runtime request")
    rows = plan(home, all_homes=all_homes, keep=keep, keep_idle=keep_idle)
    if confirm:
        from . import runtime
        from .store import Store
        for r in rows:
            r["done"] = ["not seeded: %s closed as done; restore with `synthetics --home %s routine restore %s`"
                         % (k, r["home"], k) for k in r["restore"]]
            if not (r["seed"] or r["enforce"] or r["idle_skip"]):
                continue
            with Store(Path(r["home"])) as s:
                if r["seed"]:
                    made = s.routine_seed(r["seed"])
                    r["done"].append("seeded " + ", ".join(c["kind"] for c in made["created"]) if made["created"]
                                     else "routines already present")
                for kind in r["idle_skip"]:
                    s.routine_idle_skip(kind, True)
                    r["done"].append("idle skip on for %s" % kind)
                if r["enforce"]:
                    if runtime.read_state(Path(r["home"])) is None:
                        r["done"].append("not requested: this worker has no runtime state (not started with "
                                         "--runtime-config); set context_budget {\"mode\": \"enforce\"} in its "
                                         "runtime.json, or remove the key")
                    else:
                        from . import contextbudget
                        raw = contextbudget.raw_setting(Path(r["home"]))
                        setting = dict(raw if isinstance(raw, dict) else {}, mode="enforce")
                        req = s.runtime_request({"context_budget": setting},
                                                "0.2.1 cost defaults: context_budget enforce (upgrade cost-defaults)",
                                                by.strip(), key=REQUEST_KEY)
                        r["done"].append("runtime request %s (%s)" % (req["id"], req["status"]))
            authority.audit(r["home"], "upgrade.cost_defaults", {"what": "upgrade cost-defaults", "actor": "owner",
                                                                 "by": by.strip(), "done": r["done"]})
    changes = sum(1 for r in rows if r["seed"] or r["enforce"] or r["idle_skip"])  # restore lines are instructions only
    if not a["owner"]:
        rows = [session_row(r) for r in rows]
    return {"confirm": bool(confirm), "by": by.strip(), "owner": bool(a["owner"]), "homes": rows, "changes": changes}


def _dry_run_gate(home, all_homes, env) -> dict:
    """The dry run's actor check (Codex ruling event-44b6acaa). The owner passes. A session passes on its own home;
    every other home it would read (another --home, or --all-homes) must be covered by an active worker.manage
    delegation's homes, audited authority.used with the delegation ID. A refusal (audited) names worker.manage, the
    flag that needed it and the homes left uncovered. An unverifiable session raises as authority.actor does."""
    from . import authority, companyjoin, roster
    a = authority.actor(env)
    if a["owner"]:
        return a
    targets = companyjoin.homes_of(Path(home).expanduser().absolute(), all_homes)
    others = [h for h in targets if not authority.same_home(h, a["home"])]
    if not others:
        return a
    what = "upgrade cost-defaults (dry run)"
    flag = "--all-homes" if all_homes else "--home %s" % Path(home).expanduser().resolve()
    state = roster.company_state_for_home(a["home"])
    used, uncovered = set(), []
    for h in others:
        d = authority.covering(state, a["id"], "worker.manage",
                               lambda sc, h=h: "homes" in sc and authority.homes_cover(sc["homes"], h, a["home"]))
        if d is None:
            uncovered.append(str(h.resolve()))
        else:
            used.add(d["id"])
    row = {"what": what, "action": "worker.manage", "actor": a["id"], "run": a["run"], "flag": flag}
    if uncovered:
        authority.audit(a["home"], "authority.refused", dict(row, code="worker_manage_needed", uncovered=uncovered))
        raise authority.AuthorityError(
            "worker_manage_needed", "%s from a session reads only its own home (%s) unless it holds worker.manage "
            "covering every other home; %s needs worker.manage for: %s" % (what, a["home"], flag, ", ".join(uncovered)),
            action="worker.manage")
    authority.audit(a["home"], "authority.used", dict(row, delegation=", ".join(sorted(used))))
    return a


SESSION_ROW = ("home", "seed", "restore", "idle_skip", "idle_kept", "kept", "enforce")


def session_row(r: dict) -> dict:
    """A session's dry-run row (ruling condition 1): the home path, the routine changes and the context_budget mode
    change only; no employee ID and no problem text."""
    out = {k: r[k] for k in SESSION_ROW}
    out["mode_from"], out["mode_to"] = r["mode"], ("enforce" if r["enforce"] else r["mode"])
    return out


def render_session(report: dict) -> str:
    lines = []
    for r in report["homes"]:
        parts = (["context_budget %s -> enforce" % r["mode_from"]] if r["enforce"] else []) + (
            ["would seed " + ", ".join(r["seed"])] if r["seed"] else []) + (
            ["would turn idle skip on for " + ", ".join(r["idle_skip"])] if r["idle_skip"] else []) + (
            ["not seed %s: closed as done (routine restore)" % k for k in r["restore"]])
        after = ("kept (--keep): unchanged" if r["kept"] else "; ".join(parts) if parts else
                 "already on the cost defaults")
        lines.append("home %s: %s" % (r["home"], after))
    lines.append("dry run: nothing written; the owner runs it again with --confirm" if report["changes"] else
                 "dry run: nothing to change")
    return "\n".join(lines) + "\n"


def render(report: dict) -> str:
    if not report.get("owner", True):
        return render_session(report)
    lines = []
    for r in report["homes"]:
        before = "%s%s; dream %s, compact %s" % (
            r["mode"], " (explicit)" if r["explicit_mode"] else " (default)",
            "yes" if r["routines"]["dream"] else "no", "yes" if r["routines"]["compact"] else "no")
        if r["kept"]:
            after = "kept (--keep): unchanged"
        elif not (r["seed"] or r["enforce"] or r["restore"] or r["idle_skip"]):
            after = "already on the cost defaults"
        else:
            parts = (["seed " + ", ".join(r["seed"])] if r["seed"] else []) + (
                ["request context_budget enforce"] if r["enforce"] else []) + (
                ["turn idle skip on for " + ", ".join(r["idle_skip"])] if r["idle_skip"] else [])
            restore = ["not seed %s: closed as done; restore with `synthetics --home %s routine restore %s`"
                       % (k, r["home"], k) for k in r["restore"]]
            after = ("; ".join(r["done"]) if report["confirm"] else
                     "; ".join((["would " + "; would ".join(parts)] if parts else []) + restore))
        if r.get("idle_kept") and r.get("idle_unset") and not r["kept"]:
            after += "; idle skip left unset for %s (--keep-idle)" % ", ".join(r["idle_unset"])
        lines.append("home %s (%s): %s -> %s" % (r["home"], r["employee"], before, after))
    if not report["confirm"]:
        lines.append("dry run: nothing written; run again with --confirm" if report["changes"] else
                     "dry run: nothing to change")
    return "\n".join(lines) + "\n"


def cli(args, home) -> int:
    from . import authority
    try:
        report = run(home, by=args.by, all_homes=args.all_homes, keep=args.keep, keep_idle=args.keep_idle,
                     confirm=args.confirm)
    except authority.AuthorityError as exc:
        print("synthetics: %s" % exc, file=sys.stderr)
        return 1
    except CostDefaultsError as exc:
        print("synthetics: %s" % exc, file=sys.stderr)
        return 2 if exc.code == "usage_error" else 1
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render(report), end="")
    return 0


def add_parser(us) -> None:
    c = us.add_parser("cost-defaults", help="0.2.1: seed missing dream/compact routines, turn an explicit "
                                            "measure/off context_budget to enforce and an unset hourly idle skip "
                                            "on; dry run unless --confirm (owner-only); a session's dry run covers "
                                            "its own home, other homes need worker.manage")
    c.add_argument("--all-homes", action="store_true", help="every home on H's root, not H alone")
    c.add_argument("--confirm", action="store_true", help="write: seed routines and queue the runtime requests")
    c.add_argument("--keep", action="append", default=[], metavar="HOME",
                   help="leave this home unchanged (a deliberate measure/off; repeatable)")
    c.add_argument("--keep-idle", action="append", default=[], metavar="HOME",
                   help="apply the other defaults but leave this home's hourly idle skip unset (its owner has not "
                        "agreed yet; repeatable)")
    c.add_argument("--by", required=True, help="who is asking; recorded on each runtime request")
    c.add_argument("--json", action="store_true")
