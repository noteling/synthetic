"""Distribution D2: `synthetics setup`, one owner command from an empty home to "ready" (reviews/distribution P0.md
§4, Codex rulings event-3f4b2803 / event-cf6e2325).

Each step checks before it acts, so a rerun resumes where the last one stopped and a finished install is a no-op.
Every action runs the existing owner CLI (`python -m synthetics --home H ...`) as a child process with no session
environment, so setup gains no authority that the separate commands lack, and a session cannot run setup at all.

Steps:
  preflight  python >= 3.9; the executor answers --version/--help with every flag the brain passes (readiness);
             stops when `claude auth status` clearly says that nobody is signed in
  employee   init --human OWNER --human-channel postern: (skipped when the home already has its employee)
  channel    channel provision postern-<id8> --route OWNER (idempotent) and the Postern config + inbox dir
  routines   routine seed --kinds dream,hourly-check,compact (idempotent)
  worker     worker install --runtime-config --daily-limit 0 --limit-notify OWNER (RunAtLoad + KeepAlive)
  adapter    adapter install com.synthetics.adapter.postern-<id16> -- python -m synthetics postern run --config C
  ready      doctor --ready (exit 0 only when ready)

A worker or adapter plist that already exists with different arguments is never rewritten silently: the step fails
and names `--reinstall`.

D2b "bring your own" (P0-r1 addendum, Codex rulings event-3f4b2803):
  --model NAME that is not claude-*  the worker runs through a brain-config file (claude-cli adapter, claude-login
                                     protocol, the --executor and NAME), written outside the home and pinned by the
                                     worker plist; runtime.json's claude brain would refuse the name
  --adapter NAME --adapter-cmd /abs/bin [-- ARGS]
                                     the owner's own channel adapter instead of Postern: channel NAME with source
                                     prefix NAME:, humans.json human channel NAME:, and an adapter launch agent running
                                     `/abs/bin ARGS --home H --key-file K`; `doctor --ready` then runs the channel
                                     self-test with K (handshake, report only)

D2c-1 "super first employee" (P0-r1 addendum; Codex rulings B2, C7, C8, event-3f4b2803):
  --preset super     after the routines, show what the preset grants and ask yes/no (default no). On yes, register
                     the employee and the owner in the company roster (if missing) and run `authority preset super
                     --yes`: one owner_setup root delegation with every catalogue action over the company's employee
                     homes, in effect only while the host has a single owner (re-checked at every use)
  --revoke-preset    only retract this home's preset (and so every child under it), print what was retracted, stop
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import authority, install, readiness
from .store import DEFAULT_CHANNEL_DIR, SESSION_ENV, timestamp

STEPS = ("preflight", "employee", "channel", "routines", "preset", "worker", "adapter", "ready")
PRESETS = ("super",)
ROUTINE_KINDS = "dream,hourly-check,compact"  # 0.2.1 cost defaults C2
SOURCE_PREFIX = "postern:"
ADAPTER_NAME_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
RESERVED_ADAPTER_NAMES = frozenset({"postern", "selftest", "telegram", "relay", "fieldpost", "floor-import", "board"})
CLAUDE_MODEL_RE = re.compile(r"claude-[a-z0-9.-]+")
MODEL_MAX = 512
MIN_PYTHON = (3, 9)
START_WAIT = 60.0
OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}")


DOCS = "https://github.com/noteling/synthetic/blob/main/docs/"
DESK_APP = "SyntheticsDesk.app"


class SetupError(ValueError):
    pass


def ask_terminal(prompt):
    """C8: the owner reads the prompt on stderr and answers on stdin; end of input is \"no\"."""
    sys.stderr.write(prompt)
    sys.stderr.flush()
    return sys.stdin.readline()


def _id8(identity_id, n=8):
    return hashlib.sha256(identity_id.encode()).hexdigest()[:n]


def _child_env():
    """The owner path: no session variables, whatever the caller's shell carried."""
    env = dict(os.environ)
    for key in [k for k in env if k.startswith("SYNTHETICS_SESSION")] + [SESSION_ENV]:
        env.pop(key, None)
    return env


