"""Owner-pinned installed policy. No environment or command line overrides."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import secrets
import tempfile
from pathlib import Path
import re

from . import steward_boot as boot, steward_live as live, steward_review as review
from .steward_boot import require


def layout(root, pins, data):
    """Parse only canonical JSON. Leave home availability checks to live._policy:
    an unavailable employee must not prevent the owner from stopping START.
    """
    pins = pins.copy()
    require(set(pins) == {"archive", "config", "release", "runtime", "executable"})
    require(pins["archive"] == str(root / ".synthetics-steward" / "release.zip"))
    require(0 < len(data) <= 65536 and hashlib.sha256(data).hexdigest() == pins["config"])
    cfg = json.loads(data.decode("ascii"))
    require(isinstance(cfg, dict) and review._json(cfg).encode("ascii") == data)
    require(set(cfg) == (set(pins) - {"config"}) | {"v", "generation", "manager", "homes", "scope"})
    require(type(cfg["v"]) is int and cfg["v"] == 1)
    require(all(cfg[k] == v for k, v in pins.items() if k != "config"))
    generation = cfg["generation"]
    require(isinstance(generation, str) and re.fullmatch("[a-f0-9]{32}", generation))
    require(isinstance(cfg["homes"], dict))
    homes = {}
    for person, name in cfg["homes"].items():
        require(re.fullmatch(review._EMPLOYEE, person))
        require(isinstance(name, str) and name.isprintable() and name.startswith("/")
                and not name.startswith("//") and ".." not in Path(name).parts
                and str(Path(name)) == name)
        homes[person] = Path(name)
    require(len(set(homes.values())) == len(homes))
    manager, scope = cfg["manager"], cfg["scope"]
    require(isinstance(manager, str) and manager in homes)
    require(isinstance(scope, list) and 2 <= len(scope) <= 16
            and all(isinstance(i, str) and i in homes for i in scope)
            and len(set(scope)) == len(scope))

    def verify_release():
        require(boot.installed(pins) == data)
        return pins["release"]

    return live.Install(homes[manager], homes, scope, generation, verify_release, pins["config"])


def prepare(root, source, data):
    """Derive final pins without touching disk. Never accept a supplied generation."""
    require(set(source) == {"archive", "config", "release", "runtime", "executable", "policy"})
    require(source["policy"].encode("ascii") == data
            and hashlib.sha256(data).hexdigest() == source["config"])
    cfg = json.loads(data.decode("ascii"))
    require(isinstance(cfg, dict) and set(cfg) == {"v", "manager", "homes", "scope"}
            and review._json(cfg).encode("ascii") == data)
    pins = {key: source[key] for key in ("release", "runtime", "executable")}
    pins["archive"] = str(root / ".synthetics-steward" / "release.zip")
    cfg.update(pins, generation=secrets.token_hex(16))
    final = review._json(cfg).encode("ascii")
    pins["config"] = hashlib.sha256(final).hexdigest()
    return pins, final, layout(root, pins, final)


def publish(path, data, mode, *, previous=None):
    """Private install directory only. Caller serializes rotations."""
    boot.private(path.parent)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        if previous is None:
            os.link(tmp, path)
        else:
            boot.read_pin(path, previous, 16 << 20, mode)
            os.replace(tmp, path)
            tmp = None
    finally:
        if tmp is not None:
            os.unlink(tmp)
    _sync_parent(path)
    boot.read_pin(path, hashlib.sha256(data).hexdigest(), len(data), mode)


def _sync_parent(path):
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


_NEXT = {
    None: {"publishing"},
    "publishing": {"disabled"},
    "disabled": {"loading", "unloading"},
    "loading": {"ready", "unloading"},
    "ready": {"unloading"},
    "unloading": {"retired"},
    "retired": {"publishing"},
}


class Journal:
    """Last durable checkpoint, not authority to enable or proof of job state."""

    def __init__(self, folder, fresh):
        self.path = folder / "lifecycle.json"
        self.current = self.digest = None
        if fresh:
            return
        require(os.path.lexists(self.path))
        before = review._safe(self.path)
        require(0 < before.st_size <= 65536)
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            require(os.fstat(fd) == before)
            raw = f.read(65537)
        self.digest = hashlib.sha256(raw).hexdigest()
        boot.read_pin(self.path, self.digest, 65536, 0o600)
        obj = json.loads(raw.decode("ascii"))
        require(isinstance(obj, dict) and set(obj) == {"v", "phase", "pins", "previous"}
                and review._json(obj).encode("ascii") == raw
                and type(obj["v"]) is int and obj["v"] == 1
                and isinstance(obj["phase"], str) and obj["phase"] in _NEXT)
        self._validate(obj["pins"])
        if obj["previous"] is not None:
            self._validate(obj["previous"])
            require(obj["previous"]["config"] != obj["pins"]["config"])
        self.current = obj

    def _validate(self, pins):
        require(isinstance(pins, dict)
                and set(pins) == {"config", "release", "archive", "runtime", "executable"}
                and all(isinstance(value, str) for value in pins.values())
                and pins["archive"] == str(self.path.with_name("release.zip"))
                and Path(pins["executable"]).is_absolute()
                and all(re.fullmatch("[0-9a-f]{64}", pins[k])
                        for k in ("config", "release", "runtime")))

    def mark(self, phase, pins):
        self._validate(pins)
        old = self.current or {}
        require(phase in _NEXT[old.get("phase")])
        if phase == "publishing":
            previous = old.get("pins")
            require(not previous or pins["config"] != previous["config"])
        else:
            require(pins == old["pins"])
            previous = old["previous"]
        raw = review._json(dict(v=1, phase=phase, pins=pins, previous=previous)).encode("ascii")
        require(len(raw) <= 65536)
        publish(self.path, raw, 0o600, previous=self.digest)
        self.digest = hashlib.sha256(raw).hexdigest()
        self.current = json.loads(raw)


@contextmanager
def lifecycle(root):
    """Owner only. Keep lock inode across uninstall; never block emergency stop."""
    require("SYNTHETICS_SESSION_RUN" not in os.environ and review._actor()["owner"])
    folder = root / ".synthetics-steward"
    folder.mkdir(mode=0o700, exist_ok=True)
    boot.private(folder)
    path = folder / "lifecycle.lock"
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fresh = not os.path.lexists(path)
    if fresh:
        require(not any(os.path.lexists(folder / name) for name in (
            "live.sqlite3", "config.json", "release.zip", "lifecycle.json", "steward-live")))
        flags |= os.O_CREAT | os.O_EXCL
    else:
        review._safe(path)
    fd = os.open(path, flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(os.path.samestat(os.fstat(fd), review._safe(path)))
        yield Journal(folder, fresh)
    finally:
        os.close(fd)


_USAGE = """steward-live (exact arguments, in order):
  submit ARTIFACT SHA256 --all-contributors-listed --consent-to-automated-notices
  show ID
  approve ID REVIEW_DIGEST --reviewed-provenance-and-effects
  revoke ID REVIEW_DIGEST
  queue ID REVIEW_DIGEST
