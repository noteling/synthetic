"""The first communication surface and operator interface for a synthetic."""

import json
import math
import os
import re
import signal
import sys
from pathlib import Path

from . import capture
from .engine import (Engine, HomeSealed, WorkerStopped, failure_streak, owner_command, status, utc_day, worker_status,
                     write_limit_override)
from .runtime import EXIT_RESTART, SelfRestart
from . import channel as channel_contract
from .store import DEFAULT_CHANNEL_DIR, SESSION_ENV, WORK_ID, Store, read_credential_file
from .cli_parser import _finite_usd, parser


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))




def _recipient_work(args):
    """M23: a malformed recipient work ID typed at the CLI is an error, not a silent hint."""
    value = getattr(args, "recipient_work_id", None)
    if value is None:
        return {}
    if not WORK_ID.match(value):
        raise ValueError("--recipient-work-id must be a work ID (work-<32 hex>).")
    return dict(recipient_work_id=value)


def _queue_stop_alert(home, reason, failure_count, notify):
    """M25 §6: the three-failure stop alert is an ordinary outbox message to limit_notify.

    Whatever channel routes that address delivers it; the core makes no network call (C6: if the
    outbox write fails, log to stderr and return, with no fallback). Idempotent per last run."""
    if not notify:
        print("synthetics: worker stopped (%s); no limit_notify configured, alert not queued" % reason,
              file=sys.stderr)
        return None
    try:
        with Store(home) as store:
            try:
                name = store.identity().get("name") or "worker"
            except Exception:
                name = "worker"
            runs = store.run_list(limit=1)
            last = runs[0]["id"] if runs else "none"
            command = owner_command(Path(home).resolve())
            # It can be read late, on a phone, or after the Mac restarted: then the worker runs but is paused.
            body = ("%s stopped after %d failed sessions. To let it try again, open its chat in Synthetics Desk and "
                    "press Restart. If you see Resume instead, for example because the Mac has restarted, press that. "
                    "If the cause is still there, it will stop again.\n\nLast error: %s\n"
                    "Without Desk, run this in Terminal on the Mac: %s limit resume && %s worker restart"
                    % (name, failure_count, " ".join(str(reason).split())[:500], command, command))
            return store.message_send(notify, body, key="worker-stop-%s" % last, level="urgent")  # #170 U2
    except Exception as error:
        print("synthetics: stop alert to %s not queued: %s" % (notify, type(error).__name__), file=sys.stderr)
        return None

def _human_or_fail(home, value, flag):
    """M25 S3: an explicit value, else this home's humans.json default_human. Never a built-in name."""
    if value:
        return value
    found = capture.default_human(home)
    if not found:
        raise ValueError("no %s given and %s has no default_human; pass %s or set default_human in humans.json"
                         % (flag, capture.humans_path(home), flag))
    return found


def _init_humans(home, human, channels):
    """init --human writes humans.json for a fresh home; without it an empty v1 file (doctor warns)."""
    path = capture.humans_path(home)
    if channels and not human:
        raise ValueError("--human-channel needs --human")
    if path.exists():
        if human:
            raise ValueError("%s already exists; edit it instead of passing --human" % path)
        return str(path)
    Path(home).mkdir(parents=True, exist_ok=True, mode=0o700)
    cfg = {"senders": [], "channel_prefixes": []}
    if human:
        cfg = {"default_human": human, "senders": [human], "channel_prefixes": list(channels)}
    return str(capture.write_humans(home, cfg))


