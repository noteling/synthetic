"""Corp deploy CD5: ``synthetics upgrade check``, what is left to move a laptop's root to the company server.

Read-only and offline. It reads every home on the root through ``sqlro.connect_ro`` (never ``Store()``, so a home
left by an older engine is not migrated by this one), each worker's lock with a non-blocking probe, file names in
``--backup-dir``, and the local project and company logs. It makes no network call: ``synthetics doctor`` checks
the server once company.json exists. The steps it names are the ones in docs/corp-upgrade.md, in that order:

    stop_workers -> backup -> project_export -> grant -> company_join -> project_confirm -> company_push
    -> cost_defaults (0.2.1: last, independent of the server move; ruling q4)

(the order the storage rehearsal kit proved: a project's --confirm needs company.json in every home, and the company
log's --confirm refuses while a project is unpushed).

The report is the answer (exit 0 with steps left; ruling g1). Exit 1 only when something it needs can't be read:
an unreadable log is named, never taken as empty (the rule of remoteproject._check_migrated).
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, companyjoin
from .projects import ProjectError

STEPS = ("stop_workers", "backup", "project_export", "grant", "company_join", "project_confirm", "company_push",
         "cost_defaults")
SATCHEL = re.compile(r"^satchel-(?P<employee>.+)-(?P<stamp>\d{8}T\d{6}Z)\.tar$")
COMPANY_PUSH = ("`synthetics roster company push --out FILE`, then `relay company import TENANT FILE --by NAME`, "
                "then `synthetics roster company push --confirm FILE`")


class UpgradeError(ProjectError):
    pass


def _engine() -> dict:
    return {"version": __version__, "commit": companyjoin.engine_commit(),
            "python": "%d.%d.%d" % sys.version_info[:3]}


def _home_row(home: Path) -> dict:
    from . import authority
    from .engine import worker_status
    try:
        employee = authority.home_identity(home) or home.name
    except Exception as exc:  # noqa: BLE001 - named, never guessed
        raise UpgradeError("home_unreadable", "home %s could not be read (%s)" % (home, type(exc).__name__))
    from . import costdefaults
    w = worker_status(home)
    try:
        cost = costdefaults.state(home)["problems"]
    except costdefaults.CostDefaultsError as exc:
        raise UpgradeError("home_unreadable", str(exc))
    return {"home": str(home), "employee": employee, "worker_running": bool(w["running"]), "worker_pid": w["pid"],
            "company_json": (home / "company.json").is_file(), "cost_defaults": cost}


def _newest_backup(backup_dir: Path, employee: str, today) -> dict | None:
    best = None
    for p in backup_dir.iterdir():
        m = SATCHEL.match(p.name)
        if not m or m.group("employee") != employee or not p.is_file():
            continue
        if best is None or m.group("stamp") > best[0]:
            best = (m.group("stamp"), p)
    if best is None:
        return None
    when = datetime.strptime(best[0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return {"file": str(best[1]), "stamp": best[0], "today": when.date() == today}


def _project(root: Path, name: str, f: Path, employees: list) -> dict | None:
    from .projectpush import push_commands
    from .sqlro import connect_ro
    try:
        conn = connect_ro(f)
        try:
            n = conn.execute("SELECT count(*) FROM entries").fetchone()[0]
            if not n:
                return None
            on = (conn.execute("SELECT v FROM meta WHERE k='grants'").fetchone() or [None])[0] == "on"
            granted = {r[0] for r in conn.execute("SELECT employee FROM grants")}
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - unreadable is not "empty"
        if "no such table" in str(exc):
            return None
        raise UpgradeError("project_unreadable", "project %s's log %s could not be read (%s)"
                           % (name, f, type(exc).__name__))
    # An open project is closed with no grants by `relay project import` (rehearsal finding 12-11): every home
    # needs one. A closed project keeps its grants: only the homes without one lose read in company mode.
    no_grant = sorted(e for e in employees if not on or e not in granted)
    return {"project": name, "entries": n, "grants_on": on, "no_grant": no_grant, "push": push_commands(name)}


def _company_entries(root: Path) -> int:
    from . import roster
    from .sqlro import connect_ro
    path = roster.company_path(root)
    if not path.is_file():
        return 0
    try:
        conn = connect_ro(path)
        try:
            return conn.execute("SELECT count(*) FROM entries").fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - unreadable is not "empty"
        if "no such table" in str(exc):
            return 0
        raise UpgradeError("company_unreadable", "this host's company log %s could not be read (%s)"
                           % (path, type(exc).__name__))


def check(home, backup_dir=None, now=None) -> dict:
    if os.environ.get("SYNTHETICS_SESSION_RUN"):
        raise UpgradeError("owner_only", "upgrade check is the owner's and is refused inside an employee session")
    home = Path(home).expanduser().absolute()
    if not (home / "state.sqlite3").is_file():
        raise UpgradeError("home_missing", "%s is not a home (no state.sqlite3)" % home)
    root = home.parent
    now = now or datetime.now(timezone.utc)
    homes = [_home_row(h) for h in companyjoin.homes_of(home, True)]
    employees = [h["employee"] for h in homes]
    bdir = Path(backup_dir).expanduser() if backup_dir is not None else None
    if bdir is not None and not bdir.is_dir():
        raise UpgradeError("usage_error", "--backup-dir %s is not a folder" % bdir)
    for h in homes:
        h["backup"] = _newest_backup(bdir, h["employee"], now.date()) if bdir is not None else "not_checked"
    projects = []
    pdir = root / "projects"
    if pdir.is_dir():
        for p in sorted(pdir.iterdir()):
            f = p / "memory.sqlite3"
            if f.is_file():
                row = _project(root, p.name, f, employees)
                if row:
                    projects.append(row)
    company = {"entries": _company_entries(root), "push": COMPANY_PUSH}

    remaining = []
    need_grant = [(p["project"], e, p["grants_on"]) for p in projects for e in p["no_grant"]]
    joins = [h for h in homes if not h["company_json"]]
    moving = bool(projects or company["entries"] or joins)
    if moving:
        running = [h for h in homes if h["worker_running"]]
        if running:
            remaining.append({"step": "stop_workers", "detail": "stop the worker of: " + ", ".join(
                "%s (%s, pid %s)" % (h["home"], h["employee"], h["worker_pid"]) for h in running)})
        if bdir is not None:
            stale = [h for h in homes if not (isinstance(h["backup"], dict) and h["backup"]["today"])]
            if stale:
                remaining.append({"step": "backup", "detail": "no Satchel from today in %s for: %s; run "
                                  "`synthetics --home H home extract --out %s` for each" % (
                                      bdir, ", ".join("%s (%s)" % (h["home"], h["employee"]) for h in stale), bdir)})
    if projects:
        remaining.append({"step": "project_export", "detail": "`synthetics --home %s project push --all --out "
                          "D/projects`, then IT, for each: %s" % (home, "; ".join(
                              "`python -m relay --pg-conninfo-file owner.conninfo project import TENANT %s D/projects/%s.bundle --by NAME` (%d %s)" % (
                                  p["project"], p["project"], p["entries"], "entry" if p["entries"] == 1 else
                                  "entries") for p in projects))})
    if need_grant:
        remaining.append({"step": "grant", "detail": "IT, on the relay, after each import and before the "
                          "--confirm: " + "; ".join(
                              "`python -m relay --pg-conninfo-file owner.conninfo project grant TENANT %s %s write`" % (p, e) if not on else
                              "`python -m relay --pg-conninfo-file owner.conninfo project grant TENANT %s %s read|write` (no grant here: it loses read in "
                              "company mode unless granted)" % (p, e) for p, e, on in need_grant)})
    if joins:
        remaining.append({"step": "company_join", "detail": "`synthetics --home %s company join --server URL "
                          "--tenant TENANT --token-dir D --all-homes` (dry run, then --confirm); no company.json "
                          "in: %s" % (home, ", ".join(h["home"] for h in joins))})
    if projects:
        remaining.append({"step": "project_confirm", "detail": "; ".join(
            "`synthetics --home %s project push %s --confirm D/projects/%s.bundle`" % (home, p["project"], p["project"])
            for p in projects)})
    if company["entries"]:
        remaining.append({"step": "company_push", "detail": "company log (%d %s): %s" % (
            company["entries"], "entry" if company["entries"] == 1 else "entries", COMPANY_PUSH)})
    costly = [h for h in homes if h["cost_defaults"]]
    if costly:
        from .costdefaults import COMMAND
        remaining.append({"step": "cost_defaults", "detail": "`%s` (docs/corp-upgrade.md, required); %s" % (
            COMMAND.replace("--home H", "--home %s" % home), "; ".join(
                "%s (%s): %s" % (h["home"], h["employee"], ", ".join(h["cost_defaults"])) for h in costly))})
    remaining.sort(key=lambda s: STEPS.index(s["step"]))  # the sheet's order, owned by STEPS
    return {"engine": _engine(), "root": str(root), "homes": homes, "projects": projects, "company_log": company,
            "remaining": remaining, "done": not remaining, "summary": summary(remaining)}


def summary(remaining) -> str:
    """The report's first line and its --json "summary": exit 0 is a report, so the count is said first."""
    n = len(remaining)
    return "nothing remains" if not n else "%d %s" % (n, "step remains" if n == 1 else "steps remain")


