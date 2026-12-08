"""Distribution D2: `synthetics setup`, one owner command from an empty home to "ready" (reviews/distribution P0.md
§4, Codex rulings event-3f4b2803 / event-cf6e2325).

Each step checks before it acts, so a rerun resumes where the last one stopped and a finished install is a no-op.
Every action runs the existing owner CLI (`python -m synthetics --home H ...`) as a child process with no session
environment, so setup gains no authority that the separate commands lack, and a session cannot run setup at all.

Steps:
  preflight  python >= 3.9; the executor answers --version/--help with every flag the brain passes (readiness)
  employee   init --human OWNER --human-channel postern: (skipped when the home already has its employee)
  channel    channel provision postern-<id8> --route OWNER (idempotent) and the Postern config + inbox dir
  routines   routine seed --kinds dream,hourly-check (idempotent)
  worker     worker install --runtime-config --daily-limit 0 --limit-notify OWNER (RunAtLoad + KeepAlive)
  adapter    adapter install com.synthetics.adapter.postern-<id16> -- python -m synthetics postern run --config C
  ready      doctor --ready (exit 0 only when ready)

A worker or adapter plist that already exists with different arguments is never rewritten silently: the step fails
and names `--reinstall`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from . import install, readiness
from .store import DEFAULT_CHANNEL_DIR, SESSION_ENV

STEPS = ("preflight", "employee", "channel", "routines", "worker", "adapter", "ready")
ROUTINE_KINDS = "dream,hourly-check"
SOURCE_PREFIX = "postern:"
MIN_PYTHON = (3, 9)
START_WAIT = 60.0
OWNER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}")


class SetupError(ValueError):
    pass


def _id8(identity_id, n=8):
    return hashlib.sha256(identity_id.encode()).hexdigest()[:n]


def _child_env():
    """The owner path: no session variables, whatever the caller's shell carried."""
    env = dict(os.environ)
    for key in [k for k in env if k.startswith("SYNTHETICS_SESSION")] + [SESSION_ENV]:
        env.pop(key, None)
    return env


class Setup:
    def __init__(self, home, owner, name=None, role=None, purpose="", executor=None, model=None,
                 daily_limit=0.0, postern_dir=None, key_dir=DEFAULT_CHANNEL_DIR, launch_agents_dir=None,
                 start=True, reinstall=False, python=None, runner=None, out=None):
        self.home = Path(home).expanduser().resolve()
        self.owner = owner
        self.name, self.role, self.purpose = name, role, purpose or ""
        self.executor, self.model = executor, model
        self.daily_limit = float(daily_limit)
        self.postern_dir = Path(postern_dir).expanduser().resolve() if postern_dir else None
        self.key_dir = key_dir
        self.agents = Path(launch_agents_dir).expanduser().absolute() if launch_agents_dir else None
        self.start, self.reinstall = start, reinstall
        self.python = str(Path(python or sys.executable).absolute())
        self.runner = runner or subprocess.run
        self.out = out
        self.identity = None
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
        return "postern-" + _id8(self.identity["id"])

    def adapter_label(self):
        return install.ADAPTER_PREFIX + "postern-" + _id8(self.identity["id"], 16)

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
        if self.model is not None and not re.fullmatch(r"claude-[a-z0-9.-]+", self.model):
            raise SetupError("model %r is not a claude-* name; a non-claude model needs a brain-config, which is the "
                             "next slice (D2b); D1 `doctor --executor-probe --probe-model NAME` reports its route"
                             % self.model)
        try:
            self.executor = install.resolve_claude(self.executor)
        except ValueError as error:
            raise SetupError(str(error))
        probe = readiness.executor_probe(self.executor)
        if not probe["ok"]:
            raise SetupError("executor %s failed the probe: %s" % (
                self.executor, probe.get("error") or "missing flags " + ", ".join(probe["missing_flags"])))
        self.record("preflight", "ok", "python %d.%d, executor %s (%s)" % (sys.version_info[:2] + (
            self.executor, (probe.get("version") or "?").strip()[:60])))

    def employee(self):
        self.identity = self._read_identity()
        if self.identity is not None:
            from . import capture
            default = capture.default_human(self.home)
            if default != self.owner:
                raise SetupError("%s already has employee %s whose owner is %r, not %r; setup never rewrites "
                                 "humans.json" % (self.home, self.identity.get("name"), default, self.owner))
            self.record("employee", "already", "%s (%s)" % (self.identity.get("name"), self.identity["id"]))
            return
        if not self.name or not self.role:
            raise SetupError("a new employee needs --name and --role")
        self.cli("init", "--name", self.name, "--role", self.role, "--purpose", self.purpose,
                 "--human", self.owner, "--human-channel", SOURCE_PREFIX)
        self.identity = self._read_identity()
        if self.identity is None:
            raise SetupError("init reported success but %s has no identity" % self.home)
        self.record("employee", "done", "%s (%s), owner %s" % (self.name, self.identity["id"], self.owner))

    def channel(self):
        name = self.channel_name()
        listed = json.loads(self.cli("channel", "list").stdout or "[]")
        channels = listed.get("channels", listed) if isinstance(listed, dict) else listed
        mine = [c for c in channels if c.get("id") == name]
        key = Path(os.path.expanduser(self.key_dir)) / (name + ".key")
        state = "already" if mine and self.owner in (mine[0].get("routes") or []) and key.exists() else "done"
        if state == "done":
            self.cli("channel", "provision", name, "--source-prefix", SOURCE_PREFIX, "--route", self.owner,
                     "--home", self.home, "--key-dir", self.key_dir)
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

    def worker(self):
        label = install.worker_label(self.identity)
        flags = ["--claude", self.executor] + (["--model", self.model] if self.model else []) + [
            "--daily-limit", "%g" % self.daily_limit, "--limit-notify", self.owner, "--runtime-config"]
        expected = install.worker_argv(self.home, self.executor, self.model, 100.0, 600.0, 2.0, self.daily_limit,
                                       self.owner, (), True, python=self.python)
        self._install("worker", label, ["worker", "install"] + flags, expected)

    def adapter(self):
        label = self.adapter_label()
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
        ready = self.ready()
        base, config = self.postern_paths()
        return {"ok": ready, "steps": self.steps, "employee": self.identity["id"],
                "postern": {"dir": str(base), "config": str(config), "source_prefix": SOURCE_PREFIX,
                            "sender": self.owner}}