Owner:
  status
  stop
  uninstall
  reconcile ID REVIEW_DIGEST --inspected-target-and-audit
Notices go from the submitter's home to the submitter and manager.
Stop blocks new starts; it does not cancel an in-flight action."""


def command(installed, argv):
    """Explicit allowlist: internal ledger verbs aren't installed commands."""
    action, rest = (argv[0], argv[1:]) if argv else (None, [])
    if action == "status" and not rest:
        return live.status(installed)
    if action == "stop" and not rest:
        return live.decide(installed, "stop")
    if action == "show" and len(rest) == 1:
        return live.decide(installed, "show", id=rest[0])
    if len(rest) >= 2:
        first, second, *flags = rest
        if action == "submit" and flags == ["--all-contributors-listed",
                                            "--consent-to-automated-notices"]:
            return live.decide(installed, "submit", artifact=first, digest=second,
                               listed=True, consent=True)
        request = dict(id=first, review_digest=second)
        if action in ("queue", "revoke") and not flags:
            return live.decide(installed, action, **request)
        if action == "approve" and flags == ["--reviewed-provenance-and-effects"]:
            return live.decide(installed, "approve", reviewed=True, **request)
        if action == "reconcile" and flags == ["--inspected-target-and-audit"]:
            return live.decide(installed, "reconcile", checked=True, **request)
    return dict(error="usage", usage=_USAGE, audited=False)


def entry(mode, pins, data):
    """Called after isolated bootstrap verification. Never print raw exceptions."""
    import sys

    try:
        root = live._root()
        if mode == "install":
            result = interactive(Agent(root, launchctl), pins, data)
        else:
            installed = layout(root, pins, data)
            if mode == "service":
                from . import steward_service
                return int("error" in steward_service.tick(installed))
            require(mode == "command")
            if sys.argv[1:] == ["uninstall"]:
                result = uninstall(Agent(root, launchctl), pins)
            else:
                result = command(installed, sys.argv[1:])
    except (Exception, KeyboardInterrupt):
        result = dict(error="command_unconfirmed", recovery=(
            "Do not assume disabled. Inspect steward-live status; stop to prevent new starts. "
            "Check in-flight effects and reconcile uncertainty before uninstall. "
            "If unavailable, use the emergency instructions in docs/steward.md."))
    if result.get("error") == "usage":
        print(_USAGE, file=sys.stderr)
    else:
        print(review._json(result))
    return 1 if "error" in result else 0


