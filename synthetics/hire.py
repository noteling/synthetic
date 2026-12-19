"""D2c-3 employee_hire / employee_retire: the holder of the owner's preset hires and retires employees.

Design reviews/distribution/P0-r1-addendum.md (D2c-3) with Codex rulings B5, C5, C6, C9 (question-6069df46) and the
D2c-3 GO (event-fc90e3f2): the owner's one step per hire is the ordinary ``synthetics setup`` command, printed ready
to paste; there is no ``channel attach`` verb.

- Both actions are carried only by the owner's preset root (B5/C5): a root citing human words can't carry them, a
  delegation child can't hold them, and a new hire starts with zero delegations.
- hire: a new home directly under the company root. Its humans.json is copied byte for byte from the hirer's home
  (a session never chooses who is human). The person is registered as an employee, dream + hourly-check are seeded,
  and ``hire.json`` in the new home records the pending owner step. The session never touches channel keys or
  launchd: the owner runs the printed setup command, which provisions the channel, the worker and the adapter and
  marks hire.json done.
- retire (C6): never the holder itself, a human, an unregistered or already retired person, or a home outside the
  company. Its worker is removed first by the holder's own ``worker remove`` (worker.manage, the D14 code path for
  launchd effects); while the plist exists retire refuses and names that command. It then writes only the company
  ``retire`` entry under the warrant and the receipts; no file is ever deleted.
- Every use is authorized by ``authority.require`` and re-checked inside the write (``fenced_file`` for files, the
  company append's own warrant guard for the log), with an ``authority.hire`` / ``authority.retire`` receipt in the
  target home.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path

from . import authority, file_needs

NAMES = ("employee_hire", "employee_retire")
HIRE, RETIRE = "employee.hire", "employee.retire"
HIRE_FILE = "hire.json"
RECEIPT = {HIRE: "authority.hire", RETIRE: "authority.retire"}
NAME_MAX, ROLE_MAX, PURPOSE_MAX = 80, 200, 2000
TELL_OWNER = ("Tell your owner now, in plain words, that one command is needed to start %s, and give them the "
              "command exactly as printed in owner_command. Until they run it, %s cannot receive messages.")

TOOLS = [{
    "name": "employee_hire",
    "description": "Hire a new employee: a new home in this company with your owner's humans.json, no delegations, "
                   "dream and hourly-check routines. Needs the owner's 'super' preset (employee.hire); audited in "
                   "your home and the new one. You cannot give it keys or start it: the result has one setup command "
                   "the owner must run; tell them in chat and give that command. Exception: executor_profile requests "
                   "an installed owner runner instead; fails if no owner profile is installed. Requested does not mean running.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["name", "role"], "properties": {
        "name": {"type": "string", "description": "Display name (1-%d characters)." % NAME_MAX},
        "role": {"type": "string", "description": "Role (1-%d characters)." % ROLE_MAX},
        "purpose": {"type": "string", "description": "Purpose (at most %d characters)." % PURPOSE_MAX},
        "needs": {"type": "array", "items": {"type": "string", "enum": list(file_needs.NEEDS)},
                  "description": "Declare non-file requirements. Empty means files only. Cannot grant full."},
        "executor_profile": {"type": "string", "description": "Optional owner-installed Codex profile ID. "
                             "Requests host-account execution, not a boxed shell. No fallback to manual setup."},
        "profile": {"type": "string", "description": "Optional shipped role profile (e.g. developer, manager)."},
    }},
}, {
    "name": "employee_retire",
    "description": "Retire another employee: their company profile is retired. If they still have a worker, remove "
                   "it first (worker remove on their home, under your worker.manage, while they are idle), then "
                   "retire; until then this refuses (worker_installed). Their files are never deleted. Never "
                   "yourself, never a human. Needs the owner's 'super' preset (employee.retire); audited in both "
                   "homes.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["employee", "reason"],
                    "properties": {
                        "employee": {"type": "string", "description": "Their ID, name or alias in the company roster."},
                        "reason": {"type": "string", "description": "Why (kept in the company log)."},
                    }},
}]


class HireError(ValueError):
    def __init__(self, code, message):
        super().__init__("%s: %s" % (code, message))
        self.code = code


def _no_company_mode(home, what: str) -> None:
    """Hire and retire add or remove a person in the company log and change that person's access. In company mode
    only the owner does that, with the relay CLI (storage P4b2 ruling A: the company database lets only the owner's
    login change access). Refused before anything is made (a new home, a receipt), so nothing is left half done."""
    from . import remoteproject
    if remoteproject.is_company(home):
        raise HireError("company_unsupported", "%s is not available in company mode: only the owner changes who is "
                        "in the company and what they can reach, with the relay CLI (`company append`, "
                        "`company grant`, `project grant`)" % what)


def _text(arguments, key, cap, required=True):
    value = arguments.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or not value.strip() or len(value) > cap or any(
            ord(c) < 32 and c not in "\n\t" for c in value):
        raise HireError("bad_" + key, "%s is 1-%d printable characters" % (key, cap))
    return value.strip()


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32].strip("-")
    return s or "employee"


def new_home_path(root: Path, name: str) -> Path:
    """A fresh directory name directly under the company root (never an existing path, never 'company')."""
    base = slug(name)
    for i in range(1, 100):
        cand = root / (base if i == 1 else "%s-%d" % (base, i))
        if cand.name != "company" and not os.path.lexists(cand):
            return cand
    raise HireError("no_free_name", "no free home directory for %r under %s" % (name, root))


def _session_env(store, run_id):
    if not run_id:
        raise HireError("not_a_session", "employee_hire and employee_retire run inside an employee session")
    return {authority.SESSION_ENV: run_id, authority.HOME_ENV: str(Path(store.home).resolve())}


def _target_receipt(target, warrant, action, data):
    from .store import Store
    with Store(Path(target)) as s:
        s.audit_note(RECEIPT[action], warrant["delegation"], dict(authority.receipt(warrant), what=warrant["what"],
                                                                 **data))


def call(store, run_id, name, arguments, env=None):
    if name == "employee_hire":
        return hire(store, run_id, arguments, env)
    if name == "employee_retire":
        return retire(store, run_id, arguments, env)
    raise ValueError("Unknown tool: %s" % name)


# ---- hire -------------------------------------------------------------------------------------------------------
def hire(store, run_id, arguments, env=None, agents=None):
    from . import roster
    from .store import Store
    home = Path(store.home).resolve()
    _no_company_mode(home, "employee_hire")
    name = _text(arguments, "name", NAME_MAX)
    role = _text(arguments, "role", ROLE_MAX)
    purpose = _text(arguments, "purpose", PURPOSE_MAX, required=False)
    profile = arguments.get("profile")
    try:
        needs = file_needs.declared(profile, arguments.get("needs", []))
    except ValueError as error:
        raise HireError("bad_needs", str(error))
    if profile is not None:
        from . import profiles
        try:
            profiles.shipped(profile)
        except Exception as exc:  # noqa: BLE001 - ProfileError text names the available ones
            raise HireError("bad_profile", str(exc))
    humans = home / "humans.json"
    if not humans.is_file():
        raise HireError("no_humans", "your home has no humans.json to copy")
    env = env if env is not None else _session_env(store, run_id)
    root = roster.root_of_home(home)
    # Validate everything that can refuse before the first write (#149 F1: no half-made homes): the roster
    # refuses a person whose name already names someone (alias_taken).
    taken = roster.resolve(roster.company_state_for_home(home), name)["id"]
    if taken:
        raise HireError("name_taken", "%r already names %s in this company; choose another name" % (name, taken))
    target = new_home_path(root, name)
    what = "hire %s at %s" % (name, target)
    res = authority.require(HIRE, home=str(home), target_home=None, what=what, env=env,
                            extra={"name": name, "home": str(target)})
    warrant = res["warrant"]
    if warrant is None:
        raise HireError("not_a_session", "employee_hire runs inside an employee session")

    delegated = "executor_profile" in arguments
    if delegated:
        from . import hire_profiles
        key = arguments["executor_profile"]
        digest, _ = hire_profiles.profile(home, warrant["actor"], key, roster.company_state_for_home(home))

    def body():
        target.mkdir(mode=0o700)
        shutil.copyfile(humans, target / "humans.json")
        os.chmod(target / "humans.json", 0o600)
        with Store(target) as s:
            ident = s.initialize(name, role, purpose=purpose, non_file_needs=needs)
            # mandatory receipt in the new home before anything else is recorded about it
            s.audit_note(RECEIPT[HIRE], warrant["delegation"], dict(authority.receipt(warrant), what=what,
                                                                    target=ident["id"], home=str(target)))
            s.routine_seed(["dream", "hourly-check", "compact"])  # 0.2.1 cost defaults C2
        return ident
    ident = authority.fenced_file(warrant, body)
    hid = ident["id"]
    with roster.CompanyStore(roster.company_path(root)) as cs:
        cs.append([{"kind": "person", "body": {"id": hid, "name": name, "kind": "employee", "role": role,
                                               "source": "hire by %s" % warrant["actor"], "certainty": "stated"}}],
                  author=warrant["actor"], run=warrant["run"], operator=True, warrant=warrant)
    owner = _default_human(target)
    with Store(target) as s:
        if profile is not None:
            from . import profiles
            profiles.set_config(target, profile)
        mode = file_needs.notice(ident, s)
        s.feed(owner, "Welcome, %s. Your role is %s. %s You were hired by %s. Read your identity and current "
               "situation and introduce yourself through the outbox." % (name, role, purpose, warrant["actor"]),
               kind="onboarding", source="provisioning", external_id="welcome")
    if delegated:
        record = dict(version=2, state="requested", hired_by=warrant["actor"], run=warrant["run"],
                      delegation=warrant["delegation"], employee=hid, executor_profile=key,
                      role_sha256=hashlib.sha256(profiles.path(target).read_bytes()).hexdigest() if profile else "",
                      manifest_sha256=digest)
        _write_json(target / HIRE_FILE, record)
        hire_profiles.enqueue(store, warrant, target, record)
        return dict(record, home=str(target), name=name, delegations=0,
                    notice="Requested only. Wait for owner runner confirmation; do not start or retry.")
    extra, not_inherited = inherited(home, warrant["actor"], agents)
    command = owner_command(target, owner, extra)
    record = {"version": 1, "state": "pending", "hired_by": warrant["actor"], "run": warrant["run"],
              "delegation": warrant["delegation"], "employee": hid, "owner": owner, "command": command,
              "not_inherited": not_inherited}
    _write_json(target / HIRE_FILE, record)
    return {"employee": hid, "name": name, "home": str(target), "delegation": warrant["delegation"],
            "delegations": 0, "owner_command": command, "not_inherited": not_inherited,
            "configured_claude": mode, "tell_owner": TELL_OWNER % (name, name) + " " + mode}


def _default_human(home: Path) -> str:
    data = json.loads((home / "humans.json").read_text())
    owner = data.get("default_human")
    if not isinstance(owner, str) or not owner:
        raise HireError("no_owner", "humans.json names no default_human")
    return owner


def _write_json(path: Path, value) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(value, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)


def inherited(hirer: Path, hirer_id: str, agents=None) -> tuple:
    """GO condition 1: the hirer's executor and model, as setup took them, for the hire's setup command.
    Returns (argv list, not_inherited [{value, why}]). Read from the hirer's worker plist: a ``--brain-config`` file
    gives executor.executable + connection.model; otherwise runtime.json gives claude + model. A bring-your-own
    adapter is never carried: its NAME is the channel name, the NAME: source prefix and NAME.key, which belong to
    the hirer's channel, so the owner chooses a new NAME for the hire."""
    from . import install, readiness
    agents_dir = agents or "~/Library/LaunchAgents"
    argv, missing = [], []
    plist, where = readiness.read_plist(agents_dir, install.worker_label({"id": hirer_id}))
    args = [str(a) for a in ((plist or {}).get("ProgramArguments") or [])]
    executor = model = None
    if not args:
        missing.append({"value": "executor, model", "why": "the hirer has no readable worker plist at %s; setup's "
                        "defaults apply" % where})
    elif "--brain-config" in args and args.index("--brain-config") + 1 < len(args):
        try:
            cfg = json.loads(Path(args[args.index("--brain-config") + 1]).read_text())
            if cfg["executor"].get("adapter") == "claude-cli":
                # The adapter, not the model spelling, selects configured Claude.
                # Never transfer the parent's full opt-out to the child.
                from .brainconfig import DEFAULT_CLAUDE_MODEL
                argv += ["--configured-claude", "default"]
                executor = cfg["executor"]["executable"]
                model = cfg["connection"].get("model") or DEFAULT_CLAUDE_MODEL
            else:
                executor, model = cfg["executor"]["executable"], cfg["connection"]["model"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            missing.append({"value": "executor, model", "why": "the hirer's brain config could not be read"})
    else:
        try:
            cfg = json.loads((hirer / "runtime.json").read_text())
            executor, model = cfg.get("claude"), cfg.get("model")
        except (OSError, ValueError):
            missing.append({"value": "executor, model", "why": "the hirer's runtime.json could not be read"})
    if isinstance(executor, str) and os.path.isabs(executor):
        argv += ["--executor", executor]
    if isinstance(model, str) and model:
        argv += ["--model", model]
    suffix = "-" + hashlib.sha256(hirer_id.encode()).hexdigest()[:16] + ".plist"
    try:
        names = sorted(p.name for p in Path(agents_dir).expanduser().iterdir())
    except OSError:
        names = []
    for n in names:
        if n.startswith(install.ADAPTER_PREFIX) and n.endswith(suffix):
            name = n[len(install.ADAPTER_PREFIX):-len(suffix)]
            if name != "postern":
                missing.append({"value": "adapter %s" % name, "why": "a bring-your-own adapter's NAME is its "
                                "channel, source prefix and key file; the hire needs its own NAME, so add --adapter "
                                "NEWNAME --adapter-cmd ... to the command yourself"})
    return argv, missing


def owner_command(target: Path, owner: str, extra=()) -> str:
    """The ready-to-paste setup command (GO condition 1): absolute, quoted, no prompts."""
    import shlex
    import sys
    return " ".join(shlex.quote(str(a)) for a in [sys.executable, "-m", "synthetics", "--home", str(target), "setup",
                                                 "--owner", owner, *extra])


def read_record(home) -> dict | None:
    """The hire.json of ``home`` (None: not a hire, or unreadable). Opened with O_NOFOLLOW."""
    try:
        fd = os.open(str(Path(home) / HIRE_FILE), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            value = json.loads(handle.read(65536).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return value if isinstance(value, dict) else None


def mark_done(home, at: str) -> bool:
    """GO condition 3: the owner's setup finished its install steps on a hire home; the pending entry clears.
    True only when a pending record was changed."""
    record = read_record(home)
    if not record or record.get("state") != "pending":
        return False
    record.update(state="done", done_at=at)
    _write_json(Path(home) / HIRE_FILE, record)
    return True


def pending(root) -> list:
    """Hires under the company ``root`` whose owner step is still to run: [{employee, home, command, ...}]."""
    out = []
    try:
        children = sorted(Path(root).iterdir())
    except OSError:
        return out
    for child in children:
        if child.name == "company" or child.is_symlink() or not child.is_dir():
            continue
        record = read_record(child)
        if record and record.get("state") == "pending":
            out.append({"employee": record.get("employee"), "home": str(child), "hired_by": record.get("hired_by"),
                        "command": record.get("command"), "not_inherited": record.get("not_inherited") or []})
    return out


# ---- retire -----------------------------------------------------------------------------------------------------
def worker_plist(target_id: str, agents=None) -> Path:
    from .install import worker_label
    from .service import _agents_directory
    return _agents_directory(agents) / (worker_label({"id": target_id}) + ".plist")


def retire(store, run_id, arguments, env=None, agents=None):
    """C6: retire another registered, non-retired employee of this company. The worker is removed first by the
    holder's own worker.manage (the one code path for launchd effects, D14); while its plist exists this refuses
    and names that command. Writes only the company ``retire`` entry and the receipts; deletes nothing."""
    from . import roster
    home = Path(store.home).resolve()
    _no_company_mode(home, "employee_retire")
    reason = _text(arguments, "reason", 2000)
    env = env if env is not None else _session_env(store, run_id)
    state = roster.company_state_for_home(home)
    hit = roster.resolve(state, arguments.get("employee"))
    person = state.get("people", {}).get(hit["id"]) if hit["id"] else None
    if person is None:
        raise HireError("unknown_employee", "%r is not a registered person of this company" % arguments.get("employee"))
    tid = person["id"]
    if person.get("kind") != "employee":
        raise HireError("not_an_employee", "%s is a %s, never retired by an employee" % (tid, person.get("kind")))
    if person.get("retired"):
        raise HireError("already_retired", "%s is already retired" % tid)
    root = roster.root_of_home(home)
    target = authority.home_of(root, tid)
    if target is None:
        raise HireError("unknown_employee", "%s has no home in this company" % tid)
    if authority.same_home(target, home) or tid == authority.home_identity(home):
        raise HireError("self_target", "an employee never retires itself")
    what = "retire %s" % tid
    res = authority.require(RETIRE, home=str(home), target_home=str(target), what=what, env=env,
                            extra={"target": tid},
                            check=lambda sc: authority.homes_cover(sc.get("homes", []), str(target), str(home)))
    warrant = res["warrant"]
    if warrant is None:
        raise HireError("not_a_session", "employee_retire runs inside an employee session")
    plist = worker_plist(tid, agents)
    if os.path.lexists(plist):
        raise HireError("worker_installed", "%s still has a worker (%s). Remove it first, while it is idle, with: "
                        "python3 -m synthetics --home %s worker remove; then retire again" % (tid, plist, target))
    # no receipt in the target home, no retire (it raises before the company entry is written)
    authority.fenced_file(warrant, lambda: _target_receipt(target, warrant, RETIRE, {"target": tid, "reason": reason}))
    with roster.CompanyStore(roster.company_path(root)) as cs:
        cs.append([{"kind": "retire", "body": {"id": tid, "reason": reason, "source": "retire by %s"
                                               % warrant["actor"], "certainty": "stated"}}],
                  author=warrant["actor"], run=warrant["run"], operator=True, warrant=warrant)
    return {"employee": tid, "retired": True, "home": str(target), "files_deleted": 0,
            "delegation": warrant["delegation"]}
