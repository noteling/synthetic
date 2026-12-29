"""`synthetics doctor`: a read-only health check of one employee home (M25 §6).

doctor never writes: it opens state.sqlite3 read-only through sqlro.connect_ro (Store() would create
tables, migrate and chmod; on older SQLite a cold WAL file is reopened rw with query_only; a WAL reader may still create SQLite's empty -shm/-wal side files), reads runtime.json with runtime._read (runtime.load seeds files), and only asks launchctl to print.
Only --ready and --executor-probe run processes (readiness.py): the executor's --version/--help and the worker's
interpreter importing synthetics; never a model call.
Exit status: 0 with no errors, 1 otherwise. Findings are {level: error|warning|info, code, detail}.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import access_card, capture, install, needs, readiness, runtime
from .sqlro import connect_ro
from .engine import FAILURE_WINDOW, failure_streak, read_limit_override, worker_status

# --compare-legacy takes the pre-M25 behaviour as data (C7: product code names no human or provider prefix):
#   {"senders": [...], "channel_prefixes": [...], "secretary_prefixes": [...], "bypass_sources": [...]}
# reproducing base capture.LEGACY_HUMANS and engine.LIMIT_BYPASS_SOURCES. Bypass also needed auth and
# limit_allow since M22. The P2 operator kit stages this host's file.
COMPARE_EVENTS = 200
LEGACY_KEYS = ("senders", "channel_prefixes", "secretary_prefixes", "bypass_sources")


RELAY_SOURCE = "relay:"  # synthetics-relay inbound source prefix (P0-r3.1 §3: relay:<tenant>)


def load_legacy(path):
    data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("%s must be a JSON object" % path)
    out = {}
    for key in LEGACY_KEYS:
        value = data.get(key, [])
        if not isinstance(value, list) or not all(isinstance(x, str) and x for x in value):
            raise ValueError("%s: %s must be a list of non-empty strings" % (path, key))
        out[key] = value
    return out


def legacy_role(event, legacy):
    if (event.get("source") or "").startswith(tuple(legacy["secretary_prefixes"])):
        return "secretary"
    if event.get("sender") in legacy["senders"]:
        return "human"
    return "other"


def legacy_bypass(event, legacy, limit_allow):
    return bool(str(event.get("source", "")).startswith(tuple(legacy["bypass_sources"]))
                and event.get("sender") in set(limit_allow or ())
                and event.get("auth"))


def probe_events(legacy, cfg, limit_allow):
    """Deterministic probes covering every legacy and configured branch, so an empty home still compares."""
    ops = cfg.get("operators") or {}
    senders = sorted(set(legacy["senders"]) | set(limit_allow or ()) | set(cfg["senders"])
                     | set(ops.get("senders", ()))) + ["probe-other-sender"]
    prefixes = (set(legacy["channel_prefixes"]) | set(legacy["secretary_prefixes"]) | set(legacy["bypass_sources"])
                | set(cfg["channel_prefixes"]) | set(cfg["secretary_prefixes"]) | set(ops.get("source_prefixes", ()))
                | set((cfg.get("limit_bypass") or {}).get("channel_prefixes", ())))
    sources = sorted(p + "probe" for p in prefixes) + ["probe-other-source"]
    out = []
    for sender in senders:
        for source in sources:
            for auth in (None, {"channel": "probe"}):
                out.append({"id": "probe:%s:%s:%s" % (sender, source, "auth" if auth else "noauth"),
                            "sender": sender, "source": source, "auth": auth})
    return out


def compare_legacy(legacy, cfg, limit_allow, events):
    """Return (diffs, unauthenticated, operator) comparing legacy constants with this humans.json.

    Intended M25 changes are not diffs: C1 maps operator sources/senders to secretary (even when the sender
    label claims a human), and C3 keeps today's rule that an unauthenticated forward never bypasses a limit.
    """
    diffs, unauth, operator = [], [], []
    for event in events:
        old_role, new_role = legacy_role(event, legacy), capture.role_of(event, "in", cfg)
        old_bypass = legacy_bypass(event, legacy, limit_allow)
        new_bypass = capture.may_bypass_limit(event, cfg, limit_allow)
        if old_role != new_role:
            if new_role == "secretary" and capture.is_operator(event, cfg):
                operator.append({"event": event["id"], "legacy": old_role})
            else:
                diffs.append({"event": event["id"], "field": "role", "legacy": old_role, "config": new_role})
        if old_bypass != new_bypass:
            diffs.append({"event": event["id"], "field": "limit_bypass", "legacy": old_bypass, "config": new_bypass})
        if (not event.get("auth") and str(event.get("source", "")).startswith(tuple(legacy["bypass_sources"]))
                and event.get("sender") in set(limit_allow or ())):
            unauth.append(event["id"])
    return diffs, unauth, operator


def _connect_ro(path):
    db = connect_ro(path)  # backlog 40: also opens a cold WAL database on older SQLite builds
    db.row_factory = sqlite3.Row
    return db


def _compaction_state(db):
    """#164 P3: the compaction meta row, read-only (None when the home has none)."""
    from . import compaction
    try:
        row = db.execute("SELECT v FROM capture_meta WHERE k=?", (compaction.STATE_KEY,)).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    try:
        state = json.loads(row[0])
    except ValueError:
        return None
    return state if isinstance(state, dict) else None


def _context_budget_latest(db):
    """#164 P2 D7: the meta row the store keeps; homes without it scan only the newest 50 runs."""
    try:
        row = db.execute("SELECT v FROM capture_meta WHERE k='context_budget_latest'").fetchone()
    except sqlite3.Error:
        row = None
    if row is not None:
        try:
            latest = json.loads(row[0])
        except ValueError:
            latest = None
        if isinstance(latest, dict) and isinstance(latest.get("record"), dict):
            return latest
    for row in db.execute("SELECT data FROM runs ORDER BY rowid DESC LIMIT 50"):
        run = json.loads(row[0])
        if isinstance(run.get("context_budget"), dict):
            return dict(run=run["id"], at=run.get("started_at"), record=run["context_budget"])
    return None


def _claims_via(db):
    """Claim C2: the claims coordinator the relay client last named (requestclaims.VIA_KEY), read-only; None if unset."""
    from . import requestclaims
    try:
        row = db.execute("SELECT v FROM capture_meta WHERE k=?", (requestclaims.VIA_KEY,)).fetchone()
    except sqlite3.OperationalError:
        return None
    try:
        value = json.loads(row[0]).get("employee") if row is not None else None
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) else None


def _all(db, table):
    try:
        return [json.loads(r["data"]) for r in db.execute("SELECT data FROM %s ORDER BY rowid" % table)]
    except sqlite3.OperationalError:
        return []


def _launchd_pid(label, runner=subprocess.run):
    result = runner(["launchctl", "print", "gui/%d/%s" % (os.getuid(), label)],
                    capture_output=True, text=True, timeout=10)
    if result.returncode != 0:
        return False, None
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith("pid = "):
            value = line.split("=", 1)[1].strip()
            return True, int(value) if value.isdigit() else None
    return True, None


def _hours(value):
    """24.0 -> "24", 1.5 -> "1.5" (#157 wording)."""
    return ("%g" % float(value))