def _wrapper(pins):
    import shlex
    return ('#!/bin/sh\nexec ' + shlex.join(boot.argv("command", pins)) + ' "$@"\n').encode()


def stage(journal, prepared, payload):
    """Under lifecycle lock after confirming job and plist absent. Never enable."""
    pins, data, _ = prepared
    folder = journal.path.parent
    root = folder.parent
    require(root == live._root())
    new = layout(root, pins, data)
    require(0 < len(payload) <= 16 << 20 and hashlib.sha256(payload).hexdigest() == pins["release"])
    previous = {}
    wrapper_digest = None
    kwargs = {}
    archive, config, wrapper = (folder / n for n in ("release.zip", "config.json", "steward-live"))
    if journal.current:
        require(journal.current["phase"] == "retired")
        previous = journal.current["pins"].copy()
        old = layout(root, previous, boot.installed(previous))
        wrapper_digest = hashlib.sha256(_wrapper(previous)).hexdigest()
        boot.read_pin(wrapper, wrapper_digest, 1 << 20, 0o500)
        state = live.decide(old, "status")
        require(state.get("status") == "stopped" and not state["in_flight"])
        kwargs["previous"] = old.generation
    else:
        require(not any(os.path.lexists(p) for p in (archive, config, wrapper, folder / "live.sqlite3")))

    journal.mark("publishing", pins)
    publish(archive, payload, 0o400, previous=previous.get("release"))
    publish(config, data, 0o600, previous=previous.get("config"))
    publish(wrapper, _wrapper(pins), 0o500, previous=wrapper_digest)
    new.verify_release()
    outcome = live.decide(new, "rotate" if previous else "install", **kwargs)
    require(outcome == dict(status="disabled", audited=True))
    journal.mark("disabled", pins)
    return new


def launchctl(*args):
    import subprocess
    # Do not collect the GUI domain dump.
    capture = args[0] == "print" and args[1].endswith("/" + Agent.label)
    check = subprocess.run(["/bin/launchctl", *args], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5, cwd="/", env={})
    return check.returncode, (check.stdout or b"").decode("utf-8")


class Agent:
    label = "com.synthetics.steward.v1"

    def __init__(self, root, ctl):
        self.root = root
        self.ctl = ctl
        self.domain = "gui/%d" % os.getuid()
        self.target = self.domain + "/" + self.label
        self.path = root / "Library" / "LaunchAgents" / (self.label + ".plist")

    def _probe(self):
        import stat
        require(self.root == live._root())
        for directory in (self.path.parent.parent, self.path.parent):
            info = directory.lstat()
            require(directory.resolve(strict=True) == directory and stat.S_ISDIR(info.st_mode)
                    and info.st_uid == os.geteuid() and not info.st_mode & 0o022)
        require(self.ctl("print", self.domain)[0] == 0)
        rc, output = self.ctl("print", self.target)
        if rc == 113:  # launchctl: service not found; never infer from generic failure
            return None
        require(rc == 0)
        return output

    def absent(self):
        require(self._probe() is None and not os.path.lexists(self.path))

    def _job(self, pins):
        # One line per argument for exact comparison with launchctl print.
        argv = boot.argv("service", pins)
        argv[-1] = "exec(" + ascii(argv[-1]) + ")"
        return dict(Label=self.label, ProgramArguments=argv, WorkingDirectory="/",
                    RunAtLoad=True, StartInterval=30)

    def _bytes(self, pins):
        import plistlib
        return plistlib.dumps(self._job(pins))

    def _check(self, pins, output):
        import stat
        info = self.path.lstat()
        data = self._bytes(pins)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                and info.st_size == len(data))
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            require(os.fstat(fd) == info and f.read(len(data) + 1) == data)
        if output is None:
            return
        lines = [s.strip() for s in output.splitlines()]
        argv = self._job(pins)["ProgramArguments"]
        require(lines and lines[0] == self.target + " = {")
        for key, expected in (("path", str(self.path)), ("program", argv[0]), ("arguments", "{")):
            prefix = key + " = "
            require([s for s in lines if s.startswith(prefix)] == [prefix + expected])
        start = lines.index("arguments = {") + 1
        require(lines[start:start + len(argv) + 1] == argv + ["}"])

    def verify(self, pins):
        output = self._probe()
        require(output is not None)
        self._check(pins, output)

    def load(self, journal):
        pins = journal.current["pins"]
        self.absent()
        boot.installed(pins)
        journal.mark("loading", pins)
        # Build privately, then publish exclusively into a possibly 0755 directory.
        with tempfile.TemporaryDirectory(dir=str(journal.path.parent)) as tmp:
            source = Path(tmp) / self.path.name
            publish(source, self._bytes(pins), 0o600)
            os.link(source, self.path)
        _sync_parent(self.path)
        self._check(pins, None)
        require(self.ctl("bootstrap", self.domain, str(self.path))[0] == 0)
        self.verify(pins)

    def remove(self, pins, wait=5):
        import time
        output = self._probe()
        if output is None and not os.path.lexists(self.path):
            return
        self._check(pins, output)
        if output is not None:
            require(self.ctl("bootout", self.target)[0] == 0)
            deadline = time.monotonic() + wait
            while self._probe() is not None:
                require(time.monotonic() < deadline)
                time.sleep(0.2)
        self._check(pins, None)
        self.path.unlink()
        _sync_parent(self.path)
        self.absent()


