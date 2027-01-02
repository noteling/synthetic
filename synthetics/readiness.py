"""Distribution D1: `doctor --ready` and `doctor --executor-probe` (reviews/distribution/P0.md §2, §4 step 6).

``executor_probe`` runs a Claude-CLI-compatible executable with ``--version`` and ``--help`` only (no prompt, no
model call, stdin closed) and lists the flags that ``brain.ClaudeBrain.command`` passes but the help text does not
show. It is a probe, never a shim: missing flags are reported, not translated.

``model_route`` says which configuration path accepts a model name: runtime.json's claude brain takes only
``claude-*`` (runtime.MODEL_PATTERN); a ``--brain-config`` with the claude-cli adapter takes any name up to 512
characters (brainconfig.py). A lookalike CLI with an internal alias therefore runs through a brain-config file.

``import_origin`` asks the worker's own interpreter, with the plist's environment and working directory, which
``synthetics`` it imports, and the same interpreter without PYTHONPATH (what a GUI-launched process gets), so a
stale editable install shadowing the checkout (P0 F4) becomes a visible finding.

``verdict`` folds a doctor report into one pass/fail answer to "can this employee answer its owner now".
Nothing here writes the home.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import signal
import subprocess
from pathlib import Path

# Every flag brain.ClaudeBrain.command can pass (tests/test_doctor_ready.py keeps this in step with brain.py).
PROBE_FLAGS = ("--print", "--output-format", "--verbose", "--system-prompt", "--tools", "--allowedTools",
               "--permission-mode", "--setting-sources", "--strict-mcp-config", "--mcp-config",
               "--disable-slash-commands", "--no-chrome", "--no-session-persistence", "--max-budget-usd",
               "--add-dir", "--model")
# Needed only for live meetings (floorsession.py persistent session); its absence is reported, not a failure.
OPTIONAL_FLAGS = ("--input-format",)
PROBE_TIMEOUT = 15.0
MODEL_MAX = 512
_IMPORT_CODE = "import synthetics, sys; sys.stdout.write(synthetics.__file__)"


def _run(argv, capture_output, timeout, **kw):
    """subprocess.run as the probes below call it, but a timeout or Ctrl-C also stops what the command started. A Claude
    lookalike is often a wrapper script; subprocess.run stops only the script and leaves its child running."""
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, **kw) as process:
        try:
            out, err = process.communicate(timeout=timeout)
        except BaseException:  # not waited for yet, so the group number is still ours
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # nothing left, or only the ended command itself (macOS answers EPERM)
            raise
    return subprocess.CompletedProcess(argv, process.returncode, out, err)


def _flag_shown(text, flag):
    return re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(flag), text) is not None


def executor_probe(executable, runner=None, timeout=PROBE_TIMEOUT, env=None):
    """{executable, ok, version, missing_flags, missing_optional, error?}. Runs only --version and --help."""
    runner = runner or _run
    result = {"executable": executable, "ok": False, "version": None, "missing_flags": [], "missing_optional": []}
    path = os.path.realpath(os.path.expanduser(executable or ""))
    if not executable or not os.path.isfile(path) or not os.access(path, os.X_OK):
        result["error"] = "not executable: %s" % executable
        return result
    outputs = {}
    for flag in ("--version", "--help"):
        try:
            done = runner([executable, flag], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            result["error"] = "timeout after %gs running %s %s" % (timeout, executable, flag)
            return result
        except OSError as error:
            result["error"] = "could not run %s %s: %s" % (executable, flag, error)
            return result
        outputs[flag] = ((done.stdout or "") + "\n" + (done.stderr or ""), done.returncode)
    version_text = outputs["--version"][0].strip()
    result["version"] = version_text.splitlines()[0][:200] if version_text else None
    help_text, help_rc = outputs["--help"]
    result["help_rc"] = help_rc
    result["missing_flags"] = [f for f in PROBE_FLAGS if not _flag_shown(help_text, f)]
    result["missing_optional"] = [f for f in OPTIONAL_FLAGS if not _flag_shown(help_text, f)]
    result["ok"] = not result["missing_flags"]
    result["sign_in_check"] = bool(re.search(r"(?m)^ +auth\b", help_text))
    return result


SIGNED_IN, NOT_SIGNED_IN, OWNER_ONLY, UNKNOWN = "yes", "no", "owner_only", "unknown"


def _auth_status(argv, env, runner, timeout):
    """loggedIn as the CLI answers it, None for anything but a clear true or false."""
    try:
        done = runner(argv + ["auth", "status"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                      timeout=timeout, env=env)
        value = json.loads(done.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    answer = value.get("loggedIn") if isinstance(value, dict) else None
    return answer if isinstance(answer, bool) else None


def sign_in(executable, env, employee_env, runner=None, timeout=PROBE_TIMEOUT):
    """Is anybody signed in to this Claude? Makes no model call. Asked twice, because an employee's session gets neither
    the shell's variables nor Claude's settings files: an API key or cloud account set up there works for the owner only
    (observed 2027-01-01 with Claude Code 2.1.358: `auth status` says true, the session ends with no_credential).
    Call it only when executor_probe found the command: an older CLI would take `auth status` for a prompt."""
    runner = runner or _run
    owner = _auth_status([executable], env, runner, timeout)
    if owner is None:
        return UNKNOWN
    if not owner:
        return NOT_SIGNED_IN
    employee = _auth_status([executable, "--setting-sources", ""], employee_env, runner, timeout)
    return {True: SIGNED_IN, False: OWNER_ONLY}.get(employee, UNKNOWN)


def model_route(model):
    """Which path accepts ``model``: runtime.json (claude brain) and/or a claude-cli brain-config."""
    from . import runtime
    name = model if isinstance(model, str) else ""
    native = bool(runtime.MODEL_PATTERN.fullmatch(name))
    configured = 0 < len(name.strip()) and len(name) <= MODEL_MAX
    if native:
        advice = "runtime.json accepts it; a lookalike CLI must also accept this name for --model"
    elif configured:
        advice = ("runtime.json refuses names other than claude-*; install the worker with --brain-config "
                  '{"executor":{"adapter":"claude-cli","executable":...},"connection":{"protocol":"claude-login",'
                  '"model":"%s"}}' % name)
    else:
        advice = "no path accepts this model name (empty or over %d characters)" % MODEL_MAX
    return {"model": name, "runtime_json": native, "brain_config": configured, "advice": advice}


def read_plist(agents_dir, label):
    path = Path(agents_dir).expanduser() / (label + ".plist")
    try:
        with path.open("rb") as handle:
            data = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None, str(path)
    return (data if isinstance(data, dict) else None), str(path)


def import_origin(plist, runner=None, timeout=PROBE_TIMEOUT):
    """{python, pythonpath, worker, bare, ok, error?}: which synthetics the worker's interpreter imports."""
    runner = runner or _run
    argv = plist.get("ProgramArguments") or []
    env = dict(plist.get("EnvironmentVariables") or {})
    python = argv[0] if argv else None
    out = {"python": python, "pythonpath": env.get("PYTHONPATH"), "worker": None, "bare": None, "ok": False}
    if not python:
        out["error"] = "the plist has no ProgramArguments"
        return out
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    bare_env = {k: v for k, v in env.items() if k != "PYTHONPATH"}
    for key, use_env, cwd in (("worker", env, plist.get("WorkingDirectory") or "/"), ("bare", bare_env, "/")):
        try:
            done = runner([python, "-c", _IMPORT_CODE], env=use_env, cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as error:
            if key == "worker":
                out["error"] = "could not run %s: %s" % (python, type(error).__name__)
                return out
            continue
        text = (done.stdout or "").strip()
        if done.returncode == 0 and text:
            out[key] = text
    if not out["worker"]:
        out["error"] = "%s cannot import synthetics with the plist's environment" % python
        return out
    roots = [p for p in (out["pythonpath"] or "").split(os.pathsep) if p]
    package = Path(out["worker"]).resolve().parent
    out["ok"] = any(package.parent == Path(r).expanduser().resolve() for r in roots)
    if not out["ok"]:
        out["error"] = "the worker imports %s, not the plist's PYTHONPATH (%s)" % (out["worker"], out["pythonpath"])
    return out


PMSET = "/usr/bin/pmset"


def autostart(plist):
    """A2 (David event-07da4850 via Codex): will launchd start this job at login and keep it running?"""
    run_at_load = plist.get("RunAtLoad") is True
    keep = plist.get("KeepAlive")
    keep_alive = keep is True or (isinstance(keep, dict) and bool(keep))
    return {"run_at_load": run_at_load, "keep_alive": keep_alive, "ok": run_at_load and keep_alive}


def power_state(runner=None, timeout=PROBE_TIMEOUT):
    """A2: system sleep setting and power source from `pmset -g` / `pmset -g batt` (read only, never changed).
    {sleep_minutes, sleep_prevented_by, ac_power, error?}; a value pmset did not print stays None."""
    runner = runner or _run
    out = {"sleep_minutes": None, "sleep_prevented_by": None, "ac_power": None}
    texts = []
    for argv in ([PMSET, "-g"], [PMSET, "-g", "batt"]):
        try:
            done = runner(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as error:
            out["error"] = "could not run %s: %s" % (" ".join(argv), type(error).__name__)
            return out
        texts.append(done.stdout or "")
    match = re.search(r"^\s*sleep\s+(\d+)(?:\s*\(sleep prevented by ([^)]*)\))?", texts[0], re.M)
    if match:
        out["sleep_minutes"] = int(match.group(1))
        out["sleep_prevented_by"] = (match.group(2) or "").strip() or None
    source = re.search(r"drawing from '([^']+)'", texts[1])
    if source:
        out["ac_power"] = source.group(1) == "AC Power"
    return out


def verdict(report, checks):
    """{ready, checks, todo}: ready only when every check passed and doctor found no error."""
    errors = [f["code"] for f in report["findings"] if f["level"] == "error"]
    todo = [c["detail"] for c in checks if not c["ok"]]
    if errors:
        todo.append("doctor errors: %s" % ", ".join(sorted(set(errors))))
    return {"ready": not todo, "checks": checks, "todo": todo}
