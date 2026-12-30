"""`synthetics desk setup | remove`: the owner's one command to put the Desk app on this Mac's employees.
`desk plan | apply` do the same for the app: the plan as data, then exactly that plan.

It writes the same enrollment the service already checks (desk_enrollment.py, chat_history._grant): one pinned list
of homes in ROOT/answer-desk, one key per home, one desk-chat.json in each home. Nothing here answers a request, so
every owner, session and permission check stays where it was.

Setup only ever adds files of its own: a desk-chat.json, enrollment or login it didn't make stops it before the first
change, so remove has nothing to put back and only deletes what is ours. A `maintenance` marker makes the service
refuse everyone until the last file is in place. A run that was cut is finished by running the same command again.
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
import shlex
import signal
import socket
import stat
import subprocess
import sys
import textwrap
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__, answer_desk as desk, capture, desk_enrollment, desk_policy, lookout, service, sharedstatus
from .store import SEALED_FILE, SESSION_ENV, Store, read_credential_file

RECORD = "setup.json"      # ours: the generation, the port and the homes that got a desk-chat.json
MANIFEST = "enrollment.json"
MARKER = "maintenance"
NO_KEY = "no-legacy-key"   # an enrolled service resolves keys by home; it never uses the older shared one
POLICY = "desk-chat.json"
READER = "desk-owner-v1"
LABEL = "com.synthetics.desk."
START_WAIT = 60.0
LOG_LIMIT = 64 * 1024
LOG_AGAIN = 3600.0         # the app asks every two seconds; the same trouble is logged once an hour
CONNECT = "connect.json"   # in the app's own folder: how the app reaches this setup; never a secret
APP_FOLDER = "org.noteling.SyntheticsDesk"
CONNECT_SECONDS = 30       # the app uses the code at once; a typed `answer-desk pair` code keeps its 5 minutes


class SetupError(ValueError):
    """`code` and `facts` are for the app (see `for_app`); the words are for Terminal."""

    def __init__(self, words="", code="failed", **facts):
        super().__init__(words)
        self.code, self.facts = code, facts


def command():
    """The command as this owner can type it: pip's script folder is often not on the PATH."""
    return "synthetics desk" if Path(sys.argv[0]).name == "synthetics" else "python3 -m synthetics desk"


def refuse_in_session(what):
    if os.environ.get(SESSION_ENV):
        raise SetupError("desk %s is the owner's own command and is refused inside an employee session (%s is set). "
                         "Run it in your own Terminal." % (what, SESSION_ENV), "in_session")


# ---------------------------------------------------------------- the service at login


class Agent:
    """The user's own launch agent for one root. Never a system service: same account, no added rights."""

    def __init__(self, root, folder=None):
        self.root = Path(root)
        self.folder = Path(folder).expanduser().resolve() if folder else Path.home() / "Library" / "LaunchAgents"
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
                             "Settings > General > Login Items, then run the same command again.", "start_refused")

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


class Connection:
    """The file that tells the app which command to run. Written last, when the service answers; the app checks that
    only its owner can have written it."""

    def __init__(self, folder=None):
        self.folder = (Path(folder).expanduser().resolve() if folder
                       else Path.home() / "Library" / "Application Support" / APP_FOLDER)
        self.path = self.folder / CONNECT

    def root(self):
        """The employees' folder it names, or None without a file. One we can't read is never replaced."""
        if self.folder.is_symlink():
            raise SetupError("%s is a link, not a folder. Nothing was changed." % self.folder, "unreadable")
        if not os.path.lexists(self.path):
            return None
        value = None if self.path.is_symlink() else desk._read_private(self.path)
        root = value.get("root") if value else None
        if not isinstance(root, str) or not root.startswith("/"):
            raise SetupError("%s can't be read. Nothing was changed. Delete that file, then run the same command again."
                             % self.path, "unreadable")
        return Path(root)

    def write(self, root, port):
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.folder, 0o700)
        desk._write_private(self.path, dict(v=1, python=str(Path(sys.executable).absolute()),
                                            package=desk.PACKAGE_ROOT, root=str(root), port=port))

    def delete(self, root):
        if self.root() == root:
            self.path.unlink()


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