def render(r: dict) -> str:
    e = r["engine"]
    lines = [r["summary"] + (": every home is in company mode and on the cost defaults, and no local log holds entries" if r["done"] else
                             " (listed under remaining; exit 0 means the report ran, not that the move is done)"),
             "engine: %s (commit %s, Python %s)" % (e["version"], e["commit"] or "not from git", e["python"]),
             "root: %s" % r["root"]]
    checked = any(h["backup"] != "not_checked" for h in r["homes"])
    if not checked:
        lines.append("backups: not checked (pass --backup-dir)")
    for h in r["homes"]:
        b = h["backup"]
        bt = ("" if b == "not_checked" else "; backup: none" if b is None else
              "; backup: %s (%s; not verified: run synthetics home verify %s)" % (
                  Path(b["file"]).name, "today" if b["today"] else "not today", b["file"]))
        lines.append("home %s (%s): worker %s; company.json %s; cost defaults %s%s" % (
            h["home"], h["employee"], "running (pid %s)" % h["worker_pid"] if h["worker_running"] else "stopped",
            "yes" if h["company_json"] else "no", ", ".join(h["cost_defaults"]) or "ok", bt))
    for p in r["projects"]:
        lines.append("project %s: %d %s, grants %s%s" % (
            p["project"], p["entries"], "entry" if p["entries"] == 1 else "entries", "on" if p["grants_on"] else
            "off", "; no grant: " + ", ".join(p["no_grant"]) if p["no_grant"] else ""))
    lines.append("company log: %d %s" % (r["company_log"]["entries"],
                                         "entry" if r["company_log"]["entries"] == 1 else "entries"))
    if not r["done"]:
        lines.append("remaining:")
        for i, s in enumerate(r["remaining"], 1):
            lines.append("  %d. %s: %s" % (i, s["step"], s["detail"]))
    return "\n".join(lines) + "\n"


def cli(args, home) -> int:
    try:
        report = check(home, backup_dir=args.backup_dir)
    except UpgradeError as exc:
        print("synthetics: %s" % exc, file=sys.stderr)
        return 2 if exc.code == "usage_error" else 1
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render(report), end="")
    return 0


def add_parser(sub) -> None:
    p = sub.add_parser("upgrade", help="corp deploy CD5: what is left to move this root to the company server "
                                       "(docs/corp-upgrade.md)")
    us = p.add_subparsers(dest="upgrade_command", required=True)
    c = us.add_parser("check", help="read-only, offline: engine, every home, workers, backups, local logs, "
                                    "remaining steps")
    c.add_argument("--backup-dir", help="folder of Satchel archives (satchel-<employee>-<stamp>.tar); "
                                        "names one from today per home, or the step")
    c.add_argument("--json", action="store_true")
    from .costdefaults import add_parser as add_cost_defaults_parser
    add_cost_defaults_parser(us)
