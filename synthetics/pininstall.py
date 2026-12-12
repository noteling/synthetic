"""Owner-only preparation and publication of saved runtimes across config pins."""
import json
import tempfile
from pathlib import Path

from . import runtime, service


def policy(home, args, claude, codex):
    """Mirror serve's controller defaults; only persistent launches read saved settings."""
    if not (args.runtime_config or args.brain_config or codex):
        return None
    baseline = dict(claude=claude, model=args.model or ("" if codex else "claude-opus-5-5"),
                    budget=args.budget, timeout=args.timeout, poll=float("%g" % args.poll), retry=60,
                    daily_limit=args.daily_limit, limit_notify=args.limit_notify, limit_allow=args.limit_allow)
    if args.brain_config:
        from . import brainconfig
        config = brainconfig.load(args.brain_config)
        baseline.update(brain="configured", brain_config=str(config.path),
                        brain_config_sha256=config.fingerprint, model=config.model)
    elif codex:
        baseline.update(brain="codex", codex=codex)
    controller = runtime.Controller(home, baseline, args.allow_model, args.allow_claude,
                                    allowed_codex=args.allow_codex or None)
    rules = (controller.allowed_models, controller.allowed_claude, controller.allowed_codex,
             controller.allowed_config)
    runtime.validate(baseline, *rules)
    return baseline, rules


def snapshot(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Expected a regular file at %s" % path)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _convert(raw, baseline, rules):
    """None means keep exact bytes. Never reopen a retired configured connection."""
    if not isinstance(raw, dict):
        raise ValueError("Expected a runtime object")
    pin = rules[-1]
    configured = raw.get("brain") == "configured"
    if configured:
        path, sha = raw.get("brain_config"), raw.get("brain_config_sha256")
        if not path or not sha or raw.get("claude") != "" or raw.get("codex") or not isinstance(raw.get("model"), str):
            raise ValueError("Malformed saved configured executor")
        runtime._optional("brain_config", path)
        runtime._optional("brain_config_sha256", sha)
        mismatch = pin != {"path": path, "sha256": sha}
    else:
        mismatch = bool(pin)
        if mismatch:
            runtime.validate(raw)
    if not mismatch:
        runtime.validate(raw, *rules)
        return None
    updated = raw.copy()
    for key in ("brain", "claude", "codex", "model", "brain_config", "brain_config_sha256"):
        updated.pop(key, None)
        if key in baseline:
            updated[key] = baseline[key]
    return runtime.validate(updated, *rules)


def prepare(home, policy):
    if policy is None:
        return None
    originals, changes, missing = {}, {}, []
    for name in (runtime.CONFIG_FILE, runtime.LAST_GOOD_FILE):
        path = home / name
        data = originals[path] = snapshot(path)
        if data is None:
            missing.append(path)
            continue
        updated = _convert(json.loads(data.decode("utf-8")), *policy)
        if updated is not None:
            changes[path] = updated
    if not changes:
        return None
    for path in missing:
        changes[path] = next(iter(changes.values()))
    return originals, changes


def publish(plan, prepared, result, no_start, reloaded):
    """Called only under the idle hold with launchd confirmed absent."""
    originals, changes = plan
    plist = prepared[0]
    originals = originals.copy()  # include the old definition for offline recovery
    try:
        originals[plist] = snapshot(plist)
        backup = Path(tempfile.mkdtemp(prefix="runtime-backup-", dir=str(next(iter(changes)).parent)))
    except (OSError, ValueError) as error:
        raise RuntimeError("Worker unloaded; backup unavailable; files unchanged: %s" % error) from error
    result["runtime_backup"] = str(backup)
    touched = []
    try:
        for path, data in originals.items():
            if snapshot(path) != data:
                raise RuntimeError("files changed during install; retry")
            if data is not None:
                runtime._restore(backup / path.name, data)
        for path, value in changes.items():
            touched.append(path)
            runtime.write_atomic(path, value, written_by="worker-install")
        touched.append(plist)
        service.write_prepared_agent(*prepared)
    except Exception as error:
        failed = []
        for path in reversed(touched):
            try:
                runtime._restore(path, originals[path])
            except OSError:
                failed.append(str(path))
        if not touched:
            raise RuntimeError("Worker unloaded; no writes to active files; backup %s may be incomplete: %s" %
                               (backup, error)) from error
        status = "restore failed for " + ", ".join(failed) if failed else "previous files restored"
        raise RuntimeError("Worker unloaded; %s; check backup %s before retrying: %s" %
                           (status, backup, error)) from error
    if no_start:
        result["status"] = "staged"
        return
    try:
        result["service"] = dict(service.bootstrap_launch_agent(plist), reloaded=reloaded)
    except Exception as error:
        raise RuntimeError("Worker load uncertain; verify service and stop only when idle before restoring "
                           "backup %s; new files retained: %s" % (backup, error)) from error
