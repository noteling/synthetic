"""`synthetics desk setup | code | remove`: the owner's one command to put the Desk app on this Mac's employees.

It writes the same enrollment the service already checks (desk_enrollment.py, chat_history._grant): one pinned list
of homes in ROOT/answer-desk, one key per home, one desk-chat.json in each home. Nothing here answers a request, so
every owner, session and permission check stays where it was.

Setup converges instead of stopping halfway: what a home had before is saved first, then a `maintenance` marker makes
the service refuse everyone until the last file is in place. A run that was cut is finished by running it again.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import http.client
import json
import os
import plistlib
import re
import secrets
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import answer_desk as desk, capture, desk_enrollment, desk_policy, lookout, service
from .store import SESSION_ENV, Store, read_credential_file

RECORD = "setup.json"      # ours: the port, and what each home's desk-chat.json was before
MANIFEST = "enrollment.json"
MARKER = "maintenance"
NO_KEY = "no-legacy-key"   # an enrolled service resolves keys by home; it never uses the older shared one
POLICY = "desk-chat.json"
READER = "desk-owner-v1"
LABEL = "com.synthetics.desk."
START_WAIT = 60.0
LOG_LIMIT = 64 * 1024


class SetupError(ValueError):
    pass


def command():
    """The command as this owner can type it: pip's script folder is often not on the PATH."""
    return "synthetics desk" if Path(sys.argv[0]).name == "synthetics" else "python3 -m synthetics desk"


def refuse_in_session(what):
    if os.environ.get(SESSION_ENV):
        raise SetupError("desk %s is the owner's own command and is refused inside an employee session (%s is set). "
                         "Run it in your own Terminal." % (what, SESSION_ENV))


# ---------------------------------------------------------------- the service at login