UNREADABLE = "its files couldn't be read"
NO_OWNER = "its humans.json doesn't name an owner"


def people(root, company=None):
    """(employees with an owner, {folder: why it is left out}). Reads only."""
    found, skipped = [], {}
    company = lookout.company(root) if company is None else company
    retired = {key for key, person in company["people"].items() if person.get("retired")}
    try:
        children = sorted(Path(root).iterdir())
    except OSError:
        return found, skipped
    for home in children:
        try:  # not is_file(): for a folder nobody can enter it raises on Python 3.9 and says False on 3.14
            if home.is_symlink() or not stat.S_ISREG(os.stat(home / "state.sqlite3").st_mode):
                continue
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            skipped[home.name] = UNREADABLE
            continue
        try:
            employee, name = _identity(home)
            humans = capture.humans(home)
        except Exception:  # noqa: BLE001 - one unreadable home must not hide the others
            skipped[home.name] = UNREADABLE
            continue
        owner = humans["default_human"]
        if (home / SEALED_FILE).exists():
            skipped[home.name] = "moved away"
        elif employee in retired:
            skipped[home.name] = "retired"
        elif not desk.SLUG.fullmatch(home.name):
            skipped[home.name] = "Desk can't use this folder name"
        elif not owner or owner not in humans["senders"]:
            skipped[home.name] = NO_OWNER
        else:
            found.append(Person(home, employee, name, owner))
    return found, skipped


def choose_owner(found, human):
    owners = sorted({p.owner for p in found})
    if human is None:
        if len(owners) > 1:
            raise SetupError("These employees have different owners: %s. Say which one is you: %s setup --human ID"
                             % (", ".join(owners), command()), "several_owners", owners=owners)
        human, = owners
    if human not in owners:
        raise SetupError("No employee here has the owner %s." % human, "unknown_owner")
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
    approvals: bool = True

    @property
    def manifest(self):
        return dict(v=2, human=self.human, generation=self.generation, homes=self.rows)


def _policy(row, human, generation, approvals):
    return dict(employee=row["employee"], human=human, reader=READER, compose=True, connectors={READER: "Desk"},
                owner_questions=True, owner_answers=True, owner_approvals=approvals,
                enrollment=dict(slot=row["slot"], generation=generation, digest=row["digest"]))


def _kept_key(state, row):
    try:
        return Store.credential_hash(read_credential_file(state / row["slot"])) == row["digest"]
    except (OSError, ValueError):
        return False


def _ours(path, generation):
    """True for a settings file this setup wrote: only then may it be replaced or deleted."""
    enrollment = None if path.is_symlink() else (desk._read_private(path) or {}).get("enrollment")
    return bool(generation) and isinstance(enrollment, dict) and enrollment.get("generation") == generation


def _foreign(path, generation):
    return os.path.lexists(path) and not _ours(path, generation)


def _record(state):
    """Our own record, or None without one. A damaged one stops every command before its first change: only the record
    says which files are ours."""
    path = state / RECORD
    if not os.path.lexists(path):
        return None
    record = None if path.is_symlink() else desk._read_private(path)
    homes = record.get("homes") if record else None
    # Without the generation no settings file would count as ours, and remove would leave them all behind.
    generation = record.get("generation") if record else None
    if (not isinstance(generation, str) or not generation or not isinstance(homes, list)
            or not all(isinstance(name, str) and desk.SLUG.fullmatch(name) for name in homes)):
        raise SetupError("Desk's own record %s can't be read. Nothing was changed." % path, "unreadable")
    return record


def _in_use(state):
    """What another way of using Desk leaves behind. A missing record means none of it can be ours."""
    if any(os.path.lexists(state / name) for name in ("controller.json", MANIFEST, MARKER)):
        raise SetupError("Desk was already set up here in another way. Nothing was changed.", "other_setup")
    if any(os.path.lexists(state / name) for name in ("sessions.json", "pairing.json")):
        raise SetupError("The answer page is already in use here, and setup would sign it out. Nothing was changed. If "
                         "you don't need it any more, sign it out yourself with `%s logout-all`, then run setup again."
                         % command().replace("synthetics desk", "synthetics answer-desk"), "other_setup")