def add_parser(sub):
    p = sub.add_parser("setup", help="Distribution D2: one owner command from an empty home to a ready employee "
                       "(init, Postern channel, routines, worker + adapter launch agents, doctor --ready); "
                       "rerun to resume")
    p.add_argument("--owner", required=True, help="the owner's stable ID (humans.json default_human)")
    p.add_argument("--name", help="employee name (new home only)")
    p.add_argument("--role", help="employee role (new home only)")
    p.add_argument("--purpose", default="")
    p.add_argument("--executor", help="Claude-CLI-compatible executable (default ~/.local/bin/claude, then PATH)")
    p.add_argument("--model", help="claude-* model (default claude-opus-5-5)")
    p.add_argument("--daily-limit", type=float, default=0.0,
                   help="daily soft limit in USD-equivalent; default 0 (none, right for a subscription)")
    p.add_argument("--postern-dir", help="Postern inbox/outbox directory (default "
                   "~/.local/share/synthetics/postern/<id8>)")
    p.add_argument("--key-dir", default=DEFAULT_CHANNEL_DIR)
    p.add_argument("--launch-agents-dir", help="write plists here instead of ~/Library/LaunchAgents")
    p.add_argument("--no-start", action="store_true", help="write plists without starting them")
    p.add_argument("--reinstall", action="store_true", help="replace a worker/adapter plist whose arguments differ")
    p.add_argument("--json", action="store_true")


def cli(args, home, out=None):
    out = out if out is not None else (None if args.json else sys.stdout)
    setup = Setup(home, args.owner, name=args.name, role=args.role, purpose=args.purpose, executor=args.executor,
                  model=args.model, daily_limit=args.daily_limit, postern_dir=args.postern_dir,
                  key_dir=args.key_dir, launch_agents_dir=args.launch_agents_dir, start=not args.no_start,
                  reinstall=args.reinstall, out=out)
    result = setup.run()
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif result.get("postern"):
        p = result["postern"]
        print("talk to the employee: write JSON lines with sender %r and a source starting %r into %s/inbox; "
              "replies appear in %s/outbox (docs/postern.md)" % (p["sender"], p["source_prefix"], p["dir"], p["dir"]))
    return 0 if result["ok"] else 1
