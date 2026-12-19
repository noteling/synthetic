"""The first communication surface and operator interface for a synthetic."""

import argparse
import json
import math
import os
import re
import signal
import sys
from pathlib import Path

from . import __version__, capture
from .engine import Engine, HomeSealed, WorkerStopped, failure_streak, status, utc_day, worker_status, write_limit_override
from .runtime import EXIT_RESTART, SelfRestart
from . import channel as channel_contract
from .store import DEFAULT_CHANNEL_DIR, SESSION_ENV, WORK_ID, Store, read_credential_file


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
            body = ("%s stopped after %d failed sessions. Last error: %s\nInspect runs, resolve the error, "
                    "then restart the worker." % (name, failure_count, str(reason)[:500]))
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


def _finite_usd(text):
    """D18-r2: `limit raise` USD, owner and session, today and --persistent: NaN and +/-inf are refused at parse
    time, before any authorization or state change."""
    from . import authority
    try:
        return authority.finite_usd(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error))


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
            return dict(project=args.project, export_through=ps.export(rebuild=args.rebuild))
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


def parser():
    p = argparse.ArgumentParser(description="A continuing digital employee: identity, memory, and work.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--home", default=os.environ.get("SYNTHETICS_HOME", str(Path.home() / ".synthetics" / "default")),
                   help="employee home (default: SYNTHETICS_HOME or ~/.synthetics/default)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("open-chatgpt", help="macOS: request ChatGPT without passing employee environment "
                   "(fully quit any contaminated instance first)")
    steward = sub.add_parser("steward", help="inspect a proposal without approving or running it")
    actions = steward.add_subparsers(dest="steward_command", required=True)
    actions.add_parser("inspect").add_argument("artifact")
    for name in ("init", "reset"):
        actions.add_parser("dry-" + name).add_argument("scope", nargs="+")
    submit = actions.add_parser("dry-submit", allow_abbrev=False)
    submit.add_argument("artifact")
    submit.add_argument("digest")
    submit.add_argument("--all-contributors-listed", action="store_true")
    for name in ("show", "approve", "verify", "revoke"):
        review = actions.add_parser("dry-" + name, allow_abbrev=False)
        review.add_argument("id")
        if name != "show":
            review.add_argument("review_digest")
        if name == "approve":
            review.add_argument("--reviewed-provenance-and-effects", action="store_true")
    from .telegram_cli import add_commands
    from .install import add_commands as add_install_commands
    add_commands(sub)
    add_install_commands(sub)
    from .doctor import add_command as add_doctor_command
    add_doctor_command(sub)
    from .postern import add_parser as add_postern_parser
    add_postern_parser(sub)
    from .pennant import add_parser as add_pennant_parser
    add_pennant_parser(sub)
    from .lantern import add_parser as add_lantern_parser
    add_lantern_parser(sub)
    from .jobs import add_parser as add_jobs_parser
    add_jobs_parser(sub)
    from .companyjoin import add_parser as add_company_parser
    add_company_parser(sub)
    from .upgradecheck import add_parser as add_upgrade_parser
    add_upgrade_parser(sub)
    init = sub.add_parser("init", help="provision one employee and private workspace")
    init.add_argument("--name", required=True)
    init.add_argument("--role", required=True)
    from .file_needs import NEEDS
    init.add_argument("--needs", choices=NEEDS, action="append", default=[],
                      help="declare non-file needs (repeatable); configured Claude requires explicit full")
    init.add_argument("--purpose", default="")
    init.add_argument("--by", help="initial colleague's stable ID (default: --human, else humans.json default_human)")
    init.add_argument("--colleague-name", help="initial colleague's display name (default: their ID)")
    init.add_argument("--human", help="write humans.json naming this human (sender and default_human) for a fresh home")
    init.add_argument("--human-channel", action="append", default=[], dest="human_channels", metavar="PREFIX",
                      help="source prefix of a channel that carries this human's words (repeatable; needs --human)")
    init.add_argument("--profile", help="role profile for this home (writes profile.json; docs/profiles.md); "
                      "default: none")
    init.add_argument("--routines", choices=("default", "none"), default="default",
                      help="default seeds the dream and compact routines (0.2.1 cost defaults); none seeds nothing")

    feed = sub.add_parser("feed", help="deliver a message or other event")
    feed.add_argument("body")
    feed.add_argument("--from", dest="sender", required=True)
    feed.add_argument("--kind", default="message")
    feed.add_argument("--thread")
    feed.add_argument("--reply-to", help="question ID to answer")
    feed.add_argument("--in-reply-to", help="message ID being discussed; does not answer a question")
    feed.add_argument("--source", default="manual")
    feed.add_argument("--external-id", help="source ID, deduplicated on redelivery")
    feed.add_argument("--occurred-at", help="original event time, including UTC offset")
    feed.add_argument("--credential-file", help="channel key file (operator/adapter only); stamps event auth")
    feed.add_argument("--recipient-work-id", help="the receiving employee's work this message concerns (work-<32 hex>)")
    feed.add_argument("--project", help="tag the message for one project; captured when the channel is unbound "
                      "(a binding decides on bound channels)")
    feed.add_argument("--project-by", choices=["feeder", "sender"], default="feeder",
                      help="who set the tag: the feeder (operator/adapter, default) or the peer sender, whose "
                      "write grant on the project is then required")
    ingest = sub.add_parser("ingest", help="read event objects as JSON lines from stdin")
    ingest.add_argument("--credential-file", help="channel key file (operator/adapter only); stamps event auth")
    channel = sub.add_parser("channel", help="authenticated channels: operator provisioning (M22) and the adapter "
                             "contract v1 (M25, docs/channel-contract.md)")
    channel_sub = channel.add_subparsers(dest="channel_command", required=True)
    provision = channel_sub.add_parser("provision", help="generate a channel key file (0600) and register its hash "
                                       "in each --home; never prints the key")
    provision.add_argument("name")
    provision.add_argument("--source-prefix", action="append", required=True, dest="source_prefixes")
    provision.add_argument("--home", action="append", required=True, dest="homes")
    provision.add_argument("--key-dir", default=DEFAULT_CHANNEL_DIR)
    provision.add_argument("--by", default="operator")
    provision.add_argument("--route", action="append", dest="routes", metavar="ADDR",
                           help="recipient address this channel delivers (repeatable); omitted keeps existing routes")
    channel_register = channel_sub.add_parser("register", help="register an existing key file's hash in this home")
    channel_register.add_argument("name")
    channel_register.add_argument("--source-prefix", action="append", required=True, dest="source_prefixes")
    channel_register.add_argument("--key-file", required=True)
    channel_register.add_argument("--by", default="operator")
    channel_register.add_argument("--route", action="append", dest="routes", metavar="ADDR",
                                  help="recipient address this channel delivers (repeatable); omitted keeps routes")
    channel_sub.add_parser("list", help="registered channels (hashes and prefixes only)")
    channel_contract.add_parsers(channel_sub)
    from . import setup as setup_command
    setup_command.add_parser(sub)
    sub.add_parser("status", help="current work, pending questions, and platform limitations")
    sub.add_parser("stop", help="stop the active local worker without discarding work")
    sub.add_parser("outbox", help="read outgoing messages and questions (local delivery)")
    web_parser = sub.add_parser("web", help="Lookout: read-only team page on 127.0.0.1 from shared records (docs/lookout.md)")
    web_parser.add_argument("--root", help="homes root (default: the directory holding --home)")
    web_parser.add_argument("--port", type=int, default=8765)
    web_parser.add_argument("--bind", default="127.0.0.1", help="only 127.0.0.1 is accepted")
    web_parser.add_argument("--desk-port", type=int, help="port of a running answer desk (docs/answer-desk.md); "
                            "adds an \"Answer here\" link to each Needs-you line")
    web_parser.add_argument("--inside", action="store_true",
                            help="also serve the Inside view (what each employee has learned) at a token URL; "
                                 "it reads each home's memories read-only (docs/lookout.md \"Inside\")")
    web_parser.add_argument("--inside-url-file",
                            help="with --inside: where to write the Inside URL, mode 0600 (default ROOT/lookout-inside-url)")
    desk_parser = sub.add_parser("answer-desk", help="#25: local page where the human answers tracked questions "
                                 "(docs/answer-desk.md); the human's own operation, refused in sessions")
    desk_sub = desk_parser.add_subparsers(dest="desk_command", required=True)
    for name, text in (("pair", "print a one-time code (5 min, 5 tries) to pair a browser"),
                       ("serve", "serve the desk on 127.0.0.1"),
                       ("logout-all", "forget every paired browser and any pending code")):
        cmd = desk_sub.add_parser(name, help=text)
        cmd.add_argument("--root", help="homes root (default: the directory holding --home)")
        if name == "pair":
            cmd.add_argument("--human", help="exact default_human to pair (required for mixed homes)")
        if name == "serve":
            cmd.add_argument("--key-file", required=True, help="the lookout-desk channel key (0600)")
            cmd.add_argument("--port", type=int, default=8766)
    from . import floor as floor_cli
    floor_cli.add_parsers(sub)  # MTG F1
    docket_parser = sub.add_parser("docket", help="read-only: this home's open questions to a person, oldest first")
    docket_parser.add_argument("--person", help="person ID, name or alias (default: humans.json default_human)")
    docket_parser.add_argument("--format", choices=["text", "json"], default="text")
    sub.add_parser("system-prompt", help="read-only: print the system prompt a new session of this home gets "
                   "(shipped prompt + role profile if profile.json is set + host rules + Byline block if "
                   "attribution.json is set)")
    sub.add_parser("inbox", help="read events awaiting attention")
    prof = sub.add_parser("profile", help="role defaults: the owner-chosen shipped profile (profile.json) a session "
                          "of this home starts with (docs/profiles.md)")
    profs = prof.add_subparsers(dest="profile_command", required=True)
    profs.add_parser("show", help="read-only: the home's profile (name, version, sha256) and the shipped profiles")
    pset = profs.add_parser("set", help="owner-only: write <home>/profile.json naming a shipped profile")
    pset.add_argument("name")
    profs.add_parser("clear", help="owner-only: remove <home>/profile.json (no role defaults)")
    app = sub.add_parser("appearance", help="public meeting avatar appearance (docs/appearance.md)")
    apps = app.add_subparsers(dest="appearance_command", required=True)
    apps.add_parser("show", help="read-only: show the effective appearance and any invalid-file warning")
    aset = apps.add_parser("set", help="owner-only: save the public avatar style, portrait preset or accent")
    aset.add_argument("--style", choices=("human", "robot"), help="illustrated human or legacy robot")
    aset.add_argument("--preset", choices=("portrait-01", "portrait-02", "portrait-03"),
                      help="illustrated human preset (selects human style when --style is omitted)")
    aset.add_argument("--accent", help="six-digit #RRGGBB color (quote the # in a shell)")
    apps.add_parser("reset", help="owner-only: remove the override and restore the permanent identity's default")
    byl = sub.add_parser("byline", help="#15 Byline: owner-set attribution (attribution.json) on outbound artifacts "
                         "(docs/byline.md)")
    byls = byl.add_subparsers(dest="byline_command", required=True)
    byls.add_parser("show", help="read-only: the home's attribution config and whether it is valid")
    bset = byls.add_parser("set", help="owner-only: validate and write <home>/attribution.json")
    bset.add_argument("--file", required=True, help="JSON file with {v, line?, trailer?, scopes: {repos, channels}}")
    byls.add_parser("clear", help="owner-only: remove <home>/attribution.json (back to no attribution)")
    btr = byls.add_parser("trailer", help="read-only: print the commit trailer for a handoff (empty if unconfigured)")
    btr.add_argument("--repo", help="print it only if a remote of this repo is in scope")
    bhook = byls.add_parser("hook", help="prepare-commit-msg hook for a repo the employee commits in itself")
    bhooks = bhook.add_subparsers(dest="hook_command", required=True)
    bhi = bhooks.add_parser("install", help="owner, or a session for a repo inside its own home")
    bhi.add_argument("--repo", required=True)
    csg = sub.add_parser("countersign", help="#181 Countersign: owner-written standing grants (countersign.json) "
                         "that approve test clicks (loopback fixture, the-internet.herokuapp.com) without a question "
                         "(docs/countersign.md)")
    csgs = csg.add_subparsers(dest="countersign_command", required=True)
    cgr = csgs.add_parser("grants", help="standing grants")
    cgrs = cgr.add_subparsers(dest="grants_command", required=True)
    cgrs.add_parser("show", help="read-only: whether countersign.json is valid, each grant and its uses so far")
    cgset = cgrs.add_parser("set", help="owner-only: validate and write <home>/countersign.json (0600)")
    cgset.add_argument("--file", required=True, help='JSON file {"grants": [{id, kind, host, names, until, '
                       'max_uses}]}; host loopback or the-internet.herokuapp.com, until at most 7 days ahead')
    cgrs.add_parser("clear", help="owner-only: remove <home>/countersign.json (every click asks again)")
    apol = sub.add_parser("act-policy", help="act policy: clicks and app acts need no question by default; pay is "
                          "refused, sign-in/password asks (act-policy.json, docs/act-policy.md)")
    apols = apol.add_subparsers(dest="act_policy_command", required=True)
    apols.add_parser("show", help="read-only: the effective policy and whether act-policy.json is valid")
    apm = apols.add_parser("mode", help="owner-only: auto (no question unless a stop matches) or ask (every act asks)")
    apm.add_argument("mode", choices=("auto", "ask"))
    aps = apols.add_parser("stop", help="owner-only: set one stop to refuse, ask or off")
    aps.add_argument("name", choices=("pay", "credentials", "send", "destructive"))
    aps.add_argument("action", choices=("refuse", "ask", "off"))
    aph = apols.add_parser("hosts", help="owner-only: sites where every click is refused")
    aph.add_argument("hosts_command", choices=("add", "remove"))
    aph.add_argument("host", help="an exact host, e.g. intranet.example.com")
    send = sub.add_parser("send", help="queue an outgoing message for a configured delivery adapter")
    send.add_argument("to")
    send.add_argument("body")
    send.add_argument("--key", required=True, help="stable key for retry reconciliation")
    send.add_argument("--thread")
    send.add_argument("--in-reply-to")
    send.add_argument("--work-id", help="your own work this message belongs to")
    send.add_argument("--also-work", action="append", dest="work_ids", metavar="WORK",
                      help="with --question: another of your works this question also blocks (repeatable)")
    send.add_argument("--recipient-work-id", help="the recipient's work this message concerns (work-<32 hex>)")
    send.add_argument("--question", action="store_true", help="record a question awaiting an answer")
    send.add_argument("--project", help="tag for one project you hold a write grant on; your body is captured there")
    send.add_argument("--level", choices=("urgent", "normal", "background"),
                      help="message level (#170; default normal): background does not wake the recipient")
    routed = sub.add_parser("question-routed",
                            help="adapter/operator: record the identity a question was routed to (not available to models)")
    routed.add_argument("id", help="question ID in this employee's store")
    routed.add_argument("--to-id", required=True, help="authenticated recipient identity")
    routed.add_argument("--by", required=True, help="adapter or operator recording the route")
    thread = sub.add_parser("thread", help="read both sides of a durable conversation")
    thread.add_argument("id")
    thread.add_argument("--limit", type=int, default=50)
    thread.add_argument("--before", type=int, help="cursor returned by an earlier page")
    handoff = sub.add_parser("handoff-codex", help="import an explicit saved chat as historical context, without replaying messages")
    handoff.add_argument("id", help="exact Codex conversation ID")
    handoff.add_argument("--snapshot", required=True, help="private JSON snapshot path (parent must exist)")
    handoff.add_argument("--thread", help="local conversation ID (default: codex:<id>)")
    handoff.add_argument("--human", help="local human colleague ID (default: humans.json default_human)")
    handoff.add_argument("--codex", default="codex", help="Codex executable")
    history = sub.add_parser("history", help="search received events, including already handled messages")
    history.add_argument("query", nargs="?", default="")
    history.add_argument("--thread")
    history.add_argument("--limit", type=int, default=50)
    event = sub.add_parser("event", help="read the original source of a remembered event")
    event.add_argument("id")
    usage = sub.add_parser("usage", help="per-UTC-day session cost (unknown costs counted separately)")
    usage.add_argument("--all-homes", action="store_true", help="owner: compare employees on this root (7 UTC days vs previous 7)")
    usage.add_argument("--weekly", action="store_true", help="owner: local weekly estimate for this home")
    usage.add_argument("--preview", type=Path, help="with --weekly: try a policy file without installing")
    usage.add_argument("--install-weekly", type=Path, help="owner: install a weekly estimate policy")
    usage.add_argument("--enable-notices", action="store_true", help="with --install-weekly: warn the owner")
    usage.add_argument("--enable-pacing", action="store_true", help="with --enable-notices: pace optional work")
    usage.add_argument("--clear-weekly", action="store_true", help="owner: remove the weekly policy")
    usage.add_argument("--days", type=int, default=7)
    limit = sub.add_parser("limit", help="operator override for the worker's daily soft limit")
    limit_sub = limit.add_subparsers(dest="limit_command", required=True)
    limit_raise = limit_sub.add_parser("raise", help="set today's (or --date's) UTC soft limit; 0 disables it for that day")
    limit_raise.add_argument("usd", type=_finite_usd)
    limit_raise.add_argument("--date", help="UTC day YYYY-MM-DD (default today)")
    limit_raise.add_argument("--by", help="display label (owner default operator; a session must name itself)")
    limit_raise.add_argument("--persistent", action="store_true",
                             help="change the worker's persistent daily_limit (a runtime request applied at idle) "
                                  "instead of today's override")
    limit_raise.add_argument("--reason", help="reason recorded with a --persistent request")
    limit_raise.add_argument("--key", help="idempotency key for a --persistent request")
    limit_resume = limit_sub.add_parser("resume", help="clear a recent-failures pause after inspecting the runs; also tries a provider (quota) pause now")
    limit_resume.add_argument("--by", help="display label (owner default operator; a session must name itself)")
    sub.add_parser("backfill-cost", help="recover cost of failed runs from retained Claude output (idempotent)")
    runs = sub.add_parser("runs", help="read recent work-session outcomes")
    runs.add_argument("--limit", type=int, default=10)
    clear = sub.add_parser("zoom-clear", help="operator only: release a settled Zoom dispatch guard")
    clear.add_argument("attempt")
    audit = sub.add_parser("audit", help="inspect recorded changes")
    audit.add_argument("--limit", type=int, default=30)

    entity = sub.add_parser("entity", help="introduce or update a colleague, project, or concept")
    entity.add_argument("id")
    entity.add_argument("--name", required=True)
    entity.add_argument("--kind", choices=["person", "project", "concept", "organization", "system"], required=True)
    entity.add_argument("--description", default="")
    access = sub.add_parser("access", help="provision or inspect intended filesystem access")
    access_sub = access.add_subparsers(dest="access_command", required=True)
    access_sub.add_parser("list")
    grant = access_sub.add_parser("grant")
    grant.add_argument("path")
    grant.add_argument("--mode", choices=["read", "write"], required=True)
    grant.add_argument("--purpose", required=True)
    grant.add_argument("--by", help="default: humans.json default_human")
    revoke = access_sub.add_parser("revoke")
    revoke.add_argument("id")
    revoke.add_argument("--by", help="default: humans.json default_human")
    entities = sub.add_parser("entities", help="find known people and other entities")
    entities.add_argument("query", nargs="?", default="")
    remember = sub.add_parser("remember", help="record a fact, belief, preference, or procedure")
    remember.add_argument("subject")
    remember.add_argument("predicate")
    remember.add_argument("value")
    remember.add_argument("--kind", choices=["fact", "belief", "preference", "procedure"], default="fact")
    remember.add_argument("--source", required=True)
    remember.add_argument("--replaces")
    recall = sub.add_parser("recall", help="search memory across projects")
    recall.add_argument("query", nargs="?", default="")
    recall.add_argument("--subject")
    recall.add_argument("--history", action="store_true")
    recall.add_argument("--match", choices=("any", "all"), default="any")

    work = sub.add_parser("work", help="assign or inspect ongoing work")
    ws = work.add_subparsers(dest="work_command", required=True)
    add = ws.add_parser("add")
    add.add_argument("title")
    add.add_argument("--description", default="")
    add.add_argument("--priority", type=int, default=0)
    add.add_argument("--key")
    ws.add_parser("list")
    get = ws.add_parser("get")
    get.add_argument("id")
    update = ws.add_parser("update")
    update.add_argument("id")
    update.add_argument("--status", choices=["ready", "waiting", "done", "cancelled"])
    update.add_argument("--note")
    update.add_argument("--waiting-for")
    update.add_argument("--wake-at")
    update.add_argument("--priority", type=int)
    update.add_argument("--evidence", action="append", nargs=2, metavar=("LEVEL", "REF"),
                        help="completion evidence (repeatable): level attempted|observed|verified and an event, run, "
                             "question, message, memory or work ID, a file path, or a receipt:/https: reference")
    update.add_argument("--cancel-reason", help="required with --status cancelled")
    update.add_argument("--override", metavar="REASON",
                        help="operator only: close without citable evidence; recorded as level operator-override")
    rt = sub.add_parser("runtime", help="inspect or request changes to persisted worker settings (M19)")
    rts = rt.add_subparsers(dest="runtime_command", required=True)
    rts.add_parser("show")
    rreq = rts.add_parser("request", help="operator or manager only: queue a restart of this home's worker")
    rreq.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                      help="claude, model, budget, timeout, poll, retry, daily_limit, limit_notify (none clears), "
                           "limit_allow (comma-separated), stuck_flag_hours (operator/delegated only, #157), "
                           "context_budget (JSON {mode, R, total, caps}; operator/delegated only, #164)")
    rreq.add_argument("--reason", required=True)
    rreq.add_argument("--by", required=True, help="who is asking; recorded and notified of the outcome")
    rreq.add_argument("--key")
    wake = sub.add_parser("wake", help="request attention without creating an assignment")
    wake.add_argument("reason")
    remind = sub.add_parser("remind", help="schedule a future event (time needs UTC offset)")
    remind.add_argument("at")
    remind.add_argument("reason")
    remind.add_argument("--work-id")
    remind.add_argument("--key", required=True)

    from .rostercli import add_parser as add_roster_parser
    add_roster_parser(sub)
    from .authority import add_parser as add_authority_parser
    add_authority_parser(sub)
    rtn = sub.add_parser("routine", help="RTN routines (docs/routines.md): seed, cadence, restore and teardown are "
                         "owner-only; list reads this home")
    rts_ = rtn.add_subparsers(dest="routine_command", required=True)
    rseed = rts_.add_parser("seed", help="idempotent: create missing routine works, never touch existing ones")
    rseed.add_argument("--kinds", required=True, help="comma-separated: hourly-check, team-review, dream")
    rseed.add_argument("--every", action="append", default=[], metavar="KIND=MIN",
                       help="cadence in minutes (default 60, minimum 5)")
    rseed.add_argument("--dream-at", help="dream time HH:MM UTC (default 01:30)")
    rseed.add_argument("--first", action="append", default=[], metavar="KIND=WHEN",
                       help="first wake for a newly created kind only: ISO-8601Z or +MIN, from now+1 min to now+every")
    rcad = rts_.add_parser("cadence", help="change one routine's every_minutes (from the next re-arm)")
    rcad.add_argument("kind")
    rcad.add_argument("minutes", type=int)
    ridle = rts_.add_parser("idle-skip", help="owner switch: let an hourly review skip a due time when nothing "
                            "changed since its last review (a full review still runs every --full-every due times)")
    ridle.add_argument("kind", help="hourly-check or team-review")
    ridle.add_argument("state", choices=("on", "off"))
    ridle.add_argument("--full-every", type=int, default=None, help="run a full review at least every N due times "
                       "(default 4; 1 = never skip)")
    rres = rts_.add_parser("restore", help="clear a quarantine (failures stay) or reopen a closed routine")
    rres.add_argument("kind")
    rtd = rts_.add_parser("teardown", help="cancel routines before `worker remove` (no routine_closed flag after)")
    rtd.add_argument("kinds", nargs="*")
    rtd.add_argument("--all", action="store_true")
    rtd.add_argument("--reason", default="routine teardown")
    rts_.add_parser("list", help="routines, their flags and the manager route")
    rver = rts_.add_parser("verify", help="Ledgerline (i17 E3): check a dream run's covered_through against its "
                           "since= pages and event_get chunks; read-only")
    rver.add_argument("run")
    rver.add_argument("--spill-bytes", type=int, default=None,
                      help="predicted client display threshold in bytes (default 32000, F2 max_bytes)")
    rprune = sub.add_parser("prune-runs", help="E4 (docs/ledgerline.md): delete old runs/ files (never pinned, "
                                               "running or the newest 50); a session: its own home only, audited")
    rprune.add_argument("--dry-run", action="store_true", help="list what would go; delete and audit nothing")
    rprune.add_argument("--keep-days", type=float, default=None, help="owner only; default runtime.json runs_keep_days or 30")
    rprune.add_argument("--max-mb", type=float, default=None, help="owner only; default runtime.json runs_max_mb or 200")
    exp = sub.add_parser("export", help="Ledgerline (i17 E2): read-only JSON-lines export, allow-listed, no bodies")
    exps = exp.add_subparsers(dest="export_command", required=True)
    expr = exps.add_parser("runs", help="runs, their MCP receipts (E1 facts) and, with --audit, audit rows")
    which = expr.add_mutually_exclusive_group()
    which.add_argument("--run")
    which.add_argument("--since", help="runs started at or after this ISO timestamp")
    expr.add_argument("--audit", action="store_true", help="also export audit rows (allow-listed fields + data_sha256)")
    expr.add_argument("--out", help="write to this file (0600) instead of stdout")
    homep = sub.add_parser("home", help="Satchel (docs/satchel.md): extract this home into one archive with secrets "
                                        "masked, or verify an archive; operator only")
    homes_ = homep.add_subparsers(dest="home_command", required=True)
    hext = homes_.add_parser("extract", help="write satchel-<id>-<stamp>.tar into --out (read-only on the home)")
    hext.add_argument("--out", required=True, help="existing directory for the finished archive")
    hext.add_argument("--timeout", type=float, default=None, help="snapshot timeout in seconds (default 600)")
    hext.add_argument("--move", action="store_true",
                      help="deliberate migration: refuse while the worker/adapters run, then seal this home")
    hver = homes_.add_parser("verify", help="check an archive: sums, database, row counts, run chains, masks")
    hver.add_argument("archive")
    hrec = homes_.add_parser("recreate", help="recreate the archived employee into the empty home --home; never "
                                              "starts, installs or re-grants anything (see REPROVISION.md)")
    hrec.add_argument("archive")
    hrec.add_argument("--into", required=True, help="the new, empty home directory (not --home, so a forgotten "
                                                    "flag cannot fall back to the default home)")
    hrec.add_argument("--map", action="append", default=[], metavar="OLD=NEW",
                      help="rewrite a path prefix in the re-provision commands (repeatable)")
    hrec_kind = hrec.add_mutually_exclusive_group(required=True)
    hrec_kind.add_argument("--from-move", action="store_true", help="the archive came from `home extract --move`")
    hrec_kind.add_argument("--source-lost", action="store_true",
                           help="restore a backup archive because the source home is lost (needs --attest)")
    hrec.add_argument("--attest", help="why the source is lost; written to the new home's audit log")
    homes_.add_parser("held", help="list outbox messages held after a backup restore")
    hrel = homes_.add_parser("release", help="release a held message so adapters may deliver it")
    hrel.add_argument("id")
    hrel.add_argument("--by", help="default: humans.json default_human")
    hdrop = homes_.add_parser("drop", help="never send this message (held, or not held and delivered nowhere; #140): recorded failed")
    hdrop.add_argument("id")
    hdrop.add_argument("--reason", required=True)
    hdrop.add_argument("--by", help="default: humans.json default_human")
    hcap = homes_.add_parser("release-captures", help="release project captures held after a backup restore")
    hcap.add_argument("--by", help="default: humans.json default_human")
    proj = sub.add_parser("project", help="project memory (M21): bindings, capture, grants, redaction, export")
    ps = proj.add_subparsers(dest="project_command", required=True)
    pbind = ps.add_parser("bind", help="capture a thread/source into project P from now on (allowed in a session; "
                                       "audited; no back-dating)")
    pbind.add_argument("project")
    pbind.add_argument("--thread")
    pbind.add_argument("--source-prefix", dest="source_prefixes", action="append", default=[],
                       help="repeatable; an event matches if its source starts with any prefix")
    pbind.add_argument("--by", required=True)
    pbind.add_argument("--reason", required=True)
    punbind = ps.add_parser("unbind", help="end a binding (prospective; audited)")
    punbind.add_argument("binding")
    punbind.add_argument("--by", required=True)
    punbind.add_argument("--reason", required=True)
    pbindings = ps.add_parser("bindings", help="list this home's bindings")
    pbindings.add_argument("--all", action="store_true", help="include ended bindings")
    pdrain = ps.add_parser("capture-drain", help="retry pending captures from this home's outbox")
    pdrain.add_argument("--limit", type=int, default=50)
    ps.add_parser("mirror-drain", help="owner only, company mode: drain the host mirror now, then drop the reader "
                                       "markers of retired or removed employees (storage P4a)")
    from .projects import GRANT_MODES
    pgrant = ps.add_parser("grant", help="owner, or a session holding project.grant (docs/authority.md): grant an employee " + ", ".join(GRANT_MODES)
                           + " on project P")
    pgrant.add_argument("project")
    pgrant.add_argument("employee")
    pgrant.add_argument("--mode", choices=list(GRANT_MODES), required=True)
    pgrant.add_argument("--by", required=True)
    pgrants = ps.add_parser("grants", help="list a project's grants")
    pgrants.add_argument("project")
    predact = ps.add_parser("redact", help="owner, or a session holding project.redact: remove a source entry's bytes or a Board post's text "
                             "(hash tombstone kept; copies already fed into homes are not removed)")
    predact.add_argument("project")
    predact.add_argument("entry")
    predact.add_argument("--reason", required=True)
    predact.add_argument("--by", required=True)
    pexport = ps.add_parser("export", help="bring log.jsonl up to date (--rebuild rewrites it)")
    pexport.add_argument("project")
    pexport.add_argument("--rebuild", action="store_true")
    pview = ps.add_parser("view", help="print the generated read-only Markdown view (needs read access in a "
                                       "session); --write regenerates <project dir>/view.md")
    pview.add_argument("project")
    pview.add_argument("--as-of", dest="as_of", type=int, help="render the log as of seq N")
    pview.add_argument("--out", help="write the view to this file instead of stdout")
    pview.add_argument("--write", action="store_true", help="regenerate view.md at head")
    ppush = ps.add_parser("push", help="owner only (storage P5a): carry this host's project log to the company "
                                       "server. --out FILE writes the bundle; the owner then runs `relay project "
                                       "import TENANT P FILE --by NAME`; --confirm FILE checks the server and renames "
                                       "the local log aside. The company log (roster company push) goes last")
    ppush.add_argument("project", nargs="?")
    ppush.add_argument("--out", metavar="FILE", help="step 1: write the bundle (0600, new file, outside any git tree)")
    ppush.add_argument("--confirm", metavar="FILE", help="step 3, in company mode: check heads and fold, rename the "
                                                         "local log to memory.sqlite3.pushed-<head>-<utc>")
    ppush.add_argument("--all", action="store_true", help="step 1 for every project with entries: --out names a new "
                                                          "directory, one P.bundle per project")
    ppull = ps.add_parser("pull", help="owner only (storage P5b): load project P from a bundle (the relay's `project "
                                       "export TENANT P --out FILE`) into an empty local log; every home on the root "
                                       "must be out of company mode")
    ppull.add_argument("project")
    ppull.add_argument("--from", dest="from_file", metavar="FILE", required=True)
    pimport = ps.add_parser("import", help="operator only: load a log.jsonl into an empty project store")
    pimport.add_argument("project")
    pimport.add_argument("jsonl")

    for name, help_text in [("run", "work for a bounded number of sessions"),
                            ("serve", "stay available; act on events, work, and follow-ups")]:
        runner = sub.add_parser(name, help=help_text)
        runner.add_argument("--brain-config", metavar="CONFIG_JSON",
                            help="owner-provisioned executor and model connection JSON; pins selection for this worker")
        runner.add_argument("--brain", choices=["claude", "codex"], default="claude", help="reasoning executor")
        runner.add_argument("--claude", default="claude", help="Claude executable")
        runner.add_argument("--codex", default="codex", help="Codex executable")
        runner.add_argument("--model", help="executor model (default: Claude Opus, or Codex CLI default)")
        runner.add_argument("--timeout", type=float, default=300,
                            help="idle seconds (default 300); streaming hard cap 4x, non-stream fixed limit")
        runner.add_argument("--budget", type=float, default=100.0,
                            help="Claude API-equivalent USD session cap, not a subscription charge; "
                                 "Codex has no dollar-cap capability")
        if name == "run":
            runner.add_argument("--turns", type=int, default=1)
        else:
            runner.add_argument("--poll", type=float, default=3)
            runner.add_argument("--retry", type=float, default=60)
            runner.add_argument("--daily-limit", type=float, default=75.0,
                                help="soft USD limit per UTC day checked before each session; 0 disables")
            runner.add_argument("--limit-notify", help="recipient of one pause notice per day")
            runner.add_argument("--limit-allow", action="append", default=[],
                                help="sender whose authenticated Telegram messages are admitted during a daily-limit pause")
            runner.add_argument("--runtime-config", metavar="HOME/runtime.json",
                                help="M19: read persisted settings from HOME/runtime.json (then runtime.last-good.json); "
                                     "the other options become the baseline")
            runner.add_argument("--allow-model", action="append", default=[],
                                help="model a runtime request may select (repeatable; default: the baseline --model)")
            runner.add_argument("--allow-claude", action="append", default=[],
                                help="claude executable a runtime request may select, compared by realpath "
                                     "(repeatable; default: the baseline --claude)")
            runner.add_argument("--allow-codex", action="append", default=[],
                                help="owner-provisioned Codex executable paths runtime requests may select "
                                     "(default for a Codex worker: its --codex executable)")
            runner.add_argument("--restart-mode", choices=["kickstart", "exit"], default="kickstart",
                                help="how a runtime request restarts the job: launchctl kickstart -k, or exit 75 "
                                     "for KeepAlive{SuccessfulExit:false} to relaunch")
    return p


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
        if args.command == "telegram":
            from .telegram_cli import handle
            output(handle(args, home))
            return 0
        if args.command == "setup":
            # Distribution D2: an owner command; each step is a child `synthetics` process without session env.
            _refuse_in_session("setup")
            from . import setup as setup_command
            return setup_command.cli(args, home)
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