class Agent:
    """The user's own launch agent for one root. Never a system service: same account, no added rights."""

    def __init__(self, root, folder=None):
        self.root = Path(root)
        self.folder = Path(folder) if folder else Path.home() / "Library" / "LaunchAgents"
        self.label = LABEL + hashlib.sha256(os.fsencode(str(self.root))).hexdigest()[:16]
        self.path = self.folder / (self.label + ".plist")
        self.logs = self.root / "answer-desk" / "logs"

    @staticmethod
    def _launchctl(*args):
        return subprocess.run(["/bin/launchctl", *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=30).returncode

    def _target(self):
        return "gui/%d/%s" % (os.getuid(), self.label)

    def loaded(self):
        return self._launchctl("print", self._target()) == 0

    def stop(self):
        if not self.loaded():
            return
        self._launchctl("bootout", self._target())
        deadline = time.monotonic() + 40  # launchd can finish after bootout returns
        while self.loaded():
            if time.monotonic() > deadline:
                raise SetupError("The Desk service didn't stop. Run the same command again.")
            time.sleep(.1)

    def start(self):
        argv = [str(Path(sys.executable).absolute()), "-m", "synthetics", "desk", "serve", "--root", str(self.root)]
        service.write_launch_agent(self.label, argv, self.root / "answer-desk", self.logs, self.folder,
                                   keep_alive="on-failure",
                                   environment={"HOME": str(Path.home()), "PYTHONPATH": desk.PACKAGE_ROOT})
        if self._launchctl("bootstrap", "gui/%d" % os.getuid(), str(self.path)) != 0:
            raise SetupError("macOS refused to start the Desk service. Check that it isn't switched off in System "
                             "Settings > General > Login Items, then run the same command again.")

    def delete(self):
        self.stop()
        try:
            service._managed_plist(self.path)
        except FileNotFoundError:
            return
        self.path.unlink()


def installed_roots(folder=None):
    """Roots that this command already set up, from its own launch agents."""
    folder = Path(folder) if folder else Path.home() / "Library" / "LaunchAgents"
    found = set()
    for argv in _plist_arguments(folder, LABEL):
        if argv[1:6] == ["-m", "synthetics", "desk", "serve", "--root"] and len(argv) == 7:
            found.add(Path(argv[6]))
    return sorted(found)


def worker_roots(folder=None):
    """Folders holding the homes of installed workers, for employees kept outside ~/.synthetics."""
    folder = Path(folder) if folder else Path.home() / "Library" / "LaunchAgents"
    found = set()
    for argv in _plist_arguments(folder, "com.synthetics.worker."):
        if "--home" in argv[:-1]:
            found.add(Path(argv[argv.index("--home") + 1]).parent)
    return sorted(found)


def _plist_arguments(folder, prefix):
    for path in sorted(folder.glob(prefix + "*.plist")):
        try:
            argv = plistlib.loads(path.read_bytes()).get("ProgramArguments")
        except (OSError, ValueError, AttributeError, plistlib.InvalidFileException):
            continue
        if isinstance(argv, list) and all(isinstance(item, str) for item in argv):
            yield argv


def port_free(port):
    """Same address and reuse option as the server's own bind."""
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((desk.BIND, port))
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                return False
            raise
    return True


def answering(port):
    connection = http.client.HTTPConnection(desk.BIND, port, timeout=5)
    try:
        connection.request("GET", "/pair")
        reply = connection.getresponse()
        return reply.status == 200 and b"Answer desk" in reply.read()
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


# ---------------------------------------------------------------- which employees


@dataclass(frozen=True)
class Person:
    home: Path
    employee: str
    name: str
    owner: str


def _identity(home):
    from .sqlro import connect_ro
    conn = connect_ro(home / "state.sqlite3")
    try:
        (key, raw), = conn.execute("SELECT id,data FROM identity")
    finally:
        conn.close()
    value = json.loads(raw)
    if value["id"] != key or not re.fullmatch("employee-[0-9a-f]{32}", key):
        raise ValueError
    return key, str(value.get("name") or home.name)


def people(root):
    """(employees with an owner, {folder: why it is left out}). Reads only."""
    found, skipped = [], {}
    retired = {key for key, person in lookout.company(root)["people"].items() if person.get("retired")}
    try:
        children = sorted(Path(root).iterdir())
    except OSError:
        return found, skipped
    for home in children:
        if home.is_symlink() or not (home / "state.sqlite3").is_file():
            continue
        try:
            employee, name = _identity(home)
            humans = capture.humans(home)
        except Exception:  # noqa: BLE001 - one unreadable home must not hide the others
            skipped[home.name] = "its files couldn't be read"
            continue
        owner = humans["default_human"]
        if employee in retired:
            skipped[home.name] = "retired"
        elif not desk.SLUG.fullmatch(home.name):
            skipped[home.name] = "Desk can't use this folder name"
        elif not owner or owner not in humans["senders"]:
            skipped[home.name] = "its humans.json doesn't name an owner"
        else:
            found.append(Person(home, employee, name, owner))
    return found, skipped


def choose_owner(found, human):
    owners = sorted({p.owner for p in found})
    if human is None:
        if len(owners) > 1:
            raise SetupError("These employees have different owners: %s. Say which one is you: %s setup --human ID"
                             % (", ".join(owners), command()))
        human, = owners
    if human not in owners:
        raise SetupError("No employee here has the owner %s." % human)
    return human


# ---------------------------------------------------------------- what is there, what is wanted


@dataclass
class Plan:
    root: Path
    human: str
    people: list
    skipped: dict
    rows: list
    keys: dict
    generation: str
    record: dict
    old: dict
    changed: bool
    added: list = field(default_factory=list)
    dropped: list = field(default_factory=list)

    @property
    def manifest(self):
        return dict(v=2, human=self.human, generation=self.generation, homes=self.rows)


def _policy(row, human, generation):
    return dict(employee=row["employee"], human=human, reader=READER, compose=True, connectors={READER: "Desk"},
                owner_questions=True, owner_answers=True,
                enrollment=dict(slot=row["slot"], generation=generation, digest=row["digest"]))


def _kept_key(state, row):
    try:
        return Store.credential_hash(read_credential_file(state / row["slot"])) == row["digest"]
    except (OSError, ValueError):
        return False


def _enrolled(policy, generation):
    """True for a policy this setup wrote: only then may it be replaced or taken back."""
    enrollment = (policy or {}).get("enrollment")
    return isinstance(enrollment, dict) and enrollment.get("generation") == generation


def make_plan(root, human=None):
    root = Path(root)
    state = root / "answer-desk"
    if state.is_symlink():
        raise SetupError("%s is a link, not a folder. Nothing was changed." % state)
    record = desk._read_private(state / RECORD)
    if record is None and ((state / "controller.json").exists() or (state / MANIFEST).exists()):
        raise SetupError("Desk was already set up here in another way. Nothing was changed.")
    record = record or dict(v=1, homes={})
    old = desk._read_private(state / MANIFEST) or {}
    found, skipped = people(root)
    if not found:
        raise SetupError("No employees with an owner were found in %s. If yours are in another folder, name it: "
                         "%s setup --root FOLDER" % (root, command()))
    human = choose_owner(found, human or old.get("human"))
    for person in found:
        if person.owner != human:
            skipped[person.home.name] = "its owner is %s" % person.owner
    chosen = [p for p in found if p.owner == human]
    generation = record.get("generation") or secrets.token_hex(16)
    before = {row["home"]: row for row in old.get("homes") or []}
    rows, keys, same = [], {}, True
    for person in chosen:
        row = before.get(person.home.name)
        if not row or row["employee"] != person.employee or not _kept_key(state, row):
            key = secrets.token_hex(32)
            row = dict(home=person.home.name, employee=person.employee, slot=secrets.token_hex(16),
                       digest=Store.credential_hash(key), owner_questions=True)
            keys[row["slot"]] = key
        rows.append(row)
        if desk._read_private(person.home / POLICY) != _policy(row, human, generation):
            same = False
    plan = Plan(root, human, chosen, skipped, rows, keys, generation, record, old, True)
    plan.added = [p.name for p in chosen if p.home.name not in before]
    plan.dropped = sorted(set(before) - {p.home.name for p in chosen})
    plan.changed = not same or old != plan.manifest or (state / MARKER).exists()
    return plan


# ---------------------------------------------------------------- changing files; the service is stopped


def _write_text(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(text)


def _restore(root, record, name):
    """Put back what the home had. A file someone changed to something else since is theirs: leave it."""
    saved = record["homes"].get(name)
    path = root / name / POLICY
    if saved is None or not path.parent.is_dir() or not _enrolled(desk._read_private(path), record["generation"]):
        return
    if saved["prior"] is None:
        path.unlink()
        return
    tmp = path.with_name(path.name + ".restore")
    _write_text(tmp, saved["prior"])
    os.chmod(tmp, saved["mode"])
    os.replace(tmp, path)


def _save(state, record):
    desk._write_private(state / RECORD, record)


def _end_logins(state):
    for name in ("sessions.json", "pairing.json"):
        (state / name).unlink(missing_ok=True)


def apply(plan, port):
    root, record = plan.root, plan.record
    state = desk.state_dir(root)
    with desk._locked(root):
        record.update(generation=plan.generation, port=port)
        for person in plan.people:
            path = person.home / POLICY
            if _enrolled(desk._read_private(path), plan.generation):
                continue
            try:
                record["homes"][person.home.name] = dict(prior=path.read_text(encoding="utf-8"),
                                                         mode=stat.S_IMODE(path.stat().st_mode))
            except FileNotFoundError:
                record["homes"][person.home.name] = dict(prior=None, mode=None)
        _save(state, record)
        _write_text(state / MARKER, "setup")
        _end_logins(state)
        _write_text(state / NO_KEY, "")
        for slot, key in plan.keys.items():
            _write_text(state / slot, key)
        for row in plan.rows:
            desk._write_private(root / row["home"] / POLICY, _policy(row, plan.human, plan.generation))
        wanted = {row["home"] for row in plan.rows}
        for name in sorted(set(record["homes"]) - wanted):
            _restore(root, record, name)
        desk._write_private(state / MANIFEST, plan.manifest)
        for name in set(record["homes"]) - wanted:
            del record["homes"][name]
        _save(state, record)
        _drop_keys(state, {row["slot"] for row in plan.rows})
        (state / MARKER).unlink()
    desk_enrollment.load(root, pin(root))


def _drop_keys(state, keep=frozenset()):
    """By name, not from the manifest: a run that was cut can leave keys no manifest lists."""
    for path in state.iterdir():
        if re.fullmatch("[0-9a-f]{32}", path.name) and path.name not in keep:
            path.unlink()


def pin(root):
    return hashlib.sha256((Path(root) / "answer-desk" / MANIFEST).read_bytes()).hexdigest()


# ---------------------------------------------------------------- the owner's commands


@contextmanager
def _one_at_a_time(root):
    fd = os.open(desk.state_dir(root) / "setup.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SetupError("Another Desk setup is running. Wait for it to finish.") from None
        yield
    finally:
        os.close(fd)


def _ask(prompt):
    if not sys.stdin.isatty():
        raise SetupError("Run this in your own Terminal: it asks you to confirm.")
    sys.stdout.write(prompt)
    sys.stdout.flush()
    return sys.stdin.readline()


def notice(plan, port):
    first = not plan.old
    lines = ["Synthetics Desk setup", "", "Owner: %s" % plan.human,
             "Employees in %s: %s" % (plan.root, ", ".join(p.name for p in plan.people))]
    if not first:
        if plan.added:
            lines.append("New: %s" % ", ".join(plan.added))
        if plan.dropped:
            lines.append("No longer in Desk: %s" % ", ".join(plan.dropped))
    lines += ["Left out: %s (%s)" % item for item in sorted(plan.skipped.items())]
    lines += ["", "Once you connect the Desk app, it can:",
              "  - read your direct chats with these employees and send messages as you",
              "  - show the questions they have open for you, with their full text",
              "  - send your answers to those questions (approvals can't be answered in Desk)", ""]
    if first:
        lines += ["Setup changes one settings file per employee (desk-chat.json) and starts a",
                  "background service when you log in. Only this Mac can reach it (%s:%d)." % (desk.BIND, port),
                  "Slack and your other channels stay as they are."]
    else:
        lines += ["The Desk app will ask for a new code, because the list of employees or",
                  "their Desk settings changed."]
    return "\n".join(lines + ["To undo this later: %s remove" % command(), ""])


def _connected(root):
    """True while an app holds a login for exactly this list of employees."""
    now = pin(root)
    try:
        sessions = desk._sessions(root, time.time())
    except desk.Unavailable:
        return False
    return any(isinstance(s, dict) and s.get("manifest") == now for s in sessions.values())


def _start(agent, port):
    deadline = time.monotonic() + 10
    while not port_free(port):  # our own old service may need a moment to let go
        if time.monotonic() > deadline:
            raise SetupError("Port %d is in use by another program, so the Desk service can't start. Close that "
                             "program, then run the same command again." % port)
        time.sleep(.2)
    agent.start()
    deadline = time.monotonic() + START_WAIT
    while not answering(port):
        if time.monotonic() > deadline:
            agent.stop()
            raise SetupError("Desk's settings are saved, but its service didn't start. The reason is in %s. Then run "
                             "the same command again." % (agent.logs / (agent.label + ".stderr.log")))
        time.sleep(.2)


def _show_code(root, human, out):
    code = desk.pair(root, human=human, manifest=pin(root))
    print("Open the Desk app and enter this code within 5 minutes:\n\n    %s\n\nIf the code expires: %s code"
          % (code, command()), file=out)


def setup(root, *, human=None, port=None, agent=None, ask=_ask, out=None):
    refuse_in_session("setup")
    desk_policy.require_legacy()
    root = Path(root).expanduser().resolve()
    agent = agent or Agent(root)
    out = out or sys.stdout
    plan = make_plan(root, human)
    port = port or plan.record.get("port") or desk.DEFAULT_PORT
    if not agent.loaded() and not port_free(port):
        raise SetupError("Port %d is in use by another program. Nothing was changed. Close that program, then run "
                         "the same command again." % port)
    if plan.changed:
        print(notice(plan, port), file=out, flush=True)
        if (ask("Set up Desk? Type yes to continue [no]: ") or "").strip().lower() not in ("yes", "y"):
            print("Nothing was changed.", file=out)
            return False
    with _one_at_a_time(root):
        now = make_plan(root, human)
        if ([p for p in now.people], now.changed) != (plan.people, plan.changed):
            raise SetupError("The employees changed while you were reading. Nothing was changed. Run it again.")
        agent.stop()
        if now.changed:
            apply(now, port)
        elif now.record.get("port") != port:
            now.record["port"] = port
            _save(desk.state_dir(root), now.record)
        _start(agent, port)
        names = "%d employee%s: %s" % (len(now.people), "" if len(now.people) == 1 else "s",
                                       ", ".join(p.name for p in now.people))
        if now.changed:
            print("\nDesk is ready for %s" % names, file=out)
        elif _connected(root):
            print("Desk is up to date for %s\nThe Desk app stays connected." % names, file=out)
            return True
        else:
            print("Desk is up to date for %s" % names, file=out)
        _show_code(root, now.human, out)
    return True


def code(root, *, out=None):
    refuse_in_session("code")
    root = Path(root).expanduser().resolve()
    state = root / "answer-desk"
    record, manifest = desk._read_private(state / RECORD), desk._read_private(state / MANIFEST)
    if not record or not manifest or (state / MARKER).exists():
        raise SetupError("Desk isn't set up here yet. Run: %s setup" % command())
    if not answering(record["port"]):
        raise SetupError("The Desk service isn't running. Run: %s setup" % command())
    _show_code(root, manifest["human"], out or sys.stdout)
    return True


def remove(root, *, agent=None, out=None):
    refuse_in_session("remove")
    root = Path(root).expanduser().resolve()
    agent = agent or Agent(root)
    out = out or sys.stdout
    state = root / "answer-desk"
    if not desk._read_private(state / RECORD):
        raise SetupError("Desk wasn't set up here with this command. Nothing was changed.")
    with _one_at_a_time(root):
        record = desk._read_private(state / RECORD)
        agent.delete()
        with desk._locked(root):
            _write_text(state / MARKER, "remove")
            _end_logins(state)
            for name in sorted(record["homes"]):
                _restore(root, record, name)
            _drop_keys(state)
            # The record goes last, so a remove that was cut can be run again.
            for name in (MANIFEST, NO_KEY, MARKER, RECORD):
                (state / name).unlink(missing_ok=True)
    print("Desk is removed: its service is stopped, the app is signed out and the employees' settings are back as "
          "they were.\nMessages and answers you already sent stay with the employees.", file=out)
    return True


# ---------------------------------------------------------------- the service itself


def _quiet_log():
    """Keep the log for our own one-line failures: a traceback can quote what someone wrote."""
    log = os.dup(2)
    info = os.fstat(log)
    if stat.S_ISREG(info.st_mode) and info.st_size > LOG_LIMIT:
        os.ftruncate(log, 0)
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (1, 2):
        os.dup2(null, fd)
    os.close(null)
    return log


def serve(root):
    log = _quiet_log()
    try:
        refuse_in_session("serve")
        root = Path(root).resolve(strict=True)
        state = root / "answer-desk"
        record = desk._read_private(state / RECORD)
        if record is None:
            raise SetupError

        def ready(server):
            # serve() then finishes the requests it has: a chat message is never cut by an update.
            signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
        desk.serve(root, state / NO_KEY, port=record["port"], ready=ready, manifest=pin(root))
        return 0
    except (Exception, SystemExit) as error:  # noqa: BLE001 - one line, without paths, IDs or content
        reason = os.strerror(error.errno) if isinstance(error, OSError) and error.errno else type(error).__name__
        os.write(log, ("%s Desk did not start: %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                                       reason)).encode())
        return 1


def find_root(given, home, folder=None):
    """The named folder; else the one set up before; else the default; else where the workers' homes are."""
    if given:
        return Path(given)
    known = installed_roots(folder)
    if len(known) == 1:
        return known[0]
    if known:
        raise SetupError("Desk is set up for more than one folder. Name one with --root: %s"
                         % ", ".join(map(str, known)))
    if people(home.parent)[0]:
        return home.parent
    roots = [root for root in worker_roots(folder) if people(root)[0]]
    if len(roots) > 1:
        raise SetupError("Employees were found in more than one folder. Name one with --root: %s"
                         % ", ".join(map(str, roots)))
    return roots[0] if roots else home.parent


def cli(args, home):
    if args.desk_setup_command == "serve":
        return serve(args.root)
    refuse_in_session(args.desk_setup_command)
    if sys.platform != "darwin":
        raise SetupError("Desk needs a Mac.")
    root = find_root(args.root, home)
    if args.desk_setup_command == "setup":
        return 0 if setup(root, human=args.human, port=args.port) else 1
    return 0 if {"code": code, "remove": remove}[args.desk_setup_command](root) else 1