OWNER_ONLY_NOTE = ("Claude works for you here, but not yet for an employee: your API key, company cloud account or "
                   "CLAUDE_CONFIG_DIR is set in your Terminal or in Claude's settings, and employees get neither. What "
                   "works instead: " + DOCS
                   + "setup.md#claude-with-an-api-key-or-a-cloud-account")


def next_step(home, name, apps=None, connection=None, agents=None):
    """The line that ends a successful setup: Desk when this person has the app and it can show this employee, else how
    to get it. Reads only."""
    from . import desk_setup
    other = "Without Desk: %ssetup.md#talking-to-the-employee" % DOCS
    home = Path(home)
    folders = apps if apps is not None else (Path("/Applications"), Path.home() / "Applications")
    if sys.platform != "darwin":
        return "Next: talk to %s, see %ssetup.md#talking-to-the-employee" % (name, DOCS)
    if not any((Path(folder) / DESK_APP).is_dir() for folder in folders):
        return ("Next: to chat with %s, install Synthetics Desk, a Mac app: %sdesk-setup.md#install\n%s"
                % (name, DOCS, other))
    try:
        connection = connection or desk_setup.Connection()
        root = desk_setup.find_root(None, home, agents, connection)
        plan = desk_setup.make_plan(root)  # what Desk's own setup would do now
        connected = connection.root() == root
    except (OSError, ValueError, SystemExit):
        return "Next: talk to %s, see %sdesk-setup.md" % (name, DOCS)
    if not any(person.home == home for person in plan.people):
        why = plan.skipped.get(home.name) if home.parent == root else "Desk shows the employees in %s" % root
        return ("Next: talk to %s. Desk can't show %s (%s): %ssetup.md#talking-to-the-employee"
                % (name, name, why or "not found", DOCS))
    if connected and not plan.changed:
        return "Next: open SyntheticsDesk and talk to %s." % name
    button = "Set Up Again\u2026 in the \u2022\u2022\u2022 menu" if connected else "Set Up\u2026"
    return ("Next: open SyntheticsDesk, choose %s, then Set Up. Then talk to %s there.\n"
            "No such button? Run `%s setup`, then choose Connect in the app." % (button, name, desk_setup.command()))