def _pause(deadline):
    import time
    require(time.monotonic() < deadline)
    time.sleep(0.2)


def _retire(agent, journal, pins, wait):
    import time
    from contextlib import ExitStack
    from . import steward_runner

    require(journal.current and journal.current["pins"] == pins
            and journal.current["phase"] in {"loading", "ready", "disabled", "unloading"})
    installed = layout(agent.root, pins, boot.installed(pins))
    require(live.decide(installed, "stop").get("status") == "stopped")
    deadline = time.monotonic() + wait
    while True:
        with ExitStack() as stack:
            try:
                steward_runner._service(stack, agent.root)
            except review.Refusal as exc:
                if str(exc) != "service_busy":
                    raise
            else:
                state = live.status(installed)
                require(state.get("status") == "stopped")
                if not state["in_flight"]:
                    if journal.current["phase"] != "unloading":
                        journal.mark("unloading", pins)
                    agent.remove(pins)
                    journal.mark("retired", pins)
                    result = dict(status="retired")
                    if any(n["delivery"] != "delivered" for n in state["notices"]):
                        result["warning"] = "Outstanding notices; inspect steward-live status."
                    return result
        _pause(deadline)


def uninstall(agent, pins, wait=15):
    with lifecycle(agent.root) as journal:
        return _retire(agent, journal, pins, wait)


def verify_cycle(agent, source, data, payload, wait=38):
    """Exercise service twice under different pins. Return disabled, never enable."""
    import time

    agent.absent()
    with lifecycle(agent.root) as journal:
        service = journal.path.parent / "service"
        if not journal.current:
            service.mkdir(mode=0o700, exist_ok=True)
            _sync_parent(service)
        boot.private(service)
        for attempt in range(2):
            agent.absent()
            prepared = prepare(agent.root, source, data)
            pins = prepared[0]
            installed = stage(journal, prepared, payload)
            agent.load(journal)
            deadline = time.monotonic() + wait
            while True:
                state = live.decide(installed, "status")
                require(state.get("status") == "disabled" and not state["in_flight"])
                if state["canary"] == installed.generation:
                    break
                _pause(deadline)
            agent.verify(pins)
            if not attempt:
                _retire(agent, journal, pins, wait)
        journal.mark("ready", pins)
        return pins, installed


def interactive(agent, source, data):
    import sys

    require(sys.stdin.isatty() and sys.stdout.isatty() and review._actor()["owner"])
    payload = boot.verify(source, source=True)
    prepare(agent.root, source, data)
    risk = "Audit and accident protection only; no same-account isolation."
    print("Root via Board: install or rotate Steward for two-review meetings.mkdir only.")
    print(risk)
    print("Policy:", data.decode("ascii"))
    print("Release:", source["release"], "Python:", ascii(source["executable"]), source["runtime"])
    print("GUI job:", agent.label, "every 30 seconds; action timeout 30 seconds.")
    print("Target:", ascii(str(agent.root / "Synthetics-meetings")))
    print("Automated notices from submitter to submitter and manager; local status is authoritative.")
    print("Two disabled service checks with rotation. No automatic enable.")
    print("Use ~/.synthetics-steward/steward-live with status, stop or uninstall.")
    print("Stop prevents new starts only. Uninstall retains ledger, audit and target.")
    if input("Type INSTALL to proceed: ") != "INSTALL":
        return dict(error="cancelled")

    pins, installed = verify_cycle(agent, source, data, payload)
    print("Disabled service checks passed.", risk)
    if input("Type ENABLE to allow reviewed meetings actions: ") != "ENABLE":
        return dict(error="not_enabled", recovery="Check steward-live status and uninstall.")
    with lifecycle(agent.root) as journal:
        require(journal.current and journal.current["phase"] == "ready"
                and journal.current["pins"] == pins)
        agent.verify(pins)
        boot.read_pin(journal.path.with_name("steward-live"),
                      hashlib.sha256(_wrapper(pins)).hexdigest(), 1 << 20, 0o500)
        result = live.decide(installed, "enable")
        require(result.get("status") == "enabled")
        return result