def _parse_time(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def relay_cross_check(home, identity_id, channels, relay_file, relay_channel="fieldpost", remote_channel="relay"):
    """M27 (ii): compare one channel record's routes with the relay's route file.

    A channel route the relay cannot carry leaves messages pending with no signal to the sender
    (question-7ca95827, 11-18); a relay route the channel record lacks makes the relay's
    delivery_record fail not_routed.

    Relay R5 (#194): each pair is carried by exactly one channel. Same-host pairs stay with the local
    channel (`relay_channel`, Fieldpost), remote pairs go to `remote_channel` (relay-client). Delivery state
    is kept per channel, so an address both records route can be delivered twice. Returns (summary, findings)."""
    data = json.loads(Path(relay_file).expanduser().read_text(encoding="utf-8"))
    aliases = data.get("aliases") or {}
    home_text = str(Path(home).resolve())
    outgoing = {r.get("recipient_id") for r in data.get("routes") or []
                if r.get("sender_id") == identity_id
                or (r.get("sender_home") and str(Path(r["sender_home"]).expanduser().resolve()) == home_text)}
    findings = []
    channel = next((c for c in channels if c.get("id") == relay_channel), None)
    remote = next((c for c in channels if c.get("id") == remote_channel), None) if remote_channel != relay_channel \
        else None
    remote_routes = list(remote.get("routes") or []) if remote is not None else []
    remote_targets = {aliases.get(route, route) for route in remote_routes} - {identity_id}

    def remote_is_local(targets):
        if targets:
            findings.append(("warning", "remote_route_is_local",
                             "Channel %s routes %s, but the relay file carries this home to them on this host; "
                             "same-host pairs stay with %s." % (remote_channel, ", ".join(targets), relay_channel)))

    if channel is None:
        findings.append(("info", "relay_channel_unregistered", "No channel record %s in this home." % relay_channel))
        local_on_remote = sorted(t for t in remote_targets if t in outgoing)  # Vesper n2 (PR #195)
        remote_is_local(local_on_remote)
        return {"channel": relay_channel, "relay_recipients": sorted(outgoing),
                "remote_channel": remote_channel if remote is not None else None,
                "remote_routes": remote_routes, "remote_route_is_local": local_on_remote}, findings
    routes = list(channel.get("routes") or [])
    resolved = {route: aliases.get(route, route) for route in routes}
    covered = set(resolved.values())
    both = covered & remote_targets
    # Claims match message["to"] literally (Store.routed_by), so only an address both records list is
    # delivered twice; an alias on one and the canonical ID on the other is a mis-split (Vesper l1, PR #195).
    literal = {aliases.get(a, a) for a in set(routes) & set(remote_routes)}
    double = sorted(t for t in both if t in outgoing and t in literal)
    on_both = sorted(t for t in both if t not in outgoing)
    local_on_remote = sorted(t for t in remote_targets if t in outgoing and t not in double)
    missing = sorted(r for r, target in resolved.items()
                     if target != identity_id and target not in outgoing and target not in remote_targets)
    unrouted = sorted(t for t in outgoing if t not in covered and t not in remote_targets)
    if missing:
        findings.append(("warning", "route_without_relay",
                         "%s routes %s but the relay has no route from this home to them; messages stay pending."
                         % (relay_channel, ", ".join(missing))))
    if unrouted:
        findings.append(("warning", "relay_without_channel_route",
                         "The relay carries this home to %s but channel %s does not route them (not_routed)."
                         % (", ".join(unrouted), relay_channel)))
    if double:
        findings.append(("error", "route_double_carried",
                         "Channels %s and %s both route %s and the relay file carries this home to them; "
                         "each message would be delivered twice. Keep same-host pairs on %s only."
                         % (relay_channel, remote_channel, ", ".join(double), relay_channel)))
    if on_both:
        findings.append(("warning", "route_on_both_channels",
                         "Channels %s and %s both route %s; only %s carries them today, but a route added to "
                         "the relay file would deliver twice. Remove them from %s."
                         % (relay_channel, remote_channel, ", ".join(on_both), remote_channel, relay_channel)))
    remote_is_local(local_on_remote)
    return {"channel": relay_channel, "routes": routes, "relay_recipients": sorted(outgoing),
            "route_without_relay": missing, "relay_without_channel_route": unrouted,
            "remote_channel": remote_channel if remote is not None else None, "remote_routes": remote_routes,
            "double_carried": double, "on_both_channels": on_both, "remote_route_is_local": local_on_remote}, findings


def diagnose(home, label=None, compare=None, key_files=(), launchd=_launchd_pid, now=None, collector_plists=(),
             collector_dirs=(), relay_routes=None, relay_channel="fieldpost", brain_config=None,
             remote_channel="relay", ready=False, executor_probe=None, probe_model=None, launch_agents_dir=None,
             runner=None, company_transport=None, company_timeout=None):
    """ready / executor_probe (Distribution D1): the only options that run a process (readiness.py); never a
    model call. executor_probe None = off, "" = the selected executable, else that path."""
    from .store import Store

    home = Path(home).expanduser().resolve()
    now = now or datetime.now(timezone.utc)
    findings = []

    def add(level, code, detail=None):
        findings.append({"level": level, "code": code, "detail": detail})

    report = {"home": str(home), "findings": findings}

    def unusable():
        # F2: no home to read. --ready still gets its NOT READY verdict (it raised KeyError 'ready' before).
        if ready:
            report["ready"] = readiness.verdict(report, [])
        return report

    db_path = home / "state.sqlite3"
    if not db_path.is_file():
        # F2 (fresh account): one line saying what to do. Setup's preflight runs the same executor probe.
        add("error", "home_missing", "No state.sqlite3 in %s. Nothing is set up here yet: run `synthetics --home %s "
            "setup --owner NAME ...` first (setup probes the executor itself)." % (home, home))
        return unusable()
    try:
        db = _connect_ro(db_path)
        version = db.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as error:
        add("error", "home_unreadable", str(error))
        return unusable()
    try:
        report["schema_version"] = version
        if version < Store.SCHEMA_VERSION:
            add("error", "schema_old", "user_version %d < %d; the next Store open migrates it."
                % (version, Store.SCHEMA_VERSION))
        elif version > Store.SCHEMA_VERSION:
            add("error", "schema_newer", "user_version %d > %d; this code is older than the home."
                % (version, Store.SCHEMA_VERSION))

        identities = _all(db, "identity")
        if not identities:
            add("error", "identity_missing", "Initialize an employee first.")
        else:
            report["identity"] = {"id": identities[0].get("id"), "name": identities[0].get("name")}

        # Role profile (docs/profiles.md): metadata only; an invalid profile.json means sessions will refuse to start.
        from . import profiles
        prof = profiles.triple(home)
        if prof is not None:
            report["profile"] = prof
        if prof is not None and "error" in prof:
            add("error", "profile_invalid", "%s: sessions refuse to start until the owner fixes it "
                "(synthetics profile set NAME, or profile clear)." % prof.get("detail"))

        # MTG Floor opt-in (docs/floor.md F4): floor attach proceeds only when floor.json is enabled.
        from . import floor
        floor_state = floor.opt_in_state(home)
        report["floor"] = {"floor_json": floor_state, "meetings": floor_state == "enabled"}
        if floor_state == "unreadable":
            add("warning", "floor_json_unreadable", "%s can't be read as a JSON object; floor attach refuses "
                "(not_enabled) until the owner fixes or removes it." % floor.OPT_IN)

        # Public visual identity. An invalid file uses the stable default, never prevents meeting attendance.
        if identities:
            from . import appearance
            report["appearance"] = appearance.describe(home, identities[0].get("id"))
            if not report["appearance"]["valid"]:
                add("warning", "appearance_invalid", report["appearance"]["warning"] + "; using the stable default")

        # runtime.json: validate the selected executor (allowlists are the worker's argv; not checked here).
        config, problem = runtime._read(home / runtime.CONFIG_FILE, None, None)
        limit_allow = []
        if config is None:
            add("warning" if problem == "absent" else "error", "runtime_" + problem.split(":")[0],
                None if problem == "absent" else problem)
        else:
            limit_allow = list(config.get("limit_allow") or [])
            report["runtime"] = {k: config.get(k) for k in ("model", "budget", "timeout", "daily_limit",
                                                            "limit_notify", "limit_allow", "claude")}
            report["runtime"]["brain"] = config.get("brain", "claude")
            for key in ("codex", "brain_config", "brain_config_sha256"):
                if config.get(key) is not None:
                    report["runtime"][key] = config[key]
            notify = config.get("limit_notify")
            channels = _all(db, "channels")
            if notify and channels and not any(notify in (c.get("routes") or []) for c in channels):
                # backlog 25: limit/stop alerts and runtime notices to limit_notify would queue forever
                add("warning", "limit_notify_unroutable", "runtime limit_notify %s is routed by no channel of this "
                    "home (channels: %s)" % (notify, ", ".join(sorted(c.get("id", "?") for c in channels))))

        # A live worker can reject saved settings and use its pinned baseline. Attribute executor
        # guarantees to its publication only while its kernel lock and PID still match. The mtime
        # check also rejects a previous publication when a PID was reused for a new worker lock.
        status = worker_status(home)
        selection = config
        selection_source = "saved"
        if brain_config is None and status["running"]:
            state = runtime.read_state(home)
            current_state = False
            if (state and type(state.get("pid")) is int and state["pid"] == status["pid"]):
                try:
                    current_state = ((home / runtime.STATE_FILE).stat().st_mtime_ns
                                     >= (home / "worker.lock").stat().st_mtime_ns)
                except OSError:
                    pass
            if current_state:
                try:
                    selection = runtime.validate(state.get("effective"),
                                                 allowed_config=state["policy"].get("allowed_config", {}))
                except ValueError as error:
                    selection = None
                    add("error", "runtime_active_invalid", str(error))
                else:
                    selection_source = "worker"
                    report["active_runtime"] = {k: selection.get(k) for k in runtime.FIELDS}
                    for key in ("brain", "codex", "brain_config", "brain_config_sha256"):
                        if selection.get(key) is not None:
                            report["active_runtime"][key] = selection[key]
                    if config is not None and runtime.digest(config) != runtime.digest(selection):
                        add("warning", "runtime_saved_differs", "Saved runtime.json differs from the running "
                            "worker; executor diagnostics describe the running worker's published settings.")
            else:
                add("warning", "executor_active_unknown", "The running worker has no matching current runtime "
                    "publication; executor diagnostics, if present, describe saved settings only.")

        # Explicit files are previews. Loading metadata never starts a brain or resolves credentials.
        configuration = None
        config_path = brain_config if brain_config is not None else (
            (selection or {}).get("brain_config") if (selection or {}).get("brain") == "configured" else None)
        if config_path is not None:
            from . import brainconfig
            try:
                from .configuredbrain import capabilities
                configuration = brainconfig.load(config_path)
                configured = capabilities(configuration, identities[0] if identities else {})
                if (brain_config is None and configuration.fingerprint != selection.get("brain_config_sha256")):
                    raise ValueError("brain_config changed during diagnosis; inspect it again.")
            except ValueError as error:
                add("error", "brain_config_invalid", str(error))
                selection = None
            else:
                report["brain_config"] = configuration.metadata()
                if brain_config is not None:
                    selection = dict(brain="configured", model=configuration.model)
                    selection_source = "argument"
        if selection is not None:
            from .brain import executor_capabilities
            backend = selection.get("brain", "claude")
            if configuration is not None:
                executable = configuration.executable
                report["executor"] = dict(configured, executable=executable)
            else:
                executable = selection.get("codex" if backend == "codex" else "claude")
                report["executor"] = dict(executor_capabilities(backend), executable=executable)
            report["executor"]["source"] = selection_source
            if not report["executor"]["session_budget_cap"]:
                add("warning", "executor_budget_unsupported", "%s does not enforce the configured $%s session "
                    "budget; the session timeout still applies." % (backend, selection.get("budget", "unspecified")))
            if not report["executor"]["usage_cost"]:
                add("warning", "executor_cost_unavailable", "%s reports token usage, not USD cost. Cost is "
                    "unknown, not zero; the USD daily limit cannot measure these sessions." % backend)
            if not report["executor"]["native_tool_allow_list"]:
                add("warning", "executor_tool_allow_list_unavailable", "%s has no equivalent of Claude's native "
                    "tool allow-list. The adapter uses its workspace-write shell sandbox; MCP servers remain "
                    "host processes, and access grants are not OS isolation." % backend)
            if not report["executor"]["live_meetings"]:
                add("info", "executor_live_meetings_unsupported", "%s supports bounded employee work, not the "
                    "persistent live meeting session. Meeting startup refuses before yielding ordinary work."
                    % backend)
            if executable and not os.access(os.path.realpath(os.path.expanduser(executable)), os.X_OK):
                add("error", backend + "_not_executable", executable)

        # humans.json (C1/C2): missing is a warning, malformed an error
        cfg = None
        try:
            cfg = capture.humans(home)
        except (ValueError, OSError) as error:
            add("error", "humans_invalid", str(error))
        else:
            if not cfg.get("present"):
                add("warning", "humans_missing", "No humans.json: nobody is human and nothing bypasses a limit.")
            elif not cfg["senders"]:
                add("warning", "humans_empty", "humans.json lists no human senders.")
            report["humans"] = {"default_human": cfg["default_human"], "senders": cfg["senders"]}
            lb = cfg.get("limit_bypass") or {}
            board_prefixes = [x for x in list(cfg.get("channel_prefixes") or []) + list(cfg.get("secretary_prefixes") or [])
                              + list(lb.get("channel_prefixes") or [])
                              + list((cfg.get("operators") or {}).get("source_prefixes") or [])
                              if str(x).startswith("board") or capture.BOARD_SOURCE.startswith(str(x))]
            # MTG F2 (Rowan G4): the floor wrap event comes from the stand channel (source stand:meeting). A human
            # prefix that matches it would make a meeting's channel line count as the human's words.
            stand_prefixes = [x for x in list(cfg.get("channel_prefixes") or []) + list(lb.get("channel_prefixes") or [])
                              if str(x) and "stand:meeting".startswith(str(x))]
            if stand_prefixes:
                add("warning", "stand_prefix_as_human", "humans.json human prefixes match the stand channel's meeting "
                    "events (panel lines and the wrap are never the human's words): %s" % ", ".join(map(str, stand_prefixes)))
            # Relay R3 G3 (P0-r3.1 T5): relayed messages arrive with source relay:<tenant>. They are colleague
            # text and never a human's words, an operator's relay or a limit bypass.
            relay_prefixes = [x for x in list(cfg.get("channel_prefixes") or []) + list(lb.get("channel_prefixes") or [])
                              + list(cfg.get("secretary_prefixes") or [])  # Vesper R3 L1: secondhand human words
                              + list((cfg.get("operators") or {}).get("source_prefixes") or [])
                              if str(x) and (RELAY_SOURCE.startswith(str(x)) or str(x).startswith(RELAY_SOURCE))]
            if relay_prefixes:
                add("error", "relay_prefix_as_human", "humans.json human, secretary, operator or limit-bypass prefixes match "
                    "relay sources (%s<tenant>; relayed messages are never a human's words): %s"
                    % (RELAY_SOURCE, ", ".join(map(str, dict.fromkeys(relay_prefixes)))))
            if board_prefixes:
                add("warning", "humans_board_prefix", "humans.json prefixes match board events (M27 Q4: board "
                    "posts are never a human's words or a limit bypass): %s" % ", ".join(map(str, board_prefixes)))

        # worker process and launch agent
        report["worker"] = status
        if label:
            loaded, pid = launchd(label)
            report["launch_agent"] = {"label": label, "loaded": loaded, "pid": pid}
            if not loaded:
                add("error", "launch_agent_not_loaded", label)
            elif not pid:
                add("warning", "launch_agent_not_running", label)
            elif status["pid"] and pid != status["pid"]:
                add("warning", "worker_pid_mismatch", "launchd %s, worker.lock %s" % (pid, status["pid"]))

        # channels (C2: none registered is reported, not a failure; P1b adds routes)
        channels = _all(db, "channels")
        report["channels"] = [{"id": c.get("id"), "source_prefixes": c.get("source_prefixes"),
                               "routes": list(c.get("routes") or [])} for c in channels]
        try:
            grants = [json.loads(r["data"]) for r in db.execute("SELECT data FROM access_grants")]
            if any(not isinstance(g, dict) or g.get("mode") not in ("read", "write")
                   or not isinstance(g.get("path"), str) or not g["path"] for g in grants):
                grants = None
        except (sqlite3.Error, ValueError, TypeError):
            grants = None  # older schema: not the same as an empty list
        report["access"] = access_card.describe(home, report.get("executor"), grants, report["channels"], cfg)
        if grants is not None and (report.get("executor") or {}).get("shell_sandbox") == "boxed-shell":
            from .boxed_shell import RootRejected, checked_roots
            active = (g for g in grants if g.get("revoked_at") is None)
            try:
                checked_roots(home, home / "workspace",
                              sorted(active, key=lambda g: (g["path"], g["mode"])))
            except RootRejected as error:
                # Keep paths on the local access card, not in shared finding details.
                report["access"]["box_refusal"] = (
                    "Rejected %s: %s. The whole box refuses to start. Correct the root or ask the owner for executor.sandbox=full."
                    % (json.dumps(error.path), error.reason))
                add("error", "boxed_root_rejected", "Check the workspace and grants on the Access card.")
            except (OSError, RuntimeError):
                add("error", "boxed_roots_unknown", "Cannot resolve the account home for boxed shell.")
        if not channels:
            add("info", "channel_unprovisioned",
                "No channel records; in-process Telegram/Fieldpost keep today's unauthenticated behaviour.")
        # Claim C2 follow-up (Codex, event-718f63ed): a relay client's home with no claims coordinator never hops a
        # follow-up, so two hosts can both answer one shared human request.
        if any(c.get("id") == remote_channel for c in channels):
            report["relay_claims_via"] = _claims_via(db)
            if report["relay_claims_via"] is None:
                add("info", "claims_via_unset", "Relay configured (channel %s), claims_via unset: cross-host "
                    "follow-ups aren't de-duplicated. Set claims_via in the relay client config "
                    "(docs/request-claims.md)." % remote_channel)
        if relay_routes:
            identity_id = (report.get("identity") or {}).get("id")
            try:
                summary, extra = relay_cross_check(home, identity_id, channels, relay_routes, relay_channel,
                                                   remote_channel)
            except (OSError, ValueError) as error:
                add("error", "relay_routes_invalid", str(error))
            else:
                report["relay"] = summary
                for level, code, detail in extra:
                    add(level, code, detail)
        for key_file in key_files:
            path = Path(key_file).expanduser()
            try:
                mode = path.stat().st_mode
            except OSError as error:
                add("error", "key_file_unreadable", "%s: %s" % (path, error))
                continue
            if mode & (stat.S_IRWXG | stat.S_IRWXO):
                add("error", "key_file_exposed", "%s is mode %o; use 0600." % (path, stat.S_IMODE(mode)))

        # outbox: undelivered messages and the oldest age
        pending = [m for m in _all(db, "messages")
                   if not any(d.get("status") == "delivered" for d in m.get("deliveries") or [])]
        oldest = min((t for t in (_parse_time(m.get("created_at")) for m in pending) if t), default=None)
        report["outbox"] = {"undelivered": len(pending),
                            "oldest_age_seconds": int((now - oldest).total_seconds()) if oldest else None}
        # M27 (ii): the same view the employee's snapshot shows (pending/uncertain >10 min, <48 h)
        flag_hours = runtime.stuck_flag_hours(home)  # #157 Q2: operator-only runtime key, default 24 h
        stuck = Store.outbox_stuck_from(_all(db, "messages"), channels, now, flag_hours=flag_hours)
        report["outbox"]["stuck"] = stuck["count"]
        report["outbox"]["problems"] = {k: v for k, v in stuck["problems"].items() if k != "oldest"}
        # #157 R2: a problem row counts at any age (an unrouted message no longer drops out after 48 h)
        unroutable = [i for i in stuck["problem_rows"] if i["problem"] == "no_route"]
        stalled = [i for i in stuck["problem_rows"] if i["problem"] == "stalled"]
        if stuck["count"]:
            add("warning", "outbox_stuck", "%d messages undelivered for over 10 minutes (newest %s to %s)."
                % (stuck["count"], stuck["items_all"][0]["id"], stuck["items_all"][0]["to"]))
        if unroutable:
            add("warning", "outbox_unroutable", "%d stuck messages go to addresses no channel routes: %s"
                % (len(unroutable), ", ".join(sorted({i["to"] for i in unroutable}))))
        if stalled:
            add("warning", "outbox_stalled", "%d messages on a routed channel not picked up yet after %s h "
                "(oldest %s to %s, %s h); visibility only, nothing is resent."
                % (len(stalled), _hours(flag_hours), stalled[0]["id"], stalled[0]["to"],
                   stalled[0]["age_minutes"] // 60))

        # #164 P1: context_budget runtime key (bad value → defaults, reported here) and the newest accounting
        try:
            from . import contextbudget
            budget_config = contextbudget.load(home)
            for problem in budget_config["problems"]:
                add("warning", "context_budget_config", problem)
            summary = contextbudget.status_summary(_context_budget_latest(db))
            report["context_budget"] = dict(mode=budget_config["mode"], R=budget_config["R"],
                                            total=budget_config["total"], caps=budget_config["caps"], latest=summary)
            if summary and summary.get("layered_error") and summary.get("mode") == "enforce":
                add("warning", "context_budget_fallback", "run %s: the layered view failed (%s), so the full "
                    "snapshot was shown." % (summary["run"], summary["layered_error"]))
            elif summary and summary.get("shown") == "layered" and (summary.get("layered") or {}).get("over"):
                add("warning", "context_budget_over", "run %s: the layered view was ~%s est. tokens, over its %s "
                    "cap (over: %s)%s." % (summary["run"], summary["layered"]["est_tokens"], summary["layered"]["cap"],
                                           ", ".join(summary["layered"]["over_layers"]) or "total",
                                           ("; " + summary["overflow_reason"]) if summary.get("overflow_reason")
                                           else ""))
            # #164 P2 D5: the dream's views and last consolidation (rule in contextbudget.views_problems)
            # P3 D5: view rows by SQL filter, selected IDs by primary key (no full memory scan)
            views = contextbudget.views_from(contextbudget.view_rows(db), contextbudget.memory_lookup(db))
            consolidation = contextbudget.consolidation_from(_all(db, "works"))
            report["context_budget"].update(views=views, consolidation=consolidation)
            for problem in contextbudget.views_problems(views, consolidation, datetime.now(timezone.utc)):
                add("warning", "context_budget_views", problem)
            # #164 P3 D6: the overflow compaction's state, and one line when the last one was ineffective
            from . import compaction
            state = _compaction_state(db)
            report["context_budget"]["compaction"] = compaction.status(state)
            line = compaction.ineffective_line(state)
            if line:
                add("warning", "context_budget_compaction", line)
            # 0.2.1 cost defaults C3 (h1): one warning per cause; the fix is `upgrade cost-defaults`
            from . import costdefaults
            cost = costdefaults.state(home)
            report["context_budget"]["cost_defaults"] = cost["problems"]
            for problem in cost["problems"]:
                add("warning", "cost_defaults", "%s; fix: %s" % (problem, costdefaults.COMMAND))
        except Exception as exc:  # noqa: BLE001 - the rest of the report still matters
            add("warning", "context_budget_unreadable", "context budget check failed: %s" % type(exc).__name__)

        # Docket P1b (Q4): answered relay questions whose carried questions still await my reply
        owed = Store.relay_owed_from(_all(db, "messages"), _all(db, "questions"), now,
                                     needs.open_ids(_all(db, needs.TABLE)))
        report["outbox"]["relay_owed"] = len(owed)
        late = [o for o in owed if (o["age_minutes"] or 0) >= Store.RELAY_OWED_WARN_MINUTES]
        if late:
            add("warning", "relay_owed", "%d relayed questions answered over 4 h ago and not yet passed on: %s"
                % (len(late), ", ".join("%s to %s" % (o["question_id"], o["asker"]) for o in late)))

        # capture (M21)
        try:
            rows = db.execute("SELECT event_id,error FROM capture_outbox WHERE status='pending'").fetchall()
        except sqlite3.OperationalError:
            rows = []
        report["capture"] = {"pending": len(rows), "failing": sum(1 for r in rows if r["error"])}
        if report["capture"]["failing"]:
            add("error", "capture_failing", "%d capture rows have errors." % report["capture"]["failing"])

        # recent failure streak or operator limit override
        runs = list(reversed(_all(db, "runs")))
        streak = failure_streak(runs)
        if streak:
            add("error", "failure_streak", "The newest %d runs failed (latest %s); the worker stops." %
                (FAILURE_WINDOW, streak))
        override = read_limit_override(home)
        if override:
            report["limit_override"] = override

        # RTN P1 routines: discipline flags (David's revisit trigger) and the manager route (E2)
        from . import routines
        works = [w for w in _all(db, "works") if routines.is_routine(w)]
        if works:
            running = any(r.get("status") == "running" for r in runs)
            flagged = routines.flags(works, now, running)
            report["routines"] = {"open": sum(1 for w in works if w.get("status") in ("ready", "waiting")),
                                  "flags": [f["code"] for f in flagged]}
            for flag in flagged:
                detail = flag.get("detail") or ("%(total)d all time, %(last_7_days)d in the last 7 days" % flag)
                add(flag["severity"], flag["code"], "%s %s: %s" % (flag["kind"], flag["work_id"], detail))
            route = routines.route(routines.configured(home), None, (identities[0] if identities else {}).get("id"),
                                   (cfg or {}).get("default_human"))
            report["routines"]["route"] = route
            if not route["resolved"] or route.get("reason"):
                add("warning", "routine_no_manager", route.get("reason"))

        if compare:
            try:
                legacy = load_legacy(compare)
            except (OSError, ValueError) as error:
                legacy = None
                add("error", "legacy_file_invalid", str(error))
            if cfg is None:
                add("error", "compare_legacy_skipped", "humans.json is invalid.")
            elif legacy is not None:
                rows = db.execute("SELECT data FROM events ORDER BY seq DESC LIMIT ?", (COMPARE_EVENTS,)).fetchall()
                events = [json.loads(r["data"]) for r in rows]
                diffs, unauth, operator = compare_legacy(legacy, cfg, limit_allow, events)
                probes = probe_events(legacy, cfg, limit_allow)
                probe_diffs, _, _ = compare_legacy(legacy, cfg, limit_allow, probes)
                diffs += probe_diffs  # probes cover every legacy branch; only real events produce warnings
                report["compare_legacy"] = {"events": len(events), "probes": len(probes), "diffs": diffs,
                                            "unauthenticated_no_bypass": len(unauth),
                                            "operator_as_secretary": len(operator)}
                if diffs:
                    add("error", "legacy_diff", "%d differences from legacy behaviour." % len(diffs))
                if unauth:
                    add("warning", "unauthenticated_no_bypass",
                        "%d events from a bypass channel lack auth and do not bypass a limit (as today, C3)."
                        % len(unauth))
                was_human = [o["event"] for o in operator if o["legacy"] == "human"]
                if was_human:
                    add("warning", "operator_was_human",
                        "%d operator-source events claimed a human sender and are now secretary (C1): %s"
                        % (len(was_human), ", ".join(was_human[:5])))
                if operator:
                    add("info", "operator_as_secretary",
                        "%d operator events now map to secretary (C1)." % len(operator))
        roster_checks(home, db, version, cfg, add, report)
        self_raise_checks(db, add, report)
        clamped_checks(home, add, report)
        preset_checks(home, add, report)
        act_policy_checks(home, add, report)
        launch_op_checks(db, add, report)
        wait_checks(db, add, report)
        runs_size_check(home, add)
    finally:
        db.close()
    collector_checks(home, collector_plists, collector_dirs, add, report)
    lantern_checks(home, report, add, now)
    company_checks(home, add, report, company_transport, company_timeout)
    if executor_probe is not None:
        probe_checks(report, add, executor_probe, probe_model, runner)
    if ready:
        report["ready"] = ready_checks(report, add, label, launch_agents_dir, launchd, runner)
    report["ok"] = not any(f["level"] == "error" for f in findings)
    if ready:
        report["ready"] = readiness.verdict(report, report["ready"])
    return report


def company_checks(home, add, report, transport=None, timeout=None):
    """Corp deploy CD4: with company.json in this home, the checks `company join` makes (the files are 0600 and
    parse, https, /v1/health ok with this engine's pin, the token accepted) and any unpushed local log, with its push
    commands. No company.json: nothing runs and no network call is made. Network waits are companyjoin's
    NET_TIMEOUT_S (above the relay's database connect timeout); a server that never answers is server_timeout."""
    from . import companyjoin, remoteproject
    if not remoteproject.is_company(home):
        return
    timeout = companyjoin.NET_TIMEOUT_S if timeout is None else timeout
    out = report["company"] = {"server": None, "tenant": None}
    try:
        config = remoteproject.load_config(home, check_migrated=False)
    except remoteproject.CompanyConfigError as exc:
        add("error", "company_config", str(exc).split(": ", 1)[-1])
        return
    out.update(server=config.server, tenant=config.tenant)
    try:
        remoteproject._check_migrated(home)
    except remoteproject.CompanyConfigError as exc:
        add("error", exc.code, str(exc).split(": ", 1)[-1])
    try:
        health = companyjoin.check_health(config.server, transport, timeout)
        out["pin"] = health.get("pin")
    except companyjoin.JoinError as exc:
        add("error", exc.code, str(exc).split(": ", 1)[-1])
        return
    try:
        out.update(companyjoin.check_token(config, transport, timeout))
    except companyjoin.JoinError as exc:
        add("error", exc.code, str(exc).split(": ", 1)[-1])
        return
    add("info", "company_ok", "company mode: %s tenant %s, health ok, pin matches, token accepted (company grant: "
        "%s)" % (config.server, config.tenant, out.get("company_grant") or "none"))


def probe_checks(report, add, executable, model, runner):
    """D1 --executor-probe: --version/--help of the executable (the selected one when ""), plus the model route."""
    selected = (report.get("executor") or {}).get("executable")
    target = executable or selected
    if not target:
        add("error", "executor_probe_failed", "no executable selected; pass --executor PATH")
        return
    result = readiness.executor_probe(target, runner=runner)
    name = model if model is not None else ((report.get("active_runtime") or report.get("runtime") or {}).get("model")
                                            or (report.get("brain_config") or {}).get("model"))
    result["model"] = readiness.model_route(name)
    report["executor_probe"] = result
    if result.get("error"):
        add("error", "executor_probe_failed", result["error"])
    elif result["missing_flags"]:
        add("error", "executor_flags_missing", "%s does not list %s in --help; sessions pass every one of these"
            % (target, ", ".join(result["missing_flags"])))
    if result["missing_optional"]:
        add("info", "executor_meeting_flags_missing", "%s lacks %s: live meetings unavailable"
            % (target, ", ".join(result["missing_optional"])))
    route = result["model"]
    if not route["brain_config"]:
        add("error", "executor_model_unusable", route["advice"])
    elif not route["runtime_json"]:
        add("info", "executor_model_needs_brain_config", route["advice"])


def ready_checks(report, add, label, agents_dir, launchd, runner):
    """D1 --ready: the checks behind the verdict (each {check, ok, detail}); readiness.verdict folds them."""
    errors = {f["code"] for f in report["findings"] if f["level"] == "error"}
    checks = []

    def check(name, ok, detail):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    identity = report.get("identity") or {}
    check("identity", identity.get("id"), "initialize the employee (synthetics init)")
    owner = (report.get("humans") or {}).get("default_human")
    check("owner", owner and owner in ((report.get("humans") or {}).get("senders") or []),
          "humans.json needs default_human listed in senders (init --human OWNER)")
    check("runtime", "runtime" in report and not any(c.startswith("runtime_") for c in errors),
          "write a valid runtime.json (worker install --runtime-config)")
    check("executor", "executor" in report and not any(c.endswith("_not_executable") or c == "brain_config_invalid"
                                                        for c in errors),
          "the selected executor is missing or not executable")
    if "executor_probe" in report:
        check("executor_probe", report["executor_probe"]["ok"] and "executor_model_unusable" not in errors,
              "the executor probe failed (see executor_probe)")
    check("worker_running", (report.get("worker") or {}).get("running"), "start the worker (worker install)")
    label = label or (install.worker_label(identity) if identity.get("id") else None)
    plist, plist_path = readiness.read_plist(agents_dir or "~/Library/LaunchAgents", label) if label else (None, None)
    loaded = launchd(label)[0] if label else False
    check("launch_agent_loaded", plist is not None and loaded,
          "launch agent %s is not installed and loaded (%s)" % (label, plist_path))
    routed = [c["id"] for c in report.get("channels") or [] if owner and owner in c.get("routes", [])]
    check("owner_routed", routed, "no channel routes the owner %s; replies would wait undelivered "
          "(channel provision NAME --route %s)" % (owner, owner))
    # D2b (Codex B1 event-3f4b2803): a bring-your-own adapter (argv carries --home THIS --key-file K) gets a
    # handshake: channel version + an inbound/pending/claim/ack round trip on a scratch home with the same key,
    # never a real message. Report only; nothing is fixed. Its own code (SSO, owner filter) stays unchecked.
    # Inside an employee session (Codex L1 event-540f653d) the handshake is skipped, as `channel selftest` and
    # setup refuse there: the key file is never read and no child CLI starts. Not passed, so not ready either.
    from . import channeltest
    from .store import SESSION_ENV
    in_session = bool(os.environ.get(SESSION_ENV))
    handshakes = []
    for adapter_label, adapter_plist, key_file in channeltest.adapter_plists(
            agents_dir or "~/Library/LaunchAgents", report["home"]):
        loaded_adapter = launchd(adapter_label)[0]
        if in_session:
            handshakes.append({"label": adapter_label, "key_file": key_file, "loaded": bool(loaded_adapter),
                               "skipped": "inside an employee session (%s is set)" % SESSION_ENV})
            check("adapter_handshake", False, "adapter %s: handshake skipped inside an employee session; run "
                  "doctor --ready as the owner" % adapter_label)
        else:
            test = channeltest.selftest(key_file, home=report["home"])
            handshakes.append({"label": adapter_label, "key_file": key_file, "loaded": bool(loaded_adapter),
                               "selftest": test})
            check("adapter_handshake", test["ok"], "adapter %s: channel self-test with %s failed at %s (synthetics "
                  "channel selftest --key-file %s)" % (adapter_label, key_file, test.get("failed"), key_file))
        check("adapter_loaded", loaded_adapter, "adapter %s is installed but not loaded (adapter start --label %s)"
              % (adapter_label, adapter_label))
    if handshakes:
        report["adapter_handshake"] = handshakes
    # A2 (David event-07da4850): after install the employee runs with no daily command. Warnings only.
    always_on = {"auto_start": readiness.autostart(plist) if plist is not None else None,
                 "power": readiness.power_state(runner=runner)}
    report["always_on"] = always_on
    if plist is not None and not always_on["auto_start"]["ok"]:
        add("warning", "autostart_off", "%s lacks RunAtLoad and KeepAlive; it will not start at login or come back "
            "after it exits (reinstall with worker install)" % label)
    power = always_on["power"]
    if power.get("error"):
        add("info", "power_unknown", power["error"])
    else:
        if power["sleep_minutes"]:
            add("warning", "host_sleeps", "the Mac sleeps after %d idle minutes%s; the employee pauses while it "
                "sleeps (System Settings > Energy, or pmset; doctor never changes it)"
                % (power["sleep_minutes"], " (now prevented by %s)" % power["sleep_prevented_by"]
                   if power["sleep_prevented_by"] else ""))
        if power["ac_power"] is False:
            add("warning", "on_battery", "running on battery; the Mac may sleep when the battery is low")
    origin = readiness.import_origin(plist, runner=runner) if plist is not None else None
    if origin is not None:
        report["import_origin"] = origin
        if origin.get("error"):
            add("error", "import_mismatch", origin["error"])
        elif origin.get("bare") and Path(origin["bare"]).resolve() != Path(origin["worker"]).resolve():
            add("warning", "import_shadow", "%s without PYTHONPATH (a GUI-launched process) imports %s, not %s"
                % (origin["python"], origin["bare"], origin["worker"]))
    check("import_origin", origin is not None and origin["ok"],
          "the worker's interpreter must import synthetics from its plist PYTHONPATH")
    return checks


def self_raise_checks(db, add, report):
    """M28 D7: list every limit.raise a session made on its own home (audit authority.used, self_raise)."""
    try:
        rows = db.execute("SELECT at, data FROM audit WHERE action='authority.used' ORDER BY seq DESC LIMIT 500")
        raises = []
        for at, data in rows.fetchall():
            d = json.loads(data)
            if d.get("action") == "limit.raise" and d.get("self_raise"):
                raises.append({"at": at, "run": d.get("run"), "usd": d.get("usd"), "duration": d.get("duration"),
                               "delegation": d.get("delegation")})
    except Exception:  # an old home without the audit shape: nothing to list
        return
    report["self_raises"] = raises
    if raises:
        add("info", "limit_self_raise", "%d self-raise(s) of the daily limit; newest %s $%s %s (run %s)"
            % (len(raises), raises[0]["at"], raises[0]["usd"], raises[0]["duration"], raises[0]["run"]))


def runs_size_check(home, add):
    """E4: info runs_size when runs/ is over 80% of its retention size bound (the worker prunes at idle)."""
    try:
        from . import runtime as runtime_settings
        try:
            config = json.loads((Path(home) / runtime_settings.CONFIG_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            config = {}
        bound = float(runtime_settings.setting(config, "runs_max_mb")) * 1024 * 1024
        total = sum(e.stat(follow_symlinks=False).st_size for e in os.scandir(str(Path(home) / "runs"))
                    if e.is_file(follow_symlinks=False))
    except Exception:  # noqa: BLE001 - no runs/ yet, or unreadable: nothing to report
        return
    if total > bound:
        # E4-r2 (Rowan L2): still over after the daily prune means pinned, recent or unknown files fill runs/.
        add("warning", "runs_over_bound", "runs/ holds %.1f MB, over its %.0f MB bound; if the daily prune already ran, "
            "what is left is pinned, among the newest runs, running, or not a known run's file "
            "(`synthetics prune-runs --dry-run` shows unremovable_bytes and over_bound_after)"
            % (total / 1048576.0, bound / 1048576.0))
    elif total > 0.8 * bound:
        add("info", "runs_size", "runs/ holds %.1f MB of a %.0f MB bound; the worker prunes once a day at idle "
            "(`synthetics prune-runs --dry-run` lists what would go)" % (total / 1048576.0, bound / 1048576.0))


def launch_op_checks(db, add, report):
    """M28 D14: delegated launchd ops still pending in this home's ledger (outcome never recorded)."""
    try:
        rows = db.execute("SELECT data FROM launch_ops ORDER BY rowid").fetchall()
    except Exception:  # an old home without the ledger table
        return
    pending = []
    for (data,) in rows:
        d = json.loads(data)
        if d.get("status") == "pending":
            pending.append({"id": d["id"], "op": d.get("op"), "label": d.get("label"), "at": d.get("created_at")})
    report["launch_ops_pending"] = pending
    if pending:
        add("warning", "launch_op_pending", "%d delegated launchd op(s) without a recorded outcome (oldest %s %s %s); "
            "reconcile with `authority ops` / `authority settle OP`"
            % (len(pending), pending[0]["id"], pending[0]["op"], pending[0]["label"]))


def wait_checks(db, add, report):
    """Waits nobody will end, waits only a clock ends, and answered needs nobody settled (needs.py)."""
    found = needs.waits(*(_all(db, table) for table in ("works", "questions", "jobs", "reminders", "needs")))
    report["waits"] = {name: len(ids) for name, ids in found.items()}
    for name, level, text in (
            ("no_reason", "warning", "%d waiting work(s) with no open question, running job or wake-up, so nothing "
                                     "will end the wait"),
            ("needs_to_check", "warning", "%d need(s) from a human answered over an hour ago but neither closed nor "
                                          "asked again"),
            ("clock_only", "info", "%d waiting work(s) that only a wake-up time ends; check that none is really "
                                   "waiting for a person")):
        if found[name]:
            add(level, "waits_" + name, (text % len(found[name])) + ": " + ", ".join(found[name][:5]))


def clamped_checks(home, add, report):
    """M28 P1c: list limit.raise delegations whose max_usd_per_day exceeds the effective limit.ceiling
    policy (they stay valid; use is clamped to the ceiling)."""
    from . import authority, roster
    path = roster.company_path(roster.root_of_home(home))
    if not path.exists():
        return
    try:
        cdb = _connect_ro(path)
        try:
            rows = cdb.execute("SELECT seq,id,kind,author,run,at,body FROM entries ORDER BY seq").fetchall()
        finally:
            cdb.close()
        state = roster.company_fold([{"seq": r[0], "id": r[1], "kind": r[2], "author": r[3], "run": r[4],
                                      "at": r[5], "body": json.loads(r[6])} for r in rows])
    except Exception:  # unreadable company log is reported by roster_checks
        return
    cap = authority.ceiling(state)
    report["limit_ceiling"] = {"usd": cap["usd"], "allow_disable": cap["allow_disable"], "entry": cap["entry"]}
    over = authority.clamped(state)
    report["limit_clamped"] = over
    if over:
        add("info", "limit_clamped", "%d limit.raise delegation(s) above the current ceiling $%s are clamped at use: %s"
            % (len(over), cap["usd"], ", ".join(o["delegation"] for o in over[:5])))


def act_policy_checks(home, add, report):
    """Act policy: the effective mode and stops. An unreadable or invalid act-policy.json reads as mode ask (fails
    closed) and is named here; a leftover countersign.json is unused once the policy is on (s1b removes grants)."""
    from . import actpolicy
    policy, error = actpolicy.read(home)
    report["act_policy"] = {"mode": policy["mode"], "stops": policy["stops"],
                            "excluded_hosts": len(policy["excluded_hosts"]), "valid": error is None}
    if error is not None:
        add("warning", "act_policy_invalid", "%s: %s. Every click and app act asks until it is fixed (`synthetics "
            "act-policy show`; any `act-policy mode|stop|hosts` rewrites it from the defaults)."
            % (actpolicy.path(home), error))


def preset_checks(home, add, report):
    """D2c-1: this employee's owner_setup presets (active or inert, with the reason), their children and the last 50
    audited uses. The key appears only when a preset exists; nothing is written."""
    from . import authority
    try:
        preset = authority.preset_report(home)
    except Exception:  # an unreadable company log is reported by roster_checks
        return
    if not preset["presets"]:
        return
    report["preset"] = preset
    for p in preset["presets"]:
        if p["inert"]:
            add("warning", "preset_inert", "preset %s is not in effect: %s. Re-confirm with `%s` or remove it with "
                "`%s`" % (p["id"], p["inert"], authority.PRESET_CONFIRM, authority.PRESET_REVOKE))
        else:
            add("info", "preset_active", "preset %s gives this employee every delegable action over the company's "
                "employee homes (%d child delegation(s), %d audited use(s) shown, children's included); revoke "
                "with `%s`" % (p["id"], len(p["children"]), len(preset["uses"]), authority.PRESET_REVOKE))
            if p.get("outdated"):
                missing = sorted(set(authority.PRESET_SUPER) - set(p["actions"]))
                add("info", "preset_outdated", "preset %s predates this version and lacks %s; `%s` asks you again "
                    "to add them" % (p["id"], ", ".join(missing) or "nothing", authority.PRESET_CONFIRM))
    # D2c-3 (Codex GO event-fc90e3f2): hires whose one owner step (the printed setup command) is still to run.
    from . import hire, roster
    try:
        waiting = [h for h in hire.pending(roster.root_of_home(home))
                   if h.get("hired_by") == authority.home_identity(home)]
    except Exception:  # noqa: BLE001 - a read problem never fails doctor
        waiting = []
    preset["pending_hires"] = waiting
    for h in waiting:
        add("warning", "hire_pending", "%s was hired but cannot receive messages until you run, once: %s"
            % (h["employee"], h["command"]))


def roster_checks(home, db, version, cfg, add, report):
    """M26 step 7: company log readable, humans.json senders have profiles, alias collisions, unresolvable
    views, rendered-file drift. Read-only: the private log is read through this doctor's read-only handle."""
    from . import roster
    from .projects import ProjectError
    path = roster.company_path(roster.root_of_home(home))
    company = roster.company_fold([])
    if path.exists():
        try:
            cdb = _connect_ro(path)
            try:
                rows = cdb.execute("SELECT seq,id,kind,author,run,at,body FROM entries ORDER BY seq").fetchall()
            finally:
                cdb.close()
            entries = [{"seq": r["seq"], "id": r["id"], "kind": r["kind"], "author": r["author"],
                        "run": r["run"], "at": r["at"], "body": json.loads(r["body"])} for r in rows]
            company = roster.company_fold(entries)
        except (sqlite3.Error, ValueError, KeyError, ProjectError) as error:
            add("error", "company_log_unreadable", "%s: %s" % (path, error))
            return
    else:
        add("info", "company_log_missing", "No company log at %s (roster not seeded)." % path)
    people = company["people"]
    summary = {"people": len(people), "views": 0}
    if people and cfg is not None:
        missing = [s for s in cfg.get("senders", []) if roster.resolve(company, s)["id"] is None]
        if missing:
            add("warning", "human_without_profile", "humans.json senders with no company profile: %s"
                % ", ".join(sorted(missing)))
    # alias collisions: an alias that also names another person (as ID or name)
    for key, hit in sorted(company.get("aliases", {}).items()):
        for pid, p in people.items():
            if pid != hit["id"] and (roster.fold_alias(pid) == key or
                                     (p.get("name") and roster.fold_alias(p["name"]) == key)):
                add("error", "alias_collision", "alias %r -> %s also names %s" % (hit.get("alias", key),
                                                                                   hit["id"], pid))
    if version >= 5:
        rows = db.execute("SELECT * FROM roster_log ORDER BY seq").fetchall()
        private = roster.private_fold([{"seq": r["seq"], "id": r["id"], "kind": r["kind"], "author": r["author"],
                                        "run": r["run"], "at": r["at"], "body": json.loads(r["body"])}
                                       for r in rows])
        summary["views"] = len(private["views"])
        bad = sorted(pid for pid in private["views"] if pid not in people)
        if bad:
            add("warning", "view_unresolvable", "private views name people with no company profile: %s"
                % ", ".join(bad))
        stale = sorted(pid for pid, v in private["views"].items()
                       if pid in people and people[pid].get("role_rev", 0) > v.get("basis_role_rev", 0))
        if stale:
            add("info", "view_stale", "views older than the person's role: %s" % ", ".join(stale))
    for where, directory in (("home", home / "roster"), ("company", path.parent)):
        for d in roster.drift(directory):
            add("warning", d["problem"] if d["problem"] != "missing" else "roster_file_missing",
                "%s %s (next render overwrites)" % (where, d["file"]))
    report["roster"] = summary


def _plist_source_dirs(plist_path):
    import plistlib
    with open(plist_path, "rb") as fh:
        args = plistlib.load(fh).get("ProgramArguments", [])
    return [args[i + 1] for i, a in enumerate(args[:-1]) if a == "--source-dir"]


def lantern_checks(home, report, add, now):
    """#177 (2) D7: one line when this home's Lantern export is paused or failing for over 10 min. Reads only
    <company root>/lantern/state.json; never the token or another home."""
    employee = (report.get("identity") or {}).get("id")
    if not employee:
        return
    from . import lantern
    line = lantern.home_problem(home, employee, now)
    if line:
        add("warning", "lantern_export", line)


def collector_checks(home, plists, dirs, add, report):
    """C6: a collector source dir must never contain a home or lie inside a home's roster/ (private views
    would be fed as documents). Checks every home next to this one, not only this home."""
    if not plists and not dirs:
        return
    from . import roster
    root = roster.root_of_home(home)
    homes = sorted(p.parent.resolve() for p in root.glob("*/state.sqlite3"))
    sources = [(None, d) for d in dirs]
    for plist in plists:
        try:
            sources += [(str(plist), d) for d in _plist_source_dirs(plist)]
        except (OSError, ValueError) as error:
            add("error", "collector_plist_unreadable", "%s: %s" % (plist, error))
    for origin, d in sources:
        src = Path(d).expanduser().resolve()
        for h in homes:
            roster_dir = h / "roster"
            inside = src == h or src in h.parents or src == roster_dir or roster_dir in src.parents
            if inside:
                add("error", "collector_covers_home", "source dir %s%s covers home %s"
                    % (src, " (%s)" % origin if origin else "", h))
    report["collector"] = {"source_dirs": [str(Path(d).expanduser()) for _, d in sources], "homes": len(homes)}


def render(report):
    lines = ["home %s: %s" % (report["home"], "ok" if report.get("ok") else "PROBLEMS")]
    if "ready" in report:
        lines.insert(0, "READY" if report["ready"]["ready"] else "NOT READY")
        lines += ["  todo    %s" % item for item in report["ready"]["todo"]]
    if "access" in report:
        lines.extend(access_card.render(report["access"]))
    for f in report["findings"]:
        lines.append("  %-7s %s%s" % (f["level"], f["code"], (": " + f["detail"]) if f.get("detail") else ""))
    for key in ("identity", "profile", "floor", "appearance", "runtime", "active_runtime", "executor", "brain_config", "worker", "launch_agent", "relay", "outbox", "capture", "compare_legacy",
                "roster", "collector", "executor_probe", "import_origin", "always_on"):
        if key in report:
            lines.append("  %s: %s" % (key, json.dumps(report[key], sort_keys=True)))
    return "\n".join(lines)


def add_command(sub):
    p = sub.add_parser("doctor", help="Read-only health check of this home (exit 1 on errors).")
    p.add_argument("--brain-config", metavar="CONFIG_JSON", help="inspect a connection config without running it")
    p.add_argument("--label", help="Launch agent label to check (com.synthetics.worker.*).")
    p.add_argument("--key-file", action="append", default=[], help="Channel key file to check for 0600 (repeatable).")
    p.add_argument("--compare-legacy", metavar="LEGACY_JSON",
                   help="Compare roles and limit bypass under humans.json with the pre-M25 values in this file "
                        "(senders, channel_prefixes, secretary_prefixes, bypass_sources).")
    p.add_argument("--collector-plist", action="append", default=[],
                   help="Collector launch agent plist whose --source-dir values must not cover a home (C6).")
    p.add_argument("--collector-dir", action="append", default=[],
                   help="Collector source dir that must not cover a home or a roster/ dir (repeatable, C6).")
    p.add_argument("--relay-routes", metavar="ROUTES_JSON",
                   help="Relay route file ({aliases, routes:[{sender_id, sender_home, recipient_id}]}) to compare "
                        "with this home's channel routes (M27).")
    p.add_argument("--relay-channel", default="fieldpost", help="Channel record the relay delivers as (default fieldpost).")
    p.add_argument("--remote-channel", default="relay",
                   help="Channel record that carries remote pairs (relay-client, default relay); with --relay-routes, "
                        "an address both channels route is flagged (R5).")
    p.add_argument("--ready", action="store_true",
                   help="Distribution D1: one pass/fail verdict (identity, owner, runtime, executor, worker, launch "
                        "agent, a channel routing the owner, the worker's import origin); exit 1 unless ready.")
    p.add_argument("--executor-probe", action="store_true",
                   help="Run the selected executor (or --executor) with --version/--help only and list missing "
                        "flags; also report which path accepts the model name. Never calls a model.")
    p.add_argument("--executor", metavar="PATH", help="probe this executable instead of the selected one")
    p.add_argument("--probe-model", metavar="NAME", help="report the route for this model name instead")
    p.add_argument("--launch-agents-dir", help="where the worker plist is for --ready (default ~/Library/LaunchAgents)")
    p.add_argument("--json", action="store_true", help="Print the report as JSON.")