def _any_order(manifest):
    """Rewriting the list only to sort it would end every login: they are tied to its exact bytes."""
    return dict(manifest, homes=sorted(manifest.get("homes") or [], key=lambda row: row["home"]))


def make_plan(root, human=None, approvals=None):
    """approvals: True or False to switch approving in Desk, None to keep what the owner chose before (on at first)."""
    root = Path(root)
    state = root / "answer-desk"
    if state.is_symlink():
        raise SetupError("%s is a link, not a folder. Nothing was changed." % state, "other_setup")
    record = _record(state)
    if record is None:
        _in_use(state)
        record = dict(v=1, homes=[])
    old = desk._read_private(state / MANIFEST) or {}
    found, skipped = people(root)
    if not found:
        raise SetupError("No employees with an owner were found in %s. If yours are in another folder, name it: "
                         "%s setup --root FOLDER" % (root, command()), "no_employees")
    before_owner = old.get("human")
    if human is None and any(p.owner == before_owner for p in found):
        human = before_owner
    human = choose_owner(found, human)
    for person in found:
        if person.owner != human:
            skipped[person.home.name] = "its owner is %s" % person.owner
    chosen = [p for p in found if p.owner == human]
    twice = sorted({p.home.name for p in chosen for q in chosen if p.employee == q.employee and p.home != q.home})
    if twice:
        raise SetupError("These folders hold the same employee: %s. Nothing was changed. Move the copy out of %s, then "
                         "run the same command again." % (", ".join(twice), root), "same_employee_twice")
    foreign = [p.name for p in chosen if _foreign(p.home / POLICY, record.get("generation"))]
    if foreign:
        raise SetupError("These employees already have Desk settings that this command didn't make: %s. Nothing was "
                         "changed." % ", ".join(foreign), "other_setup")
    generation = record.get("generation") or secrets.token_hex(16)
    if approvals is None:
        approvals = record.get("approvals") is not False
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
        if desk._read_private(person.home / POLICY) != _policy(row, human, generation, approvals):
            same = False
    plan = Plan(root, human, chosen, skipped, rows, keys, generation, record, old, True,
                approvals=approvals)
    plan.added = [p.name for p in chosen if p.home.name not in before]
    plan.dropped = sorted(set(before) - {p.home.name for p in chosen})
    plan.changed = not same or _any_order(old) != _any_order(plan.manifest) or (state / MARKER).exists()
    return plan


def _file_state(path):
    """Enough to notice that a file changed in any way, without following a link."""
    if path.is_symlink():
        return "link to " + os.readlink(path)
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as error:
        return error.errno


def plan_id(plan, port, agent, connection):
    """The same while nothing setup reads, shows or replaces has changed. New random keys are left out: they differ
    each time a plan is made, and nobody reads them. Who is added or dropped, and approvals, follow from the rest."""
    root, state = plan.root, plan.root / "answer-desk"
    homes = {p.home.name for p in plan.people} | set(plan.record["homes"])
    value = dict(
        root=str(root), port=port, python=str(Path(sys.executable).absolute()), package=desk.PACKAGE_ROOT,
        engine=__version__, can=abilities(plan),  # an update in between may let Desk do more than was shown
        human=plan.human, people=[[str(p.home), p.employee, p.name, p.owner] for p in plan.people],
        skipped=plan.skipped,
        kept=[row for row in plan.rows if row["slot"] not in plan.keys],
        files=[_file_state(path) for path in (state / RECORD, state / MANIFEST, state / MARKER, agent.path,
                                              connection.path)],
        places=[str(agent.path), str(connection.path)],  # the files there can be equal, or both missing
        settings={name: _file_state(root / name / POLICY) for name in homes})
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------- changing files; the service is stopped