def _init_refuse_existing(home):
    """#149 F1d/F3: refuse init on a home that already has an identity, before anything is written.

    Read-only (sqlro, never a Store). A home with an identity but no welcome event is a failed init from before
    #149 (or a crash mid-init): it is named, never completed or cleaned up."""
    db = Path(home) / "state.sqlite3"
    if not db.exists():
        return
    import sqlite3
    from .sqlro import connect_ro
    conn = connect_ro(db)
    try:
        try:
            row = conn.execute("SELECT data FROM identity LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            return  # no identity table: Store() has never finished creating this database
        if row is None:
            return
        welcomed = conn.execute("SELECT 1 FROM idempotency WHERE namespace=? AND key=?",
                                ("feed:provisioning", "welcome")).fetchone()
    finally:
        conn.close()
    if welcomed:
        raise ValueError("This employee is already initialized.")
    ident = json.loads(row[0])
    raise ValueError("%s already has employee %s (%s) but no welcome event: probably a failed init (#149). "
                     "Move the directory aside and run init again." % (home, ident.get("name"), ident.get("id")))


def _init_colleague(home, args):
    """#149 F1b/F1c: the colleague and its canonical company person ID, checked before anything is written.

    Returns (colleague, canonical); colleague is None when neither --by, --human nor an existing default_human
    names one (the unchanged rule then writes the empty humans.json and fails as before). canonical is None for a
    colleague outside the company roster. A missing company log reads as an empty roster and is not created; an
    unreadable or invalid one raises here, before any write, the error entity_put would raise."""
    from . import roster
    colleague = args.by or args.human or capture.default_human(home)
    if not colleague:
        return None, None
    company = roster.company_state_for_home(home)
    canonical = roster.resolve(company, colleague)["id"]
    if canonical is None and args.colleague_name:
        named = roster.resolve(company, args.colleague_name)["id"]
        if named:
            raise roster.ProjectError("use_company_person", "%r is the company person %s; pass that ID as --by "
                                      "or --human, or leave --colleague-name out" % (args.colleague_name, named),
                                      id=named)
    return colleague, canonical


def _m28_gate(args, home):
    """M28: commands a session must never run (owner-only or credential), checked on the caller, not --home."""
    from . import authority
    cmd = args.command
    if cmd == "init":
        authority.owner_only("init")
    elif cmd == "zoom-clear":
        authority.owner_only("zoom-clear")
    elif cmd == "handoff-codex":
        authority.owner_only("history import")
    elif cmd == "question-routed":
        authority.credential("question-routed")
    elif cmd == "access" and args.access_command in ("grant", "revoke"):
        authority.owner_only("access " + args.access_command)
    elif cmd == "work" and getattr(args, "override", None) is not None:
        authority.owner_only("work --override")
    elif cmd == "routine":
        # RTN P1 (E3; G2 ruled owner-only, Codex event-d14945da): seed/cadence/restore/teardown are owner-only,
        # like the other provisioning commands; a session proves and re-arms its own routine with MCP
        # routine_rearm. list reads only the caller's own home.
        if args.routine_command == "verify":
            pass  # i17 E3: read-only, fenced like doctor (_doctor_gate) before anything is read
        elif args.routine_command != "list":
            authority.owner_only("routine " + args.routine_command)
        else:
            a = authority.actor()
            if not a["owner"] and Path(a["home"]).resolve() != Path(home).resolve():
                authority.audit(a["home"], "authority.refused", {"what": "routine list", "code": "own_home_only",
                                                                 "run": a["run"], "actor": a["id"]})
                raise authority.AuthorityError("own_home_only", "routine list in a session reads only its own home "
                                               "(%s), not %s" % (a["home"], home), what="routine list")
    elif cmd == "runtime" and args.runtime_command == "request":
        a = authority.actor()
        if not a["owner"] and Path(a["home"]) == Path(home):
            raise authority.AuthorityError("own_home", "a session changes its own worker with runtime_restart "
                                           "(M19), not runtime request")


# G4 (Codex event-09909511, a5fb1572): doctor in a session. Delegations whose homes may cover another home for a
# doctor read; each must cover the target through homes_cover. adapter.manage is scoped by labels, not homes,
# so it never covers a home today (no new action is added).
DOCTOR_DELEGATIONS = ("worker.manage", "adapter.manage", "runtime.request")
# Doctor flags that read host paths or host state outside the target home: own home only in a session.
DOCTOR_HOST_FLAGS = (("key_file", "--key-file"), ("collector_plist", "--collector-plist"),
                     ("compare_legacy", "--compare-legacy"), ("relay_routes", "--relay-routes"),
                     ("collector_dir", "--collector-dir"), ("label", "--label"),
                     # Distribution D1: these run processes or read host paths, so another home's stay owner-side.
                     ("ready", "--ready"), ("executor_probe", "--executor-probe"), ("executor", "--executor"),
                     ("probe_model", "--probe-model"), ("launch_agents_dir", "--launch-agents-dir"))


def _countersign(args, home):
    """#181 s3 standing grants. set/clear are owner-only (a session cannot grant itself approvals); show is
    read-only."""
    from . import authority, countersign
    op = args.grants_command
    if op in ("set", "clear"):
        authority.owner_only("countersign grants " + op)
        if op == "clear":
            result = countersign.clear_grants(home)
            authority.audit(str(home), "countersign.grants_cleared", {"what": "countersign grants clear",
                                                                      "actor": "owner",
                                                                      "removed": bool(result["removed"])})
            output(result)
            return 0
        try:
            data = json.loads(Path(args.file).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("--file unreadable: %s" % exc)
        result = countersign.set_grants(home, data)
        authority.audit(str(home), "countersign.grants_set", {"what": "countersign grants set", "actor": "owner",
                                                              "ids": [g["id"] for g in data["grants"]]})
        output(result)
        return 0
    with Store(home) as store:
        output(countersign.grants_view(store))
    return 0


def _act_policy(args, home):
    """Act policy (docs/act-policy.md). Every change is owner-only (a session cannot loosen its own policy); show is
    read-only and reports an invalid file (which reads as mode ask)."""
    from . import actpolicy, authority
    op = args.act_policy_command
    policy, error = actpolicy.read(home)
    if op == "show":
        output(dict(actpolicy.summary(policy, error), file=actpolicy.path(home),
                    configured=Path(actpolicy.path(home)).exists()))
        return 0
    authority.owner_only("act-policy " + op)
    if error is not None:
        policy = actpolicy.validate({})   # an invalid file is replaced from the defaults, never merged
    if op == "mode":
        policy["mode"] = args.mode
    elif op == "stop":
        policy["stops"][args.name] = args.action
    elif op == "hosts":
        host = args.host.strip().lower()
        hosts = set(policy["excluded_hosts"])
        hosts = hosts | {host} if args.hosts_command == "add" else hosts - {host}
        policy["excluded_hosts"] = sorted(hosts)
    written = actpolicy.write(home, policy)
    authority.audit(str(home), "act_policy.set", {"what": "act-policy " + op, "actor": "owner",
                                                  "policy": written, "replaced_invalid": error is not None})
    output(dict(actpolicy.summary(written), file=actpolicy.path(home)))
    return 0


def _byline(args, home):
    """#15 Byline. set/clear are owner-only (a session cannot write attribution.json); show and trailer are
    read-only; hook install is the owner's, or a session's for a repo inside its own home."""
    from . import authority, byline
    op = args.byline_command
    if op in ("set", "clear"):
        authority.owner_only("byline " + op)
        if op == "clear":
            result = byline.clear_config(home)
            authority.audit(str(home), "byline.cleared", {"what": "byline clear", "actor": "owner",
                                                          "removed": bool(result["removed"])})
            output(result)
            return 0
        try:
            data = json.loads(Path(args.file).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("--file unreadable: %s" % exc)
        result = byline.set_config(home, data)
        authority.audit(str(home), "byline.set", {"what": "byline set", "actor": "owner", "sha8": result["sha8"]})
        output(result)
        return 0
    if op == "show":
        output(byline.show(home))
        return 0
    if op == "trailer":
        line = byline.trailer(home, repo=Path(args.repo).expanduser().resolve() if args.repo else None)
        if line:
            print(line)
        return 0
    repo = Path(args.repo).expanduser().resolve()
    a = authority.actor()
    if a["owner"]:
        output(byline.hook_install(home, repo))
        return 0
    own = Path(a["home"]).resolve()

    def refuse(target, why):
        authority.audit(a["home"], "authority.refused", {"what": "byline hook install", "code": "own_home_only",
                                                         "target": str(target), "run": a["run"], "actor": a["id"]})
        raise authority.AuthorityError("own_home_only", "a session installs the Byline hook only for its own "
                                       "home and a repo inside it (%s): %s" % (own, why), what="byline hook install")
    if not authority.same_home(home, a["home"]) or not (repo == own or own in repo.parents):
        refuse(repo, "not %s" % repo)
    try:
        # #70 F1: the file written must be inside the home too, not only --repo (a linked worktree of an outside
        # repo, or core.hooksPath, puts the hooks dir elsewhere).
        output(byline.hook_install(home, repo, within=own))
    except byline.HookOutside as exc:
        refuse(exc.target, str(exc))
    return 0


def _profile(args, home):
    """Role profiles. set/clear are owner-only (a session cannot choose or change its own defaults) and audited;
    show is read-only. Never opens a Store."""
    from . import authority, profiles
    op = args.profile_command
    if op == "show":
        output(profiles.show(home))
        return 0
    authority.owner_only("profile " + op)
    result = profiles.set_config(home, args.name) if op == "set" else profiles.clear_config(home)
    authority.audit(str(home), "profile." + ("set" if op == "set" else "cleared"),
                    {"what": "profile " + op, "actor": "owner", "from": result["from"], "to": result.get("to")})
    output(result)
    return 0


def _doctor_gate(args, home, what="doctor"):
    """G4: the owner is unchanged. A session runs doctor on its own home; on another home H only while it holds
    an active worker.manage / adapter.manage / runtime.request delegation whose homes cover H (audited
    authority.used with the delegation ID). Host-path flags stay own-home only. Every refusal is audited.
    i17 C5: `export runs` and `routine verify` use the same fence; `what` names the command in audit rows."""
    from . import authority, roster
    a = authority.actor()
    if a["owner"] or authority.same_home(home, a["home"]):
        return
    target = str(Path(home).expanduser().resolve())
    row = {"what": what, "target": target, "actor": a["id"], "run": a["run"]}

    def refuse(code, message, **extra):
        authority.audit(a["home"], "authority.refused", dict(row, code=code, **extra))
        raise authority.AuthorityError(code, message, what=what)

    used = [flag for attr, flag in DOCTOR_HOST_FLAGS if getattr(args, attr, None)]
    if getattr(args, "relay_channel", "fieldpost") != "fieldpost":
        used.append("--relay-channel")
    if getattr(args, "remote_channel", "relay") != "relay":
        used.append("--remote-channel")
    if used:
        refuse("own_home_only", "%s %s in a session reads only its own home (%s), not %s"
               % (what, " ".join(used), a["home"], target), flags=used)
    state = roster.company_state_for_home(a["home"])
    for action in DOCTOR_DELEGATIONS:
        d = authority.covering(state, a["id"], action,
                               lambda sc: "homes" in sc and authority.homes_cover(sc["homes"], home, a["home"]))
        if d is not None:
            authority.audit(a["home"], "authority.used", dict(row, action=action, delegation=d["id"]))
            return
    refuse("own_home_only", "%s in a session reads only its own home (%s), not %s, unless a %s delegation "
           "covers it" % (what, a["home"], target, " / ".join(DOCTOR_DELEGATIONS)))


def _delegated_runtime_request(store, home, args, runtime):
    """M28 item 10: owner, or a session holding runtime.request covering the target home (never its own)."""
    from . import authority
    a = authority.actor()
    by = authority.check_by(a, args.by)
    settings = runtime.parse_assignments(args.set)
    if not a["owner"] and "daily_limit" in settings:
        # D6a: the spend ceiling is limit.raise (P1b, max_usd_per_day <= 150), never a runtime.request side door.
        authority.audit(a["home"], "authority.refused", {"what": "runtime request daily_limit", "actor": a["id"],
                                                         "run": a["run"], "code": "use_limit_raise"})
        raise authority.AuthorityError("use_limit_raise", "daily_limit is not changed under runtime.request; it "
                                       "needs limit.raise (M28 P1b) or the owner")
    res = authority.require("runtime.request", home=a.get("home") or home, target_home=home,
                            what="runtime request %s" % home,
                            check=lambda sc: authority.homes_cover(sc["homes"], home, a.get("home")))
    if a["owner"]:
        return store.runtime_request(settings, args.reason, by, key=args.key)
    w = res["warrant"]
    return authority.fenced(w, lambda: store.runtime_request(settings, args.reason, a["id"], key=args.key,
                                                             origin="delegated", delegation=res["delegation"],
                                                             warrant=w))


def _delegated_limit(store, home, args):
    """M28 P1b/P1c limit.raise / limit.resume. Owner: unchanged (any day, any value, 0 disables). Session:
    limit.raise for today or persistent, 0 < usd <= min(the delegation's max_usd_per_day ("policy" = the ceiling,
    D18; a child is also held to its parent's bound), the effective
    ``limit.ceiling`` policy, initially $150 team policy); 0 only when that policy sets allow_disable. Every
    target, the actor's own home included, must be covered by the delegation's ``homes`` (D10a; a self-raise
    is audited and listed by doctor). limit.resume needs a scope covering the target home. File writes are
    D4-fenced."""
    from . import authority
    a = authority.actor()
    own = not a["owner"] and authority.same_home(home, a["home"])
    if args.limit_command == "resume":
        by = authority.check_by(a, args.by)
        res = authority.require("limit.resume", home=a.get("home") or home, target_home=home,
                                what="limit resume %s" % home,
                                check=lambda sc: authority.homes_cover(sc["homes"], home, a.get("home")))
        latest = failure_streak(store.run_list(50))  # MTG F1: yielded runs are skipped
        from datetime import datetime, timezone
        # #98 P3: resume also asks for an early try of a provider pause (the engine sets next_try_at = now and audits)
        fields = dict(resume_after_run=latest, resumed_by=by,
                      provider_resume_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"))
        if res["delegation"]:
            fields.update(delegation=res["delegation"], resumed_run=a["run"])
        return authority.fenced_file(res["warrant"], lambda: write_limit_override(home, **fields))
    if not math.isfinite(args.usd):  # D18-r2: defence in depth beside the argparse type
        raise ValueError("The limit must be a finite number.")
    if args.usd < 0:
        raise ValueError("The limit cannot be negative.")
    duration = "persistent" if args.persistent else "today"
    if args.persistent and args.date:
        raise ValueError("--persistent and --date are exclusive.")
    day = args.date or utc_day()
    if len(day) != 10 or day[4] != "-" or day[7] != "-":
        raise ValueError("--date must be a UTC day YYYY-MM-DD.")
    if not a["owner"]:
        from . import roster
        cap = authority.ceiling(roster.company_state_for_home(a.get("home") or home))
        if day != utc_day():
            authority.owner_only("limit raise")
        if (args.usd == 0 and not cap["allow_disable"]) or (cap["usd"] is not None and args.usd > cap["usd"]):
            authority.exceeds_ceiling(a, args.usd, cap)  # D18-r2 (4): team policy, not owner-only
    by = authority.check_by(a, args.by)
    extra = {"usd": args.usd, "duration": duration, "self_raise": own}
    res = authority.require("limit.raise", home=a.get("home") or home, target_home=home,
                            what="limit raise %s %s %s" % (args.usd, duration, home), extra=extra,
                            check=lambda sc: authority.homes_cover(sc["homes"], home, a.get("home"))
                            and (sc["max_usd_per_day"] is None or args.usd <= sc["max_usd_per_day"]) and duration in sc["durations"])
    if args.persistent:
        reason = args.reason or "limit raise %s persistent" % args.usd
        if a["owner"]:
            return store.runtime_request({"daily_limit": args.usd}, reason, by, key=args.key)
        w = res["warrant"]
        return authority.fenced(w, lambda: store.runtime_request({"daily_limit": args.usd}, reason, a["id"],
                                                                 key=args.key, origin="delegated",
                                                                 delegation=res["delegation"], warrant=w))
    fields = dict(date=day, limit_usd=args.usd, set_by=by)
    if res["delegation"]:
        fields.update(delegation=res["delegation"], set_run=a["run"], self_raise=own)
    return authority.fenced_file(res["warrant"], lambda: write_limit_override(home, **fields))


def _delegated_worker(home, args):
    """M28 P1b worker.manage. Owner: unchanged. Session: a delegation whose homes cover the member target and
    whose ops name this `worker` subcommand (D9a); never its own home (runtime_restart, M19); install only the
    standard worker plist (D9b); stop/restart/remove only while the target is idle (D9c); outcome recorded (D4)."""
    from . import authority, install
    a = authority.actor()
    op = args.worker_command
    if a["owner"]:
        return install.handle(args, home)
    what = "worker %s %s" % (op, home)

    def refuse(code, message):
        authority.audit(a["home"], "authority.refused", {"action": "worker.manage", "what": what, "op": op,
                                                         "target": str(Path(home).resolve()),
                                                         "actor": a["id"], "run": a["run"], "code": code})
        raise authority.AuthorityError(code, message, action="worker.manage")

    if authority.same_home(home, a["home"]):
        refuse("own_home", "a session changes its own worker with runtime_restart (M19), not worker %s" % op)
    res = authority.require("worker.manage", home=a["home"], target_home=home, what=what, extra={"op": op},
                            check=lambda sc: authority.homes_cover(sc["homes"], home, a["home"])
                            and install.op_covered(op, sc.get("ops")))
    params = None
    if op == "install":
        params = install.delegated_install_params(Path(home).resolve(), args, refuse)
    elif not install._agents_dir_allowed(getattr(args, "launch_agents_dir", None)):
        refuse("agents_dir", "--launch-agents-dir must be the default or a temporary test directory")
    install.check_loads_installed_file(op, args, refuse)
    if op != "install" and args.label and args.label != install.worker_label(install._identity(home)):
        refuse("label_not_standard", "worker.manage controls only the target's standard worker label")
    # P1c (c): an install over a loaded label replaces a running worker, so it holds the idle boundary too.
    gated = op in install.IDLE_GATED or (op == "install" and install.loaded(params["label"]) is not False)
    if not gated:
        return install.delegated_execute(home, args, res["warrant"], params)
    # D10c: hold the target's idle boundary through the launchd op; the worker starts no run while held.
    with Store(Path(home).resolve()) as target:
        hold = authority.fenced_file(res["warrant"], lambda: target.worker_hold_acquire(
            {"op": op, "actor": a["id"], "run": a["run"], "delegation": res["delegation"]}))
    if hold is None:
        if op == "restart":
            return _deferred_restart(home, a, res, what)
        # D11: refused, never deferred or retried; the hold was not taken and nothing else was written.
        if op == "install":
            refuse("not_idle", "target busy; ask again when idle (an install over a loaded worker is not deferred)")
        refuse("not_idle", "target busy; ask again when idle (%s is not deferred: a worker cannot record the "
                           "outcome of stopping itself)" % op)
    try:
        return install.delegated_execute(home, args, res["warrant"], params)
    finally:
        with Store(Path(home).resolve()) as target:
            target.worker_hold_release(hold["token"])


def _deferred_restart(home, a, res, what):
    """D10c: a busy target gets a deferred restart: an M19 runtime request with no settings, which the target's
    own runtime controller carries out at its next idle point and records (applied/failed). Needs a target
    worker started with --runtime-config; otherwise refused as not_idle with that reason."""
    from . import authority
    w = res["warrant"]
    try:
        with Store(Path(home).resolve()) as target:
            record = authority.fenced(w, lambda: target.runtime_request(
                {}, "worker.manage restart deferred (target busy)", a["id"], origin="delegated",
                delegation=res["delegation"], warrant=w))
    except authority.AuthorityError:
        raise
    except ValueError as error:
        authority.audit(a["home"], "authority.refused", {"action": "worker.manage", "what": what, "op": "restart",
                                                         "actor": a["id"], "run": a["run"], "code": "not_idle"})
        raise authority.AuthorityError("not_idle", "the target is busy and a deferred restart could not be "
                                                   "recorded: %s" % error, action="worker.manage")
    authority.audit(Path(home).resolve(), "authority.worker",
                    dict(authority.receipt(w), op="restart", stage="deferred", request=record.get("id")))
    return {"outcome": "deferred", "request": record.get("id"), "status": record.get("status"),
            "delegation": res["delegation"]}


def _delegated_adapter(home, args):
    """M28 P1b adapter.manage. Owner: unchanged. Session: a delegation whose labels name this
    com.synthetics.adapter.* label; only start, restart, or install that re-writes the installed plist with
    unchanged ProgramArguments/KeepAlive (D2). New executables, changed arguments, stop and remove: owner-only."""
    from . import authority, install
    a = authority.actor()
    op = args.adapter_command
    if a["owner"]:
        return install.handle(args, home)
    what = "adapter %s %s" % (op, args.label)

    def refuse(code, message):
        authority.audit(a["home"], "authority.refused", {"action": "adapter.manage", "what": what, "op": op,
                                                         "actor": a["id"], "run": a["run"], "code": code})
        raise authority.AuthorityError(code, message, action="adapter.manage")

    install._check_prefix(args.label, install.ADAPTER_PREFIX)
    if op == "install" and getattr(args, "review", None):
        # P1c-b adapter.install: a new or changed adapter whose code matches an accepted review's frozen sums
        from . import roster
        state = roster.company_state_for_home(a["home"])

        def refuse_install(code, message):
            authority.audit(a["home"], "authority.refused", {"action": "adapter.install", "what": what, "op": op,
                                                             "actor": a["id"], "run": a["run"], "code": code})
            raise authority.AuthorityError(code, message, action="adapter.install")
        plan = install.adapter_install_plan(home, args, state, refuse_install)
        res = authority.require("adapter.install", home=a["home"], what=what,
                                extra={"op": op, "label": args.label, "review": plan["review"]["sha256"]},
                                check=lambda sc: install.adapter_plan_within(plan, sc))
        return install.delegated_adapter_install(home, args, plan, res["warrant"], refuse_install)
    if op not in install.ADAPTER_DELEGATED_OPS:
        refuse("owner_only", "adapter %s is owner-only (it cuts a channel); delegated: %s"
               % (op, ", ".join(install.ADAPTER_DELEGATED_OPS)))
    res = authority.require("adapter.manage", home=a["home"], what=what, extra={"op": op, "label": args.label},
                            check=lambda sc: install.label_covered(args.label, sc.get("labels")))
    return install.delegated_adapter(home, args, res["warrant"], refuse)


CONTRACT_COMMANDS = ("version", "inbound", "event-status", "event-reply", "chat-history", "chat-send", "chat-display", "question", "identity", "pending", "claim", "ack", "hop", "reconcile", "uncertain",
                     "asks-out", "ask-leg", "ask-in", "leg-handled",
                     "claims-via", "claims-out", "claim-in", "claim-result", "ask-claim-in")


def _refuse_in_session(what):
    """Credential and channel operations are for operators and adapters, never a model session."""
    if os.environ.get(SESSION_ENV):
        raise ValueError("%s is an operator operation and is refused inside an employee session (%s is set)."
                         % (what, SESSION_ENV))


def channel_provision(name, source_prefixes, homes, key_dir=DEFAULT_CHANNEL_DIR, by="operator", routes=None):
    """Create NAME.key (32 random bytes, hex, 0600 in a 0700 dir) unless it exists, then register
    its hash in every home. Idempotent. Returns hashes and paths only, never key material."""
    import secrets
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name or ""):
        raise ValueError("Channel name must be letters, digits, dot, dash or underscore.")
    directory = Path(key_dir).expanduser()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    key_path = directory / (name + ".key")
    created = False
    if not key_path.exists():
        fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(secrets.token_hex(32) + "\n")
        created = True
    digest = Store.credential_hash(read_credential_file(key_path))
    registered = []
    for home in homes:
        with Store(Path(home).expanduser()) as store:
            store.identity()
            record = store.channel_register(name, digest, source_prefixes, by, routes=routes)
            registered.append(dict(home=str(store.home), source_prefixes=record["source_prefixes"],
                                   routes=record.get("routes") or []))
    return dict(channel=name, key_file=str(key_path), key_created=created, key_sha256=digest, homes=registered)


def project_command(store, args):
    """M21 CLI. bind/unbind/bindings/capture-drain/export may run in a session (E2/B2, audited with --by).
    M28: grant and redact need the owner or a delegation (project.grant / project.redact); import is owner-only."""
    from . import authority, capture
    cmd = args.project_command
    if getattr(args, "project", None) in capture.RESERVED_PROJECTS:
        raise ValueError("%s is a reserved name, not a project." % args.project)
    if cmd == "bind":
        return capture.bind(store, args.project, thread=args.thread, source_prefixes=args.source_prefixes,
                            by=args.by, reason=args.reason)
    if cmd == "unbind":
        return capture.unbind(store, args.binding, by=args.by, reason=args.reason)
    if cmd == "bindings":
        return capture.bindings(store, include_ended=args.all)
    if cmd == "capture-drain":
        return capture.capture_drain(store, limit=args.limit)
    if cmd == "mirror-drain":
        from . import projectmirror
        authority.owner_only("project mirror-drain")
        return {"drain": projectmirror.drain(store, force=True), "prune": projectmirror.prune(store)}
    if cmd == "push":  # storage P5a: the owner's steps 1 and 3 (projectpush.py); step 2 is the relay CLI's
        from . import projectpush, roster
        authority.owner_only("project push")
        if bool(args.out) == bool(args.confirm):
            raise ValueError("give exactly one of --out FILE (step 1) or --confirm FILE (step 3)")
        if args.all:
            if args.project or not args.out:
                raise ValueError("--all takes no project and needs --out DIR (one bundle per project)")
            return projectpush.export_all(roster.root_of_home(store.home), args.out)
        if not args.project:
            raise ValueError("name the project to push, or use --all --out DIR")
        if args.out:
            return projectpush.export_bundle(roster.root_of_home(store.home), args.project, args.out)
        return projectpush.confirm(store.home, args.project, args.confirm)
    if cmd == "pull":  # storage P5b: back to a single box from a bundle (the relay's `project export`)
        from . import projectpush
        authority.owner_only("project pull")
        return projectpush.pull(store.home, args.project, args.from_file)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", args.project or ""):
        raise ValueError("Project names are lower-case letters, digits, dash or underscore.")
    exists = capture.project_exists(store, args.project)
    by = getattr(args, "by", None)
    warrant = None
    if cmd == "import":
        authority.owner_only("project import")
    elif cmd == "grant":
        by, warrant = _delegated_project_grant(store, args)
    elif cmd == "redact":
        a = authority.actor()
        authority.company_owner_only(a, store.home, "project redact", project=args.project, entry=args.entry)
        by = authority.check_by(a, by)
        warrant = authority.require("project.redact", home=store.home,
                                    what="project redact %s %s" % (args.project, args.entry),
                                    check=lambda sc: args.project in sc["projects"] or "*" in sc["projects"])["warrant"]
    if cmd not in ("grant", "import") and not exists:
        # Backlog 51: only grant, import and bind create a project; reading or redacting an unknown one must not
        # leave an empty store (and its directory) behind.
        raise ValueError("No project %s (only `project grant`, `project import` or `project bind` creates one)."
                         % args.project)
    if cmd == "import":
        capture.import_project(store, args.project, args.jsonl)
        with capture.open_project(store, args.project) as ps:
            return dict(project=args.project, head_seq=ps.head_seq())
    with capture.open_project(store, args.project) as ps:
        if cmd == "grant":
            return authority.fenced(warrant, lambda: ps.grant(args.employee, args.mode, by=by, warrant=warrant))
        if cmd == "grants":
            return ps.grants()
        if cmd == "redact":
            return authority.fenced(warrant, lambda: ps.redact(args.entry, reason=args.reason, by=by,
                                                               warrant=warrant))
        if cmd == "export":
            return dict(project=args.project, export_through=ps.rebuild_export() if args.rebuild else ps.export())
        if cmd == "view":
            a = authority.actor()
            if not a["owner"] and not ps.may_read(a["id"]):
                raise ValueError("No read grant on project %s." % args.project)
            if args.write:
                if args.as_of is not None or args.out:
                    raise ValueError("--write regenerates view.md at head; it takes no --as-of or --out.")
                return dict(project=args.project, view=str(ps.view_path), written=ps.write_view(),
                            head_seq=ps.head_seq())
            text = ps.view(args.as_of)
            if args.out:
                Path(args.out).expanduser().write_text(text, encoding="utf-8")
                return dict(project=args.project, out=str(Path(args.out).expanduser()), bytes=len(text.encode()))
            sys.stdout.write(text)
            return None
    raise ValueError("unknown project command %s" % cmd)


def _delegated_project_grant(store, args):
    """M28 item 1: owner, or a session holding project.grant for this project and mode; never to itself."""
    from . import authority, roster
    a = authority.actor()
    authority.company_owner_only(a, store.home, "project grant", project=args.project, employee=args.employee,
                                 mode=args.mode)
    company = roster.company_state_for_home(store.home)
    by = authority.check_by(a, args.by, company)
    if not a["owner"]:
        grantee = roster.resolve(company, args.employee)["id"] or args.employee
        if grantee == a["id"]:
            authority.audit(a["home"], "authority.refused", {"what": "project grant", "actor": a["id"],
                                                             "run": a["run"], "code": "self_promotion"})
            raise authority.AuthorityError("self_promotion", "a session cannot grant itself project access")
    res = authority.require("project.grant", home=store.home,
                            what="project grant %s %s %s" % (args.project, args.employee, args.mode),
                            check=lambda sc: (args.project in sc["projects"] or "*" in sc["projects"])
                            and authority.MODES.index(args.mode) <= authority.MODES.index(sc["max_mode"]))
    return by, res["warrant"]


def _export_runs(home, args, ledgerline):
    if not (Path(home) / "state.sqlite3").is_file():
        raise ValueError("No Synthetics home at %s." % home)
    lines = ledgerline.export_runs(home, run=args.run, since=args.since, audit=args.audit)
    if args.out:
        descriptor = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            count = 0
            for line in lines:
                handle.write(json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n")
                count += 1
        output({"out": args.out, "lines": count})
    else:
        for line in lines:
            sys.stdout.write(json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n")
    return 0


def _usage_view(store, days):
    """`usage`: Store.usage (with the A2 by_executor split) plus the hourly reviews' idle skips (cost visibility S1 h3). CLI only: Store.context()
    calls Store.usage too, and the session snapshot must not grow."""
    from . import routines
    view = store.usage(days=days, by_executor=True)
    skips = [dict(kind=w["routine"]["kind"], idle_skip=w["routine"].get("idle_skip") is True,
                  idle_skips=int(w["routine"].get("idle_skips") or 0),
                  paced_reviews=int(w["routine"].get("paced_reviews") or 0),
                  last_idle_skip_at=w["routine"].get("last_idle_skip_at"))
             for w in store.work_list("open") if routines.is_routine(w)
             and w["routine"].get("kind") in routines.IDLE_SKIP_KINDS]
    # Cost visibility V1 + S2: why usage grew (7 days against the 7 before) and what to change. CLI only, like above.
    from . import capture, costwhy
    works = {w["id"]: w for w in store.work_list()}
    why = costwhy.why(store._all("runs"), works, capture.humans(store), home=str(store.home),
                      today=view["today"]["day"])
    return dict(view, idle_skips=skips, why=why)


def _routine_command(store, args):
    """RTN P1. The CLI gate (_m28_gate) has already refused sessions for everything but list."""
    from . import routines
    cmd = args.routine_command
    if cmd == "seed":
        kinds = [k.strip() for k in args.kinds.split(",") if k.strip()]
        held = [k for k in kinds if k not in routines.SEED_KINDS]
        if held:
            raise ValueError("cannot seed %s: kinds are %s" % (", ".join(held), ", ".join(routines.SEED_KINDS)))
        every = {}
        for item in args.every:
            kind, _, minutes = item.partition("=")
            if not minutes.strip().isdigit():
                raise ValueError("--every takes KIND=MINUTES, got %r" % item)
            every[kind.strip()] = int(minutes)
        first = {}
        for item in args.first:
            kind, _, when = item.partition("=")
            if not when.strip():
                raise ValueError("--first takes KIND=<ISO-8601Z | +MIN>, got %r" % item)
            first[kind.strip()] = when.strip()
        return store.routine_seed(kinds, every=every, dream_at=args.dream_at, first=first)
    if cmd == "cadence":
        return store.routine_cadence(args.kind, args.minutes)
    if cmd == "idle-skip":
        return store.routine_idle_skip(args.kind, args.state == "on", full_every=args.full_every)
    if cmd == "restore":
        return store.routine_restore(args.kind)
    if cmd == "teardown":
        if not args.all and not args.kinds:
            raise ValueError("name the kinds to tear down, or --all")
        return store.routine_teardown(None if args.all else args.kinds, reason=args.reason)
    return store.routine_list()


def main(argv=None):
    args = parser().parse_args(argv)
    if args.command == "open-chatgpt":
        # LaunchServices can forward the caller environment on a cold start.
        # Never scrub the parent or accept arbitrary targets, arguments or URLs.
        import subprocess
        if sys.platform != "darwin":
            print("open-chatgpt requires macOS", file=sys.stderr)
            return 1
        try:
            result = subprocess.run(
                ["/usr/bin/open", "-a", "/Applications/ChatGPT.app"],
                env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}, cwd="/",
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except subprocess.TimeoutExpired:
            print("ChatGPT launch timed out; outcome unknown, check before retrying", file=sys.stderr)
            return 1
        except OSError as error:
            print("Cannot run open: %s" % error, file=sys.stderr)
            return 1
        if result.returncode:
            print("Launch request failed; check /Applications/ChatGPT.app and GUI session", file=sys.stderr)
            return 1
        output({"status": "requested", "note": "An already running app retains its environment."})
        return 0
    if args.command == "steward":
        if args.steward_command == "inspect":
            from .steward import inspect_bundle
            report = inspect_bundle(args.artifact)
        else:
            from .steward_review import rehearse
            report = rehearse(args)
        output(report)
        return int("error" in report)
    home = Path(args.home).expanduser().resolve()
    previous_term = None
    stopped_by_signal = []
    try:
        if args.command == "secret":
            _refuse_in_session("secret " + args.secret_command)
            from . import secret_cli
            output(secret_cli.handle(args, home))
            return 0
        if args.command == "telegram":
            from .telegram_cli import handle
            output(handle(args, home))
            return 0
        if args.command == "setup":
            # Distribution D2: an owner command; each step is a child `synthetics` process without session env.
            _refuse_in_session("setup")
            from . import setup as setup_command
            return setup_command.cli(args, home)
        if args.command == "desk":
            from . import desk_setup
            return desk_setup.cli(args, home)
        if args.command == "postern":
            # An adapter process: it never opens a Store, only the channel contract CLI.
            _refuse_in_session("postern run")
            from . import postern
            return postern.run(args.config, once=args.once, interval=args.interval)
        if args.command == "pennant":
            # The Slack adapter. run holds Slack tokens and a channel key; on reopens posting.
            # off stays open to anyone who can read pennant.json: stopping posts must never be harder than starting.
            from . import pennant
            if args.pennant_command != "off":
                _refuse_in_session("pennant " + args.pennant_command)
            if args.pennant_command == "connector":
                from . import pennantconnector
                return pennantconnector.run(args.config, once=args.once, interval=args.interval)
            if args.pennant_command == "hub":
                from . import pennanthub
                return pennanthub.run(args.config, once=args.once, interval=args.interval)
            if args.pennant_command == "run":
                return pennant.run(args.config, once=args.once, interval=args.interval)
            return pennant.cli(args)
        if args.command == "job":
            # #180 s3: session-only (jobs._session); it opens the Store with the session's run id itself.
            from . import jobs
            output(jobs.cli(args, home))
            return 0
        if args.command == "machine":
            # Never opens a Store: bookings are shared by every home on this computer (docs/machine.md).
            from . import machine
            return machine.cli(args, home)
        if args.command == "lantern":
            # #177 (2): a company process; it never opens a Store. once/run refuse real homes in a session (F3).
            from . import lantern
            return lantern.cli(args, home)
        if args.command == "company":
            # Corp deploy CD4: the owner's join; never opens a Store (refused in a session).
            _refuse_in_session("company join")
            from . import companyjoin
            return companyjoin.cli(args, home)
        if args.command == "usage" and (args.weekly or args.preview or args.install_weekly or args.clear_weekly or args.enable_notices or args.enable_pacing):
            from . import authority, weekly
            authority.owner_only("usage --weekly")
            if args.enable_pacing and not args.enable_notices:
                raise ValueError("--enable-pacing requires --enable-notices")
            if args.all_homes or sum((args.weekly, bool(args.install_weekly), args.clear_weekly)) != 1 or (
                    args.preview and not args.weekly) or (args.enable_notices and not args.install_weekly):
                raise ValueError("Choose --weekly [--preview FILE], --install-weekly FILE [--enable-notices] or --clear-weekly alone")
            with Store(home) as store:
                store.identity()
                print(weekly.report(store, args.preview, explicit=True) if args.weekly
                      else weekly.change(store, args.install_weekly, args.enable_notices, args.enable_pacing))
            return 0
        if args.command == "usage" and args.all_homes:
            from . import usageall
            output(usageall.report(home))
            return 0
        if args.command == "upgrade":
            # Corp deploy CD5: read-only and offline; never opens a Store (owner_only inside a session).
            if args.upgrade_command == "cost-defaults":
                # 0.2.1 cost defaults C4: owner-only; a dry run opens no Store.
                from . import costdefaults
                return costdefaults.cli(args, home)
            from . import upgradecheck
            return upgradecheck.cli(args, home)
        if args.command == "system-prompt":
            # Read-only, never opens a Store: reads only the company log and the home's prompt.local.md.
            from .brain import system_prompt
            print(system_prompt(Path(home).expanduser().resolve()), end="")
            return 0
        if args.command == "doctor":
            # Read-only: never opens a Store (which would create or migrate state). G4: fenced in sessions.
            _doctor_gate(args, home)
            from . import doctor
            report = doctor.diagnose(home, label=args.label, compare=args.compare_legacy, key_files=args.key_file,
                                     collector_plists=args.collector_plist, collector_dirs=args.collector_dir,
                                     relay_routes=args.relay_routes, relay_channel=args.relay_channel,
                                     remote_channel=args.remote_channel,
                                     brain_config=args.brain_config, ready=args.ready,
                                     executor_probe=(args.executor or "") if (args.executor_probe or args.executor
                                                                               or args.probe_model) else None,
                                     probe_model=args.probe_model, launch_agents_dir=args.launch_agents_dir)
            print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) if args.json
                  else doctor.render(report))
            if args.ready:
                return 0 if report["ready"]["ready"] else 1
            return 0 if report.get("ok") else 1
        if args.command == "worker":
            # M28 P1b worker.manage (D9); an employee changes its own worker only through runtime_restart (M19).
            output(_delegated_worker(home, args))
            return 0
        if args.command == "adapter":
            # M28 P1b adapter.manage (D2): start/restart/reinstall an existing label under delegation.
            output(_delegated_adapter(home, args))
            return 0
        if args.command == "stop":
            current = worker_status(home)
            if current["running"]:
                if not current["pid"]:
                    raise RuntimeError("The worker is starting; try stopping it again in a moment.")
                os.kill(current["pid"], signal.SIGTERM)
            output({"stop_requested": current["running"], "pid": current["pid"]})
            return 0
        if args.command in ("run", "serve"):
            from .brain import make_brain
            from . import runtime

            runtime.check_brain_config_options(args)

            # A service manager's normal stop should clean up Claude/MCP children
            # just as Ctrl-C does. SIGKILL recovery uses the durable run fence.
            previous_term = signal.getsignal(signal.SIGTERM)
            def terminate(signum, frame):
                stopped_by_signal.append(signum)
                raise KeyboardInterrupt()
            signal.signal(signal.SIGTERM, terminate)
            model = None if args.brain_config is not None else args.model or (
                "claude-opus-5-5" if args.brain == "claude" else "")
            brain = make_brain(home, brain=args.brain, claude=args.claude, codex=args.codex, model=model,
                               timeout=args.timeout, budget=args.budget, brain_config=args.brain_config)
            if args.brain_config is not None:
                model = brain.configuration.model
            def update(event):
                print(json.dumps(event, ensure_ascii=False), file=sys.stderr, flush=True)
            if args.command == "run":
                engine = Engine(home, brain, on_update=update)
                output(engine.run(max_turns=args.turns))
                return 0
            controller = None
            if args.runtime_config or args.brain == "codex" or args.brain_config is not None:
                from . import runtime
                from .service import request_restart
                if args.runtime_config and Path(args.runtime_config).expanduser().resolve() != home / runtime.CONFIG_FILE:
                    raise ValueError("--runtime-config must be %s." % (home / runtime.CONFIG_FILE))
                from .install import resolve_claude, resolve_codex
                baseline = dict(claude="", model=model, budget=args.budget, timeout=args.timeout,
                                poll=args.poll, retry=args.retry, daily_limit=args.daily_limit,
                                limit_notify=args.limit_notify, limit_allow=args.limit_allow)
                if args.brain_config is not None:
                    baseline.update(brain="configured", brain_config=str(brain.configuration.path),
                                    brain_config_sha256=brain.configuration.fingerprint)
                elif args.brain == "codex":
                    baseline.update(brain="codex", codex=None)
                resolution_error = None
                try:
                    if args.brain_config is not None:
                        pass  # make_brain already validated the pinned configuration and its executable.
                    elif args.brain == "claude":
                        baseline["claude"] = resolve_claude(args.claude if args.claude != "claude" else None)
                    else:
                        baseline["codex"] = resolve_codex(args.codex if args.codex != "codex" else None)
                except ValueError as error:
                    if not args.runtime_config:
                        raise
                    # An explicit saved-runtime launch can outlive its original CLI installation.
                    # Do not grant a path on failed resolution; only a validated saved executor may win.
                    resolution_error = error
                controller = runtime.Controller(home, baseline, allowed_models=args.allow_model,
                                                allowed_claude=args.allow_claude,
                                                allowed_codex=args.allow_codex or None,
                                                label=os.environ.get("XPC_SERVICE_NAME"), restarter=request_restart,
                                                mode=args.restart_mode, argv=sys.argv)
                if resolution_error is not None:
                    loaded = controller.load()
                    if loaded["source"] not in ("file", "last-good"):
                        raise ValueError("%s No valid saved runtime is available: %s" %
                                         (resolution_error, "; ".join(loaded["problems"])))
                if args.brain == "codex" and not args.runtime_config:
                    # Auto-persisting Codex state makes its capabilities visible to Floor; it must not
                    # turn an explicit executor choice into permission to run a previously saved Claude.
                    loaded = controller.load()
                    selected = runtime.setting(loaded["effective"], "brain")
                    if selected != "codex":
                        source = "runtime.json" if loaded["source"] == "file" else "%s settings" % loaded["source"]
                        verb = "selects" if loaded["source"] == "file" else "select"
                        raise ValueError("This launch explicitly selects Codex, but %s %s %s. "
                                         "Have the owner switch the persisted executor and provision its allowed "
                                         "executable/model, or pass --runtime-config %s to explicitly follow "
                                         "the saved executor selection." %
                                         (source, verb, selected, home / runtime.CONFIG_FILE))
            engine = Engine(home, brain, on_update=update, daily_limit=args.daily_limit,
                            limit_notify=args.limit_notify, limit_allow=args.limit_allow, runtime=controller)
            try:
                engine.serve(
                    poll_seconds=args.poll,
                    retry_seconds=args.retry,
                    on_stop=lambda reason, failures: _queue_stop_alert(
                        home, reason, failures, engine.limit_notify),
                )
            except WorkerStopped as error:
                # Deliberate stop: exit 0 so launchd KeepAlive{SuccessfulExit:false} leaves it stopped.
                print("synthetics: %s" % error, file=sys.stderr)
            except HomeSealed as error:
                # Satchel P2 (Rowan #111 L1): a sealed (moved) home stays stopped; exit 0 so KeepAlive doesn't loop.
                print("synthetics: %s" % error, file=sys.stderr)
            except SelfRestart as error:
                print("synthetics: restarting for runtime request %s (exit %d)" % (error, EXIT_RESTART), file=sys.stderr)
                return EXIT_RESTART
            return 0
        if args.command == "status":
            output(status(home))
            return 0
        if args.command == "floor" and args.floor_command == "verify":
            # MTG F3: read-only (sqlro, never a Store), fenced exactly like doctor and `routine verify`.
            _doctor_gate(args, home, what="floor verify")
            from . import flooraccept
            output(flooraccept.verify(home, args.run))
            return 0
        if args.command == "floor" and args.floor_command == "import":
            # #172 Floor import: owner, or a session holding meeting.import (never its own home). Exit 2 on refusal.
            from . import authority, floorimport
            try:
                output(floorimport.import_transcript(home, args.file, args.meeting, title=args.title,
                                                     held_at=args.held_at, by=args.by))
            except (floorimport.ImportRefused, authority.AuthorityError) as error:
                print("synthetics: %s" % error, file=sys.stderr)
                return 2
            return 0
        if args.command == "floor":
            from . import floor as floor_cli
            return floor_cli.attach(home, args.key_file)
        if args.command == "answer-desk":
            from . import answer_desk
            answer_desk.refuse_in_session(args.desk_command)
            root = Path(args.root).expanduser().resolve() if args.root else home.parent
            if args.desk_command == "pair":
                code = answer_desk.pair(root, human=args.human)
                print("Type this code at http://127.0.0.1:<desk port>/pair within 5 minutes: %s" % code)
                return 0
            if args.desk_command == "logout-all":
                answer_desk.logout_all(root)
                print("Every paired browser is logged out.")
                return 0
            def desk_ready(server):
                print(json.dumps({"answer_desk": "http://%s:%d/" % server.server_address[:2], "root": str(root)}),
                      file=sys.stderr, flush=True)
            try:
                answer_desk.serve(root, args.key_file, port=args.port, ready=desk_ready)
            except KeyboardInterrupt:
                pass
            return 0
        if args.command == "web":
            from . import lookout
            root = Path(args.root).expanduser().resolve() if args.root else home.parent
            if args.bind != lookout.BIND:
                raise ValueError("Lookout binds to 127.0.0.1 only.")
            token = None
            if args.inside:
                from . import inside
                token = inside.new_token()
            elif args.inside_url_file:
                raise ValueError("--inside-url-file needs --inside.")
            def ready(server):
                shown = {"lookout": "http://%s:%d/" % server.server_address[:2], "root": str(root)}
                if token:
                    url = "http://%s:%d/inside?k=%s" % (server.server_address[:2] + (token,))
                    where = Path(args.inside_url_file).expanduser() if args.inside_url_file else root / inside.URL_FILE
                    inside.write_url(where, url)
                    shown.update(inside=url, inside_url_file=str(where))
                print(json.dumps(shown), file=sys.stderr, flush=True)
            try:
                lookout.serve(root, port=args.port, ready=ready, desk=args.desk_port, inside=token)
            except KeyboardInterrupt:
                pass
            return 0
        if args.command == "prune-runs":
            # E4 retention (Codex Q2): housekeeping of the home's own diagnostic files, no approval gate. A session
            # prunes only its own home (doctor's fence, narrowed to own home); a refusal is audited.
            from . import authority, runtime as runtime_settings
            a = authority.actor()
            if not a["owner"] and not authority.same_home(home, a["home"]):
                authority.audit(a["home"], "authority.refused", {"what": "prune-runs", "target": str(home),
                                                                 "actor": a["id"], "run": a["run"],
                                                                 "code": "own_home_only"})
                raise authority.AuthorityError("own_home_only", "prune-runs in a session prunes only its own home "
                                               "(%s), not %s" % (a["home"], home), what="prune-runs")
            if not a["owner"] and (args.keep_days is not None or args.max_mb is not None):
                # E4-r1 G2 (Codex event-9c211ffd): a session prunes by the configured rules only; runs_keep_days and
                # runs_max_mb change only through runtime.json (owner config), which runtime_restart can't set.
                authority.audit(a["home"], "authority.refused", {"what": "prune-runs", "target": str(home),
                                                                 "actor": a["id"], "run": a["run"],
                                                                 "code": "owner_only"})
                raise authority.AuthorityError("owner_only", "prune-runs --keep-days/--max-mb are owner-only: a session "
                                               "prunes by runtime.json runs_keep_days/runs_max_mb", what="prune-runs")
            try:
                config = json.loads((home / runtime_settings.CONFIG_FILE).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                config = {}
            keep = args.keep_days if args.keep_days is not None else float(runtime_settings.setting(config, "runs_keep_days"))
            size = args.max_mb if args.max_mb is not None else float(runtime_settings.setting(config, "runs_max_mb"))
            with Store(home) as store:
                store.identity()
                output(store.runs_prune(keep_days=keep, max_mb=size, dry_run=args.dry_run))
            if not a["owner"]:
                authority.audit(a["home"], "authority.used", {"what": "prune-runs", "target": str(home),
                                                              "actor": a["id"], "run": a["run"],
                                                              "dry_run": bool(args.dry_run)})
            return 0
        if args.command == "home":
            _refuse_in_session("home %s" % args.home_command)
            from . import satchel
            if args.home_command == "extract":
                run = satchel.extract_move if args.move else satchel.extract
                output(run(home, args.out, timeout=args.timeout or satchel.DEFAULT_TIMEOUT))
                return 0
            if args.home_command == "recreate":
                maps = []
                for item in args.map:
                    old, sep, new = item.partition("=")
                    if not sep or not old or not new:
                        raise ValueError("--map takes OLD=NEW")
                    maps.append((old, new))
                output(satchel.recreate(args.archive, args.into, from_move=args.from_move, source_lost=args.source_lost,
                                        attest=args.attest, maps=maps))
                return 0
            if args.home_command in ("held", "release", "drop", "release-captures"):
                with Store(home) as store:
                    store.identity()
                    if args.home_command == "held":
                        output(store.outbox_held())
                    elif args.home_command == "release":
                        output(store.outbox_release(args.id, by=_human_or_fail(home, args.by, "--by")))
                    elif args.home_command == "drop":
                        output(store.outbox_drop(args.id, by=_human_or_fail(home, args.by, "--by"),
                                                 reason=args.reason))
                    else:
                        output(store.capture_release_held(by=_human_or_fail(home, args.by, "--by")))
                return 0
            report = satchel.verify(args.archive)
            output(report)
            return 0 if report["ok"] else 1
        if args.command == "export" or (args.command == "routine" and args.routine_command == "verify"):
            # i17 Ledgerline: read-only (sqlro, never a Store), fenced exactly like doctor (C5).
            what = "export runs" if args.command == "export" else "routine verify"
            _doctor_gate(args, home, what=what)
            from . import ledgerline
            if args.command == "routine":
                spill = args.spill_bytes if args.spill_bytes is not None else ledgerline.SPILL_BYTES
                output(ledgerline.verify_dream(home, args.run, spill_bytes=spill))
                return 0
            return _export_runs(home, args, ledgerline)
        if args.command == "channel" and args.channel_command == "provision":
            _refuse_in_session("channel provision")
            output(channel_provision(args.name, args.source_prefixes, args.homes, args.key_dir, args.by, args.routes))
            return 0
        if args.command == "channel" and args.channel_command == "selftest":
            from . import channeltest
            return channeltest.run_cli(args)
        if args.command == "channel" and args.channel_command in CONTRACT_COMMANDS:
            return channel_contract.run(args, home)
        if args.command in ("zoom-clear", "init", "handoff-codex", "question-routed", "access", "limit", "work", "runtime", "routine"):
            _m28_gate(args, home)
        if args.command == "byline":
            # #15 Byline: never opens a Store (identity is read with sqlro).
            return _byline(args, home)
        if args.command == "profile":
            return _profile(args, home)
        if args.command == "appearance":
            # Public drawing data only; never opens a Store or changes the voice's persona.
            from . import appearance
            if args.appearance_command == "show":
                output(appearance.show(home))
            elif args.appearance_command == "set":
                output(appearance.set_config(home, args.accent, style=args.style, preset=args.preset))
            else:
                output(appearance.reset(home))
            return 0
        if args.command == "countersign":
            return _countersign(args, home)
        if args.command == "act-policy":
            return _act_policy(args, home)
        if args.command == "init":
            if args.profile is not None:
                from . import profiles
                profiles.shipped(args.profile)  # refuse an unknown profile before the home is created
            # #149 F1: validate everything that can refuse before the first write (no half-made homes).
            _init_refuse_existing(home)
            colleague, canonical = _init_colleague(home, args)
            humans_written = _init_humans(home, args.human, args.human_channels)
            if colleague is None:
                colleague = _human_or_fail(home, args.by or args.human, "--by")
        with Store(home) as store:
            if args.command == "init":
                from . import file_needs
                result = store.initialize(args.name, args.role, purpose=args.purpose,
                                          non_file_needs=file_needs.declared(args.profile, args.needs))
                seeded = []
                if args.routines == "default":
                    from . import costdefaults
                    seeded = [c["kind"] for c in store.routine_seed(list(costdefaults.SEED_KINDS))["created"]]
                if canonical is None:
                    store.entity_put(colleague, args.colleague_name or colleague, "person",
                                     "Initial colleague; provides onboarding and discusses work.")
                # #149 F2: a company person has no private entity row (the roster describes them); the welcome
                # comes from the canonical company ID, whatever label was given.
                store.feed(canonical or colleague,
                           "Welcome, %s. Your role is %s. %s Read your identity and current situation, introduce yourself through the outbox, and ask for onboarding information you need. Your workspace starts empty. Access to a working copy and company accounts will be provided separately."
                           % (args.name, args.role, args.purpose),
                           kind="onboarding", source="provisioning", external_id="welcome")
                shown = {"configured_claude": file_needs.notice(result, store),
                         "identity": result, "home": str(home), "workspace": str(home / "workspace"),
                         "humans": humans_written, "routines": seeded,
                         "colleague": {"id": canonical or colleague, "company_person": canonical is not None}}
                if args.profile is not None:
                    from . import profiles
                    shown["profile"] = profiles.set_config(home, args.profile)["to"]
                    store.audit_note("profile.set", "init --profile", {"what": "init --profile", "actor": "owner",
                                                                      "from": None, "to": shown["profile"]})
                output(shown)
            else:
                store.identity()
                if args.command == "feed":
                    credential = None
                    if args.credential_file:
                        _refuse_in_session("feed --credential-file")
                        credential = read_credential_file(args.credential_file)
                    common = dict(kind=args.kind, thread=args.thread, source=args.source,
                                  external_id=args.external_id, occurred_at=args.occurred_at, credential=credential,
                                  project=args.project, project_by=args.project_by, **_recipient_work(args))
                    try:
                        output(store.feed(args.sender, args.body, reply_to=args.reply_to,
                                          in_reply_to=args.in_reply_to, **common))
                    except ValueError:
                        # relay-answer G4: a reply to a question that has since closed, from its recipient, is
                        # kept as an ordinary message (answers nothing, wakes nothing) instead of being lost.
                        # Any other refusal stands. A refused feed wrote nothing, so the external ID is reused.
                        late = store.late_reply_target(args.reply_to, args.sender) if args.reply_to else None
                        if late is None:
                            raise
                        target = args.in_reply_to or late
                        event = store.feed(args.sender, args.body, reply_to=None, in_reply_to=target,
                                           late_answer=args.reply_to, **common)  # #170 Q5: stored urgent
                        output(dict(event, late_reply=dict(question_id=args.reply_to, in_reply_to=target,
                                                           note="question no longer open; kept as a plain message")))
                elif args.command == "channel":
                    if args.channel_command == "register":
                        _refuse_in_session("channel register")
                        digest = Store.credential_hash(read_credential_file(args.key_file))
                        output(store.channel_register(args.name, digest, args.source_prefixes, args.by,
                                                      routes=args.routes))
                    else:
                        output(store.channel_list())
                elif args.command == "ingest":
                    credential = None
                    if args.credential_file:
                        _refuse_in_session("ingest --credential-file")
                        credential = read_credential_file(args.credential_file)
                    allowed = {"sender", "body", "kind", "thread", "reply_to", "source", "external_id", "occurred_at", "in_reply_to",
                               "recipient_work_id", "project", "project_by"}
                    for number, line in enumerate(sys.stdin, 1):
                        if not line.strip():
                            continue
                        item = json.loads(line)
                        if not isinstance(item, dict) or set(item) - allowed:
                            raise ValueError("event line %s has unsupported fields" % number)
                        if "sender" not in item or "body" not in item:
                            raise ValueError("event line %s needs sender and body" % number)
                        # One result per input line makes a retrying adapter easy to write.
                        print(json.dumps(store.feed(credential=credential, **item), ensure_ascii=False), flush=True)
                elif args.command == "outbox":
                    output(store.outbox_list())
                elif args.command == "need":
                    from . import needs
                    output(needs.run(store, args))
                elif args.command == "docket":
                    view = store.docket(args.person)
                    if args.format == "json":
                        output(view)
                    else:
                        print(view["text"])
                elif args.command == "send":
                    method = store.question_ask if args.question else store.message_send
                    extra = dict(_recipient_work(args))
                    if args.work_ids:
                        if not args.question:
                            raise ValueError("--also-work applies to --question only.")
                        extra["work_ids"] = ([args.work_id] if args.work_id else []) + args.work_ids
                    if args.level is not None:
                        if args.question:
                            raise ValueError("--level applies to messages only.")
                        extra["level"] = args.level
                    output(method(args.to, args.body, key=args.key, thread=args.thread,
                                  in_reply_to=args.in_reply_to, work_id=args.work_id, project=args.project,
                                  **extra))
                elif args.command == "question-routed":
                    output(store.question_routed(args.id, args.to_id, args.by))
                elif args.command == "thread":
                    output(store.thread_history(args.id, limit=args.limit, before=args.before))
                elif args.command == "handoff-codex":
                    from .codex_history import CodexHistoryExporter

                    identity = store.identity()
                    snapshot = CodexHistoryExporter(executable=args.codex).export_to(
                        args.id, args.snapshot, human_sender=_human_or_fail(home, args.human, "--human"),
                        assistant_sender=identity["id"])
                    conversation = args.thread or snapshot["thread"]
                    imported = store.thread_import(conversation, snapshot["messages"],
                                                   source="codex:" + args.id)
                    # Keep the address available on future work/reminder turns,
                    # which need not have a newly captured conversation event.
                    pins = store.memory_search(subject=identity["id"], limit=200)
                    if not any(m["predicate"] == "conversation_thread" and m["value"] == conversation for m in pins):
                        store.memory_put(identity["id"], "conversation_thread", conversation,
                                         kind="procedure", source=str(Path(args.snapshot).expanduser().resolve()))
                    output({"thread": conversation, "imported": len(imported),
                            "snapshot": str(Path(args.snapshot).expanduser().resolve()),
                            "warnings": snapshot["warnings"], "delivery": "history only; no messages replayed"})
                elif args.command == "inbox":
                    output(store.event_pending())
                elif args.command == "history":
                    output(store.event_search(args.query, thread=args.thread, limit=args.limit))
                elif args.command == "event":
                    output(store.event_get(args.id))
                elif args.command == "usage":
                    view = _usage_view(store, args.days)
                    if not os.environ.get(SESSION_ENV):
                        from . import weekly
                        summary = weekly.report(store)
                        if summary:
                            view["weekly"] = summary
                    output(view)
                elif args.command == "routine":
                    output(_routine_command(store, args))
                elif args.command == "backfill-cost":
                    output(store.run_cost_backfill())
                elif args.command == "limit":
                    output(_delegated_limit(store, home, args))
                elif args.command == "runs":
                    output(store.run_list(limit=args.limit))
                elif args.command == "zoom-clear":
                    output(store.clear_join(args.attempt))
                elif args.command == "audit":
                    output(store.audit_list(limit=args.limit))
                elif args.command == "entity":
                    output(store.entity_put(args.id, args.name, args.kind, args.description))
                elif args.command == "access":
                    if args.access_command == "grant":
                        output(store.access_grant(args.path, args.mode, args.purpose, granted_by=_human_or_fail(home, args.by, "--by")))
                    elif args.access_command == "revoke":
                        output(store.access_revoke(args.id, granted_by=_human_or_fail(home, args.by, "--by")))
                    else:
                        output(store.access_list())
                elif args.command == "entities":
                    output(store.entities(args.query))
                elif args.command == "remember":
                    output(store.memory_put(args.subject, args.predicate, args.value, kind=args.kind,
                                            source=args.source, replaces=args.replaces))
                elif args.command == "recall":
                    output(store.memory_search(args.query, subject=args.subject, include_superseded=args.history,
                                               match=args.match))
                elif args.command == "work":
                    if args.work_command == "add":
                        output(store.work_put(args.title, description=args.description, priority=args.priority, key=args.key))
                    elif args.work_command == "list":
                        output(store.work_list())
                    elif args.work_command == "get":
                        output(store.work_get(args.id))
                    else:
                        fields = {name: getattr(args, name) for name in ("status", "note", "waiting_for", "wake_at", "priority",
                                                                          "cancel_reason", "override")
                                  if getattr(args, name) is not None}
                        if args.evidence:
                            fields["evidence"] = [{"level": level, "ref": ref} for level, ref in args.evidence]
                        output(store.work_put(id=args.id, **fields))
                elif args.command == "runtime":
                    from . import runtime
                    if args.runtime_command == "show":
                        def peek(name):
                            try:
                                return json.loads((home / name).read_text(encoding="utf-8"))
                            except (OSError, ValueError) as error:
                                return {"unavailable": str(error)}
                        output(dict(state=runtime.read_state(home), file=peek(runtime.CONFIG_FILE),
                                    last_good=peek(runtime.LAST_GOOD_FILE), requests=store.runtime_requests(10)))
                    else:
                        output(_delegated_runtime_request(store, home, args, runtime))
                elif args.command == "authority":
                    from . import authority
                    output(authority.command(store, args))
                elif args.command == "project":
                    result = project_command(store, args)
                    if result is not None:  # `project view` prints Markdown itself
                        output(result)
                elif args.command == "roster":
                    from . import rostercli
                    output(rostercli.command(store, args))
                elif args.command == "wake":
                    output(store.feed("runtime", args.reason, kind="wake", source="manual"))
                elif args.command == "remind":
                    output(store.reminder_set(args.at, args.reason, work_id=args.work_id, key=args.key))
        return 0
    except KeyboardInterrupt:
        print("Worker stopped. Its work and pending messages are retained.", file=sys.stderr)
        # A service manager's SIGTERM is a deliberate stop for serve; Ctrl-C and `run` keep 130.
        return 0 if args.command == "serve" and stopped_by_signal else 130
    except (ValueError, RuntimeError, OSError) as error:
        print("synthetics: %s" % error, file=sys.stderr)
        return 1
    finally:
        if previous_term is not None:
            signal.signal(signal.SIGTERM, previous_term)


if __name__ == "__main__":
    raise SystemExit(main())