class Setup:
    def __init__(self, home, owner, name=None, role=None, purpose="", executor=None, model=None,
                 daily_limit=0.0, postern_dir=None, key_dir=DEFAULT_CHANNEL_DIR, launch_agents_dir=None,
                 start=True, reinstall=False, python=None, runner=None, out=None, adapter=None, adapter_cmd=None,
                 adapter_args=(), brain_config_dir=None, preset=None, ask=None, configured_claude=None):
        self.home = Path(home).expanduser().resolve()
        self.owner = owner
        self.name, self.role, self.purpose = name, role, purpose or ""
        self.configured_claude = configured_claude
        if configured_claude and model is None:
            from .brainconfig import DEFAULT_CLAUDE_MODEL
            model = DEFAULT_CLAUDE_MODEL
        self.executor, self.model = executor, model
        self.daily_limit = float(daily_limit)
        self.postern_dir = Path(postern_dir).expanduser().resolve() if postern_dir else None
        self.key_dir = key_dir
        self.agents = Path(launch_agents_dir).expanduser().absolute() if launch_agents_dir else None
        self.start, self.reinstall = start, reinstall
        self.python = str(Path(python or sys.executable).absolute())
        self.runner = runner or subprocess.run
        self.out = out
        self.adapter_name = adapter
        self.adapter_cmd = adapter_cmd
        self.adapter_args = [str(a) for a in adapter_args or ()]
        self.brain_dir = Path(brain_config_dir).expanduser().resolve() if brain_config_dir else None
        self.configured = bool(configured_claude) or (model is not None and not CLAUDE_MODEL_RE.fullmatch(model))
        self.prefix = (adapter + ":") if adapter else SOURCE_PREFIX
        self.preset_name = preset
        self.ask = ask or ask_terminal
        self.identity = None
        self.sign_in = None
        self.steps = []

    # -- helpers -----------------------------------------------------------------------------------------------
    def cli(self, *argv, check=True):
        cmd = [self.python, "-B", "-m", "synthetics", "--home", str(self.home)] + [str(a) for a in argv]
        done = self.runner(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, env=_child_env(),
                           cwd=str(install.ROOT))
        if check and done.returncode != 0:
            raise SetupError("`%s` failed (rc=%s): %s" % (" ".join(str(a) for a in argv[:3]), done.returncode,
                                                         (done.stderr or done.stdout or "").strip()[-800:]))
        return done

    def record(self, step, state, detail):
        self.steps.append({"step": step, "state": state, "detail": detail})
        if self.out is not None:
            print("%-9s %-7s %s" % (step, state, detail), file=self.out)

    def _read_identity(self):
        db = self.home / "state.sqlite3"
        if not db.exists():
            return None
        import sqlite3
        from .sqlro import connect_ro
        conn = connect_ro(db)
        try:
            try:
                row = conn.execute("SELECT data FROM identity LIMIT 1").fetchone()
            except sqlite3.OperationalError:
                return None
            return json.loads(row[0]) if row else None
        finally:
            conn.close()

    def postern_paths(self):
        base = self.postern_dir or (Path.home() / ".local/share/synthetics/postern" / _id8(self.identity["id"]))
        return base, base / "postern.json"

    def channel_name(self):
        return self.adapter_name or "postern-" + _id8(self.identity["id"])

    def adapter_label(self):
        return install.ADAPTER_PREFIX + (self.adapter_name or "postern") + "-" + _id8(self.identity["id"], 16)

    def key_path(self):
        return Path(os.path.expanduser(self.key_dir)).absolute() / (self.channel_name() + ".key")

    def brain_config_path(self):
        base = self.brain_dir or (Path.home() / ".local/share/synthetics/brain" / _id8(self.identity["id"]))
        return base / "brain-config.json"

    def _plist_args(self, label):
        plist, path = readiness.read_plist(self.agents or "~/Library/LaunchAgents", label)
        return (plist or {}).get("ProgramArguments"), path

    # -- steps -------------------------------------------------------------------------------------------------
    def preflight(self):
        if sys.version_info[:2] < MIN_PYTHON:
            raise SetupError("python %d.%d is too old; setup needs %d.%d or newer"
                             % (sys.version_info[:2] + MIN_PYTHON))
        if not self.owner or not OWNER_RE.fullmatch(self.owner):
            raise SetupError("--owner must be the owner's stable ID (letters, digits, _.@-)")
        if self.model is not None and (not self.model.strip() or len(self.model) > MODEL_MAX
                                       or any(ord(c) < 32 or ord(c) == 127 for c in self.model)):
            raise SetupError("--model must be 1-%d printable characters" % MODEL_MAX)
        if self.adapter_name is not None or self.adapter_cmd is not None or self.adapter_args:
            if not self.adapter_name or not self.adapter_cmd:
                raise SetupError("--adapter NAME and --adapter-cmd /abs/executable go together")
            if not ADAPTER_NAME_RE.fullmatch(self.adapter_name) or self.adapter_name in RESERVED_ADAPTER_NAMES:
                raise SetupError("--adapter %r: use 1-32 of a-z0-9- starting with a letter, not one of %s"
                                 % (self.adapter_name, ", ".join(sorted(RESERVED_ADAPTER_NAMES))))
            if not os.path.isabs(self.adapter_cmd):
                raise SetupError("--adapter-cmd must be an absolute path: %s" % self.adapter_cmd)
            if not (os.path.isfile(self.adapter_cmd) and os.access(self.adapter_cmd, os.X_OK)):
                raise SetupError("--adapter-cmd is not an executable file: %s" % self.adapter_cmd)
            if {"--home", "--key-file"} & set(self.adapter_args):
                raise SetupError("setup appends --home and --key-file to the adapter's arguments; don't pass them")
        wanted = self.executor
        try:
            self.executor = install.resolve_claude(wanted)
        except ValueError as error:
            if not wanted:
                raise SetupError("Claude isn't installed here: no ~/.local/bin/claude and no `claude` in PATH. Install "
                                 "Claude Code (https://claude.com/claude-code), run `claude` once and sign in, then run "
                                 "this command again. Installed elsewhere? Add --executor /full/path/to/claude.")
            raise SetupError(str(error))
        probe = readiness.executor_probe(self.executor)
        if not probe["ok"]:
            raise SetupError("executor %s failed the probe: %s" % (
                self.executor, probe.get("error") or "missing flags " + ", ".join(probe["missing_flags"])))
        signed_in = self.check_sign_in(probe)
        self.record("preflight", "ok", "python %d.%d, executor %s (%s)%s; %s" % (sys.version_info[:2] + (
            self.executor, (probe.get("version") or "?").strip()[:60],
            ", model %s via brain-config" % self.model if self.configured else "", signed_in)))

    def check_sign_in(self, probe):
        """Stops only when Claude clearly says that nobody is signed in. Anything else is said, and setup goes on."""
        self.sign_in = readiness.UNKNOWN
        if probe["sign_in_check"]:
            # The worker gets the plist's environment, never the owner's shell: ask about that one too.
            self.sign_in = readiness.sign_in(self.executor, _child_env(), install.service_environment())
        if self.sign_in == readiness.NOT_SIGNED_IN:
            command = "claude" if self.executor == shutil.which("claude") else shlex.quote(self.executor)
            raise SetupError("Nobody is signed in to Claude on this Mac. Run `%s`, sign in, then run this command "
                             "again." % command)
        return {readiness.SIGNED_IN: "signed in to Claude",
                readiness.OWNER_ONLY: OWNER_ONLY_NOTE,
                readiness.UNKNOWN: "couldn't check whether Claude is signed in"}[self.sign_in]

    def check_shell(self):
        if "non_file_needs" not in self.identity or not self.configured:
            return
        if self.configured_claude == "full":
            self.record("shell", "ok", "Configured Claude: explicit full access")
            return
        from . import file_needs
        from .store import Store
        with Store(self.home) as store:
            detail = file_needs.refusal(self.identity, store)
        if detail:
            raise SetupError(detail + " To opt out, use --configured-claude full.")
        self.record("shell", "ok", file_needs.DEFAULT_NOTICE)

    def employee(self):
        self.identity = self._read_identity()
        if self.identity is not None:
            from . import capture
            default = capture.default_human(self.home)
            if default != self.owner:
                raise SetupError("%s already has employee %s whose owner is %r, not %r; setup never rewrites "
                                 "humans.json" % (self.home, self.identity.get("name"), default, self.owner))
            prefixes = capture.humans(self.home).get("channel_prefixes") or []
            if self.prefix not in prefixes:
                raise SetupError("humans.json of %s lists human channel prefixes %s, not %r; setup never rewrites "
                                 "humans.json: add %r to channel_prefixes yourself, then rerun"
                                 % (self.home, prefixes, self.prefix, self.prefix))
            self.check_shell()
            self.record("employee", "already", "%s (%s)" % (self.identity.get("name"), self.identity["id"]))
            return
        if not self.name or not self.role:
            raise SetupError("a new employee needs --name and --role")
        self.cli("init", "--name", self.name, "--role", self.role, "--purpose", self.purpose,
                 "--human", self.owner, "--human-channel", self.prefix)
        self.identity = self._read_identity()
        if self.identity is None:
            raise SetupError("init reported success but %s has no identity" % self.home)
        self.check_shell()
        # Act policy O2 (memory-42b0b6fa): a new home starts with the default act-policy.json written out, so the
        # owner can read and change it; an existing home's policy is never touched.
        self.cli("act-policy", "mode", "auto")
        self.record("employee", "done", "%s (%s), owner %s; act-policy.json defaults written"
                    % (self.name, self.identity["id"], self.owner))

    def channel(self):
        name = self.channel_name()
        listed = json.loads(self.cli("channel", "list").stdout or "[]")
        channels = listed.get("channels", listed) if isinstance(listed, dict) else listed
        mine = [c for c in channels if c.get("id") == name]
        key = self.key_path()
        state = "already" if mine and self.owner in (mine[0].get("routes") or []) and key.exists() else "done"
        if state == "done":
            self.cli("channel", "provision", name, "--source-prefix", self.prefix, "--route", self.owner,
                     "--home", self.home, "--key-dir", self.key_dir)
        if self.adapter_name:
            self.record("channel", state, "%s routes %s; key %s (never printed)" % (name, self.owner, key))
            return
        base, config = self.postern_paths()
        wanted = {"v": 1, "channel": name, "key_file": str(key.absolute()), "homes": [str(self.home)],
                  "inbox": "inbox", "outbox": "outbox"}
        if config.exists():
            current = json.loads(config.read_text())
            if current != wanted:
                raise SetupError("%s exists with other settings; move it aside or pass --postern-dir" % config)
        else:
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            (base / "inbox").mkdir(exist_ok=True, mode=0o700)
            tmp = config.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(wanted, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, config)
            state = "done"
        self.record("channel", state, "%s routes %s; Postern at %s" % (name, self.owner, base))

    def routines(self):
        self.cli("routine", "seed", "--kinds", ROUTINE_KINDS)
        self.record("routines", "ok", ROUTINE_KINDS + " seeded (existing routines untouched)")

    def preset(self):
        """D2c-1: the owner's yes/no, then the company profiles the preset needs, then the owner_setup root."""
        if not self.preset_name:
            return
        if self.preset_name not in PRESETS:
            raise SetupError("--preset must be one of %s" % ", ".join(PRESETS))
        ident = self.identity
        answer = self.ask(authority.preset_warning(ident.get("name") or ident["id"], ident["id"])
                          + "Grant the '%s' preset? Type yes to grant [no]: " % self.preset_name)
        if (answer or "").strip().lower() not in ("yes", "y"):
            self.record("preset", "declined", "nothing granted (the answer defaults to no)")
            return
        state = json.loads(self.cli("roster", "company", "state").stdout or "{}")
        people = state.get("people") or {}
        source = "synthetics setup --preset %s" % self.preset_name
        if ident["id"] not in people:
            self.cli("roster", "company", "put", ident["id"], "--kind", "employee", "--name", ident.get("name") or
                     ident["id"], "--role", ident.get("role") or "employee", "--by", self.owner, "--source", source)
        if self.owner not in people:
            self.cli("roster", "company", "put", self.owner, "--kind", "human", "--name", self.owner,
                     "--by", self.owner, "--source", source)
        done = json.loads(self.cli("authority", "preset", self.preset_name, "--yes").stdout)
        self.record("preset", done["state"], "%s for %s; revoke with `%s`"
                    % (done["preset"], done["grantee"], authority.PRESET_REVOKE))

    def revoke_preset(self):
        if os.environ.get(SESSION_ENV):
            raise SetupError("setup is an owner command and is refused inside an employee session (%s is set)"
                             % SESSION_ENV)
        if self._read_identity() is None:
            raise SetupError("%s has no employee; nothing to revoke" % self.home)
        return json.loads(self.cli("authority", "preset", "revoke").stdout)

    def _install(self, step, label, argv_cli, expected):
        current, path = self._plist_args(label)
        if current is not None and current == expected and not self.reinstall:
            if self.start:
                self.cli(*argv_cli[:1], "start", "--label", label, check=False)
            self.record(step, "already", "%s (%s)" % (label, path))
            return
        if current is not None and not self.reinstall:
            raise SetupError("%s exists with other arguments; rerun with --reinstall to replace it" % path)
        args = list(argv_cli)
        if self.agents:
            args[2:2] = ["--launch-agents-dir", str(self.agents)]
        if not self.start:
            args[2:2] = ["--no-start"]
        self.cli(*args)
        self.record(step, "done", "%s (%s)" % (label, path))

    def brain_config(self):
        """D2b: the claude-cli brain-config for a non-claude model name. Written once (0600); an existing file
        with other content is never replaced."""
        path = self.brain_config_path()
        wanted = {"version": 1, "executor": {"adapter": "claude-cli", "executable": self.executor},
                  "connection": {"protocol": "claude-login", "model": self.model}}
        if self.configured_claude == "full":
            wanted["executor"]["sandbox"] = "full"
        if path.exists():
            try:
                current = json.loads(path.read_text())
            except ValueError:
                current = None
            if current != wanted:
                raise SetupError("%s exists with other settings; move it aside or pass --brain-config-dir" % path)
            return path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(wanted, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
        return path

    def worker(self):
        label = install.worker_label(self.identity)
        tail = ["--daily-limit", "%g" % self.daily_limit, "--limit-notify", self.owner, "--runtime-config"]
        if self.configured:
            config = self.brain_config()
            flags = ["--brain-config", str(config)] + tail
            expected = install.worker_argv(self.home, "", None, 100.0, 600.0, 2.0, self.daily_limit, self.owner,
                                           (), True, python=self.python, brain_config=str(config))
        else:
            flags = ["--claude", self.executor] + (["--model", self.model] if self.model else []) + tail
            expected = install.worker_argv(self.home, self.executor, self.model, 100.0, 600.0, 2.0, self.daily_limit,
                                           self.owner, (), True, python=self.python)
        self._install("worker", label, ["worker", "install"] + flags, expected)

    def adapter(self):
        label = self.adapter_label()
        if self.adapter_name:
            run = [self.adapter_cmd] + self.adapter_args + ["--home", str(self.home), "--key-file",
                                                            str(self.key_path())]
        else:
            _, config = self.postern_paths()
            run = [self.python, "-m", "synthetics", "postern", "run", "--config", str(config)]
        self._install("adapter", label, ["adapter", "install", "--label", label, "--"] + run, run)

    def wait_started(self, wait=START_WAIT, clock=None, sleep=None):
        """A started worker seeds runtime.json at its first start; doctor --ready reads it, so wait (bounded)."""
        import time
        clock, sleep = clock or time.monotonic, sleep or time.sleep
        end = clock() + wait
        while not (self.home / "runtime.json").exists():
            if clock() >= end:
                return False
            sleep(1.0)
        return True

    def ready(self):
        if self.start:
            self.wait_started()
        args = ["doctor", "--ready", "--json"] + (["--launch-agents-dir", str(self.agents)] if self.agents else [])
        done = self.cli(*args, check=False)
        try:
            report = json.loads(done.stdout)
        except ValueError:
            raise SetupError("doctor --ready gave no report: %s" % (done.stderr or "").strip()[-400:])
        verdict = report.get("ready") or {}
        self.report = report
        self.record("ready", "ok" if verdict.get("ready") else "todo",
                    "READY" if verdict.get("ready") else "NOT READY: " + "; ".join(verdict.get("todo") or []))
        return bool(verdict.get("ready"))

    # -- run ---------------------------------------------------------------------------------------------------
    def run(self):
        if os.environ.get(SESSION_ENV):
            raise SetupError("setup is an owner command and is refused inside an employee session (%s is set)"
                             % SESSION_ENV)
        for step in STEPS[:-1]:
            try:
                getattr(self, step)()
            except SetupError as error:
                self.record(step, "failed", str(error))
                return {"ok": False, "steps": self.steps, "failed": step}
        from . import hire
        if hire.mark_done(self.home, timestamp()):  # D2c-3 GO condition 3: the owner's one step per hire is done
            self.record("hire", "done", "pending-hire entry cleared (%s)" % hire.HIRE_FILE)
        ready = self.ready()
        result = {"ok": ready, "steps": self.steps, "employee": self.identity["id"]}
        if self.adapter_name:
            result["adapter"] = {"label": self.adapter_label(), "channel": self.channel_name(),
                                 "source_prefix": self.prefix, "sender": self.owner, "key_file": str(self.key_path())}
        else:
            base, config = self.postern_paths()
            result["postern"] = {"dir": str(base), "config": str(config), "source_prefix": SOURCE_PREFIX,
                                 "sender": self.owner}
        if self.configured:
            result["brain_config"] = str(self.brain_config_path())
        return result


def add_parser(sub):
    p = sub.add_parser("setup", help="Distribution D2: one owner command from an empty home to a ready employee "
                       "(init, Postern channel, routines, worker + adapter launch agents, doctor --ready); "
                       "rerun to resume")
    p.add_argument("--owner", help="the owner's stable ID (humans.json default_human); required except with "
                   "--revoke-preset")
    p.add_argument("--name", help="employee name (new home only)")
    p.add_argument("--role", help="employee role (new home only)")
    p.add_argument("--purpose", default="")
    p.add_argument("--executor", help="Claude-CLI-compatible executable (default ~/.local/bin/claude, then PATH)")
    p.add_argument("--model", help="model name (default claude-opus-5-5); a name that is not claude-* runs through a "
                   "brain-config file for the --executor (D2b)")
    p.add_argument("--configured-claude", choices=("default", "full"),
                   help="use configured Claude even for claude-* models; full opts out of file-only boxing")
    p.add_argument("--brain-config-dir", help="where a non-claude --model's brain-config.json goes (default "
                   "~/.local/share/synthetics/brain/<id8>)")
    p.add_argument("--adapter", metavar="NAME", help="your own channel adapter instead of Postern (D2b): channel NAME, "
                   "source prefix NAME:")
    p.add_argument("--adapter-cmd", metavar="/ABS/EXECUTABLE", help="the adapter executable; arguments after -- are "
                   "passed before --home H --key-file K")
    p.add_argument("--daily-limit", type=float, default=0.0,
                   help="daily soft limit in USD-equivalent; default 0 (none, right for a subscription)")
    p.add_argument("--postern-dir", help="Postern inbox/outbox directory (default "
                   "~/.local/share/synthetics/postern/<id8>)")
    p.add_argument("--key-dir", default=DEFAULT_CHANNEL_DIR)
    p.add_argument("--launch-agents-dir", help="write plists here instead of ~/Library/LaunchAgents")
    p.add_argument("--no-start", action="store_true", help="write plists without starting them")
    p.add_argument("--reinstall", action="store_true", help="replace a worker/adapter plist whose arguments differ")
    p.add_argument("--preset", choices=list(PRESETS), help="D2c: after reading what it grants and answering yes "
                   "(default no), give this employee every delegable action while the host has one owner")
    p.add_argument("--revoke-preset", action="store_true", help="only retract this home's preset and stop")
    p.add_argument("--json", action="store_true")
    p.add_argument("adapter_args", nargs="*", help="after --: arguments for --adapter-cmd")


def _strip_dashdash(argv):
    argv = list(argv or ())
    return argv[1:] if argv[:1] == ["--"] else argv


def cli(args, home, out=None):
    out = out if out is not None else (None if args.json else sys.stdout)
    if args.revoke_preset:
        try:
            result = Setup(home, args.owner).revoke_preset()
        except SetupError as error:
            print("setup --revoke-preset failed: %s" % error, file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print("retracted: %s" % (", ".join(result["revoked"]) or "nothing (no preset)"))
            if result["no_longer_active"] != result["revoked"]:
                print("no longer active with it: %s" % ", ".join(x for x in result["no_longer_active"]
                                                                  if x not in result["revoked"]))
            print("only the owner can grant it again: %s" % authority.PRESET_CONFIRM)
        return 0
    if not args.owner:
        print("setup needs --owner", file=sys.stderr)
        return 2
    setup = Setup(home, args.owner, name=args.name, role=args.role, purpose=args.purpose, executor=args.executor,
                  model=args.model, daily_limit=args.daily_limit, postern_dir=args.postern_dir,
                  key_dir=args.key_dir, launch_agents_dir=args.launch_agents_dir, start=not args.no_start,
                  reinstall=args.reinstall, out=out, adapter=args.adapter, adapter_cmd=args.adapter_cmd,
                  adapter_args=_strip_dashdash(args.adapter_args),
                  brain_config_dir=args.brain_config_dir, preset=args.preset, configured_claude=args.configured_claude)
    result = setup.run()
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif result.get("adapter"):
        a = result["adapter"]
        print("your adapter %s feeds sender %r with a source starting %r; check the key and this install with: "
              "synthetics channel selftest --key-file %s" % (a["label"], a["sender"], a["source_prefix"], a["key_file"]))
    elif result["ok"] and setup.sign_in == readiness.OWNER_ONLY:
        print("Next: " + OWNER_ONLY_NOTE)
    elif result["ok"]:
        print(next_step(setup.home, setup.identity.get("name") or "the employee"))
    elif "failed" not in result and setup.start:
        print("Not ready yet. Fix what the last line names, then run this command again.")
    return 0 if result["ok"] else 1