def _write_text(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(text)


def _take_back(root, record, name):
    """Delete the settings file setup wrote. One that someone replaced since is theirs, and a home that is gone has
    nothing left to delete."""
    path = root / name / POLICY
    if _ours(path, record.get("generation")):
        path.unlink()


def _save(state, record):
    desk._write_private(state / RECORD, record)


def _end_logins(state):
    for name in ("sessions.json", "pairing.json"):
        (state / name).unlink(missing_ok=True)


def apply(plan, port):
    root, record = plan.root, plan.record
    state = desk.state_dir(root)
    with desk._locked(root):
        wanted = {row["home"] for row in plan.rows}
        # Named before anything is written, so a remove after a cut run finds every file.
        record.update(generation=plan.generation, port=port, approvals=plan.approvals,
                      homes=sorted(set(record["homes"]) | wanted))
        _save(state, record)
        _write_text(state / MARKER, "setup")
        _end_logins(state)
        _write_text(state / NO_KEY, "")
        for slot, key in plan.keys.items():
            _write_text(state / slot, key)
        for row in plan.rows:
            desk._write_private(root / row["home"] / POLICY, _policy(row, plan.human, plan.generation,
                                                                             plan.approvals))
        for name in sorted(set(record["homes"]) - wanted):
            _take_back(root, record, name)
        desk._write_private(state / MANIFEST, plan.manifest)
        record["homes"] = sorted(wanted)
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
def _one_at_a_time(root, wait=3.0):
    """The running service holds this for a moment when it follows a change, so a command waits a little."""
    deadline = time.monotonic() + wait
    fd = os.open(desk.state_dir(root) / "setup.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SetupError("Another Desk setup is running. Wait for it to finish.", "busy") from None
            time.sleep(.1)
        yield
    finally:
        os.close(fd)


def _ask(prompt):
    if not sys.stdin.isatty():
        raise SetupError("Run this in your own Terminal: it asks you to confirm.")
    sys.stdout.write(prompt)
    sys.stdout.flush()
    return sys.stdin.readline()


def abilities(plan):
    """What the owner agrees to, in the words Terminal and the app both show."""
    can = ["read your direct chats with these employees and send messages as you",
           "show the questions they have open for you, with their full text",
           "send your answers to those questions",
           "show each new employee of yours in this folder by itself, with the same permissions",
           "start an employee that has stopped, and raise an employee's daily limit until midnight UTC, when you "
           "choose it and confirm"]
    if plan.approvals:
        can.append("approve or decline what an employee asks to do, such as pressing a button on a website. Every "
                   "approval needs Touch ID or your Mac password")
    return can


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
    lines += ["", "Once you connect the Desk app, it can:"]
    lines += [textwrap.fill(text, 92, initial_indent="  - ", subsequent_indent="    ") for text in abilities(plan)]
    if plan.approvals:
        lines += ["To leave approvals out: %s setup --approvals off" % command(), ""]
    else:
        lines += ["Approving in Desk is off. If an employee also messages you in another app, such as",
                  "Telegram, reply there. Otherwise the action that needs approval won't be done.",
                  "To turn it on: %s setup --approvals on" % command(), ""]
    if first:
        lines += ["Setup adds one settings file per employee (desk-chat.json) and starts a",
                  "background service when you log in. Only this Mac can reach it (%s:%d)." % (desk.BIND, port),
                  "Slack and your other channels stay as they are."]
    else:
        lines += ["You'll need to choose Connect in the Desk app again, because the list of",
                  "employees or their Desk settings changed."]
    return "\n".join(lines + ["To undo this later: %s remove" % command(), ""])


def _start(agent, port):
    deadline = time.monotonic() + 10
    while not port_free(port):  # our own old service may need a moment to let go
        if time.monotonic() > deadline:
            raise SetupError("Port %d is in use by another program, so the Desk service can't start. Close that "
                             "program, then run the same command again." % port, "port_in_use")
        time.sleep(.2)
    agent.start()
    deadline = time.monotonic() + START_WAIT
    while not answering(port):
        if time.monotonic() > deadline:
            agent.stop()
            raise SetupError("Desk's settings are saved, but its service didn't start. The reason is in %s. Then run "
                             "the same command again." % (agent.logs / (agent.label + ".stderr.log")), "not_started")
        time.sleep(.2)


def _look(root, human, approvals, port, agent, connection):
    """What setup would do now: (plan, port, id). Every refusal that can come before the first change is here."""
    other = connection.root()
    if other not in (None, root):
        raise SetupError("The Desk app is already set up for the employees in %s. Nothing was changed. To switch, first "
                         "run: %s remove --root %s" % (other, command(), shlex.quote(str(other))), "other_folder",
                         root=str(other))
    plan = make_plan(root, human, approvals)
    port = port or plan.record.get("port") or desk.DEFAULT_PORT
    if not agent.loaded() and not port_free(port):
        raise SetupError("Port %d is in use by another program. Nothing was changed. Close that program, then run "
                         "the same command again." % port, "port_in_use")
    return plan, port, plan_id(plan, port, agent, connection)


def _carry_out(root, wanted, human, approvals, port, agent, connection):
    """Do the plan with the ID `wanted`, or nothing. Returns (plan, port)."""
    with _one_at_a_time(root):
        plan, port, found = _look(root, human, approvals, port, agent, connection)
        if found != wanted:
            raise _changed()
        try:
            agent.stop()
            if plan.changed:
                apply(plan, port)
            elif plan.record.get("port") != port:
                plan.record["port"] = port
                _save(desk.state_dir(root), plan.record)
            _start(agent, port)
            connection.write(root, port)
        except BaseException as error:  # SystemExit too: it can come after the first change
            error.unchanged = False  # for_app tells the app
            raise
    return plan, port


def _changed():
    return SetupError("The employees or their settings changed while you were reading. Nothing was changed. Run it "
                      "again.", "plan_changed")


def _started(person):
    """The service lists an employee only once its worker has written this file."""
    return (sharedstatus.read(person.home) or {}).get("employee") == person.employee


def setup(root, *, human=None, approvals=None, port=None, agent=None, connection=None, ask=_ask, out=None):
    refuse_in_session("setup")
    desk_policy.require_legacy()
    root = Path(root).expanduser().resolve()
    agent = agent or Agent(root)
    connection = connection or Connection()
    out = out or sys.stdout
    plan, shown_port, shown = _look(root, human, approvals, port, agent, connection)
    if plan.changed:
        print(notice(plan, shown_port), file=out, flush=True)
        if (ask("Set up Desk? Type yes to continue [no]: ") or "").strip().lower() not in ("yes", "y"):
            print("Nothing was changed.", file=out)
            return False
    plan, _ = _carry_out(root, shown, human, approvals, port, agent, connection)
    names = "%d employee%s: %s" % (len(plan.people), "" if len(plan.people) == 1 else "s",
                                   ", ".join(p.name for p in plan.people))
    if plan.changed:
        print("\nDesk is ready for %s\nOpen the Desk app and choose Connect." % names, file=out)
    else:
        print("Desk is up to date for %s\nIf the Desk app isn't connected, choose Connect in it." % names, file=out)
    new = [p.name for p in plan.people if not _started(p)]
    if new:
        print("Not in Desk until they have started once: %s\nTo start one, run the command you created it with "
              "again (%s --home FOLDER setup ...); it then shows up in Desk by itself."
              % (", ".join(new), command().rsplit(" ", 1)[0]), file=out)
    return True


# ---------------------------------------------------------------- the same for the app: a plan, then exactly that plan


def app_plan(root, *, human=None, approvals=None, port=None, agent=None, connection=None):
    """The setup plan as data. Changes nothing."""
    refuse_in_session("plan")
    desk_policy.require_legacy()
    root = Path(root).expanduser().resolve()
    plan, port, name = _look(root, human, approvals, port, agent or Agent(root), connection or Connection())
    before = {row["home"] for row in plan.old.get("homes") or []}
    return dict(id=name, engine=__version__, python=str(Path(sys.executable).absolute()), package=desk.PACKAGE_ROOT,
                root=str(root), port=port, human=plan.human,
                employees=[dict(id=p.employee, name=p.name, home=str(p.home), new=p.home.name not in before)
                           for p in plan.people],
                left_out=[dict(home=str(root / home), why=why) for home, why in sorted(plan.skipped.items())],
                no_longer=plan.dropped, approvals=plan.approvals, first=not plan.old, changes=plan.changed,
                signs_out=bool(plan.old) and plan.changed, can=abilities(plan))


def app_apply(root, wanted, *, human=None, approvals=None, port=None, agent=None, connection=None):
    """Exactly the plan with this ID. The click in the app stands for the typed yes: nothing here can tell the app from
    another program on this account (docs/desk-setup.md says so)."""
    refuse_in_session("apply")
    desk_policy.require_legacy()
    root = Path(root).expanduser().resolve()
    given = dict(human=human, approvals=approvals, port=port, agent=agent or Agent(root),
                 connection=connection or Connection())
    if _look(root, **given)[2] != wanted:  # before the lock, which would leave a folder behind
        raise _changed()
    plan, port = _carry_out(root, wanted, **given)
    return dict(root=str(root), port=port, employees=[
        dict(id=p.employee, name=p.name, home=str(p.home), started=_started(p)) for p in plan.people])


def for_app(key, call, out=None):
    """One line of JSON whatever happens, so the app can tell a refusal from a Synthetics without these commands: that
    one exits with 2 and prints nothing here."""
    try:
        if sys.platform != "darwin":
            raise SetupError("Desk needs a Mac.", "not_mac")
        reply, status = {key: call()}, 0
    except (Exception, SystemExit) as error:  # noqa: BLE001 - every failure must reach the app as data
        code, facts = (error.code, error.facts) if isinstance(error, SetupError) else ("failed", {})
        reply, status = dict(error=dict(facts, code=code, message=str(error) or type(error).__name__,
                                        unchanged=getattr(error, "unchanged", True))), 1
    print(json.dumps(dict(v=1, **reply)), file=out or sys.stdout, flush=True)
    return status


def connect(root, *, stdout=1):
    """For the app's Connect button: one short-lived code, into the pipe the app holds and nowhere else.

    Every refusal comes before the code exists, so it can't end up in a file or a Terminal's history."""
    refuse_in_session("connect")
    if not stat.S_ISFIFO(os.fstat(stdout).st_mode):
        raise SetupError("The Desk app runs this command itself. Open Desk and choose Connect.")
    root = Path(root).resolve(strict=True)
    state = root / "answer-desk"
    record, manifest = desk._read_private(state / RECORD), desk._read_private(state / MANIFEST)
    if not record or not manifest or os.path.lexists(state / MARKER):
        raise SetupError("Desk isn't set up here. Run: %s setup" % command())
    if not answering(record["port"]):
        raise SetupError("The Desk service isn't running. Run: %s setup" % command())
    # pair() checks the pinned list, the owner and the marker again under the desk's own lock.
    pinned = pin(root)
    try:
        code = desk.pair(root, human=manifest["human"], manifest=pinned, seconds=CONNECT_SECONDS)
    except SystemExit:
        if pin(root) == pinned:
            raise
        # The service just followed a change (desk_follow.py). It doesn't change the list while a code is open.
        code = desk.pair(root, human=manifest["human"], manifest=pin(root), seconds=CONNECT_SECONDS)
    os.write(stdout, (json.dumps(dict(v=1, port=record["port"], code=code)) + "\n").encode("ascii"))
    return True


def remove(root, *, agent=None, connection=None, out=None):
    refuse_in_session("remove")
    root = Path(root).expanduser().resolve()
    agent = agent or Agent(root)
    connection = connection or Connection()
    out = out or sys.stdout
    state = root / "answer-desk"
    mine = connection.root() == root
    if _record(state) is None:
        if not mine:
            raise SetupError("Desk wasn't set up here with this command. Nothing was changed.")
        # Remove deletes the record last, so these without it mean that something else deleted it.
        if any(os.path.lexists(state / name) for name in (MANIFEST, MARKER)):
            raise SetupError("Desk's own record %s is missing, so this command can't tell which files are its own. "
                             "Nothing was changed." % (state / RECORD))
        # The employees' folder is gone, or an earlier remove was cut at its very end.
        agent.delete()
        connection.delete(root)
        print("Desk is removed.", file=out)
        return True
    with _one_at_a_time(root):
        record = _record(state)
        if record is None:
            raise SetupError("Another remove just finished. Nothing was changed.")
        # A folder renamed since setup still holds our settings file.
        homes = set(record["homes"]) | {p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink()}
        agent.delete()
        with desk._locked(root):
            _write_text(state / MARKER, "remove")
            _end_logins(state)
            for name in sorted(homes):
                _take_back(root, record, name)
            _drop_keys(state)
            # The record goes last, so a remove that was cut can be run again.
            for name in (MANIFEST, NO_KEY, MARKER, RECORD):
                (state / name).unlink(missing_ok=True)
        if mine:
            connection.delete(root)
    print("Desk is removed: its service is stopped, the app is signed out and the files setup added are "
          "gone.\nMessages and answers you already sent stay with the employees.", file=out)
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


def _trouble(log):
    """For the people list: one line naming the home it couldn't read and the error code, never any content. Without a
    home it is about the list itself."""
    told, lock = {}, threading.Lock()

    def report(home, code):
        now = time.monotonic()
        with lock:
            if now - told.get((home, code), -LOG_AGAIN) < LOG_AGAIN:
                return
            told[home, code] = now
        shown = "left out of" if code in ("sealed", "not_routed", "no_status", "wrong_identity", "other_settings",
                                          "same_employee_twice") else "unavailable in"
        text = "%s is %s the people list" % (home, shown) if home else "The people list couldn't follow a change"
        try:
            os.write(log, ("%s %s: %s\n" % (_utc(), text, code)).encode())
        except OSError:
            pass  # a full disk must not take the list away
    return report


def _utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def serve(root):
    from . import desk_follow
    log = _quiet_log()
    try:
        refuse_in_session("serve")
        root = Path(root).resolve(strict=True)
        state = root / "answer-desk"
        record = desk._read_private(state / RECORD)
        if record is None:
            raise SetupError

        report = _trouble(log)

        def ready(server):
            # serve() then finishes the requests it has: a chat message is never cut by an update.
            signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
        desk.serve(root, state / NO_KEY, port=record["port"], ready=ready, manifest=pin(root),
                   report=report, follow=desk_follow.Follower(root, report).run)
        return 0
    except (Exception, SystemExit) as error:  # noqa: BLE001 - one line, without paths, IDs or content
        reason = os.strerror(error.errno) if isinstance(error, OSError) and error.errno else type(error).__name__
        os.write(log, ("%s Desk did not start: %s\n" % (_utc(), reason)).encode())
        return 1


def find_root(given, home, folder=None, connection=None):
    """The named folder; else the one set up before; else the default; else where the workers' homes are."""
    if given:
        return Path(given)
    named = (connection or Connection()).root()
    if named:
        return named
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


def _switch(given):
    return None if given is None else given == "on"


def cli(args, home):
    if args.desk_setup_command == "serve":
        return serve(args.root)
    if args.desk_setup_command in ("plan", "apply"):
        def call():
            root = Path(args.root).expanduser().resolve()
            given = dict(human=args.human, port=args.port, approvals=_switch(args.approvals),
                         agent=Agent(root, args.launch_agents), connection=Connection(args.app_folder))
            return (app_plan(root, **given) if args.desk_setup_command == "plan"
                    else app_apply(root, args.plan, **given))
        return for_app("plan" if args.desk_setup_command == "plan" else "done", call)
    refuse_in_session(args.desk_setup_command)
    if args.desk_setup_command == "connect":
        return 0 if connect(args.root) else 1
    if sys.platform != "darwin":
        raise SetupError("Desk needs a Mac.", "not_mac")
    connection = Connection(args.app_folder)
    root = find_root(args.root, home, args.launch_agents, connection)
    agent = Agent(root.expanduser().resolve(), args.launch_agents)
    if args.desk_setup_command == "setup":
        return 0 if setup(root, human=args.human, port=args.port, agent=agent, connection=connection,
                          approvals=_switch(args.approvals)) else 1
    return 0 if remove(root, agent=agent, connection=connection) else 1
