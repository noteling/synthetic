"""Machine time: employees book this computer for work that must run alone (docs/machine.md).

A waiting line, not a calendar: a booking has a length and no clock time. `machine run` joins the line, waits its
turn, takes the shared screen lock, runs its command and frees the computer. It is meant to run inside
`synthetics job start`, so the job wakes its owner at the end.

Standard library only and no imports from this package: `python3 synthetics/machine.py ...` does the same as
`synthetics machine ...`, so an employee can use it before the live engine has it.

What it may stop: only the process group it started. The leader is checked by pid and start time, or is our own
child that we have not reaped yet (so its pid can't be reused). It clears only a lock or a marker that carries a
booking's own tag. When it can't tell whether a process is still there, it treats it as still there.
"""

import argparse
import json
import os
import re
import select
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT_ENV = "SYNTHETICS_MACHINE_DIR"
BOOKING_ENV = "SYNTHETICS_MACHINE_BOOKING"
WHY = ("screen", "timing")
OPEN = ("waiting", "running")
DEFAULTS = {
    "max_minutes": 60,         # longer needs `machine allow` from the manager
    "per_owner": 2,            # open bookings per employee
    "left_hold": 900,          # seconds a place is kept after its job left on purpose
    "gone_hold": 600,          # the same after its job vanished (crash, restart)
    "calm_cpu": 100.0,         # everybody else's processes together, in percent of one core
    "calm_wait": 300,          # timing only: longest wait for that before running anyway, marked "not alone"
    "poll": 5.0,
    "grace": 5.0,              # TERM to KILL; jobrun kills us 10 s after its own TERM
}
HARD_MAX_MINUTES = 300         # a job lasts at most 6 h, waiting included
RC_LEFT, RC_CANCELLED, RC_LIMIT, RC_STOPPED = 75, 76, 124, 143

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bookings (
  id TEXT PRIMARY KEY, place REAL NOT NULL, owner TEXT NOT NULL, owner_name TEXT NOT NULL, minutes INTEGER NOT NULL,
  why TEXT NOT NULL, label TEXT NOT NULL, own_lock INTEGER NOT NULL, quiet INTEGER NOT NULL, allowed INTEGER NOT NULL,
  state TEXT NOT NULL, created_at REAL NOT NULL, boot TEXT, runner_pid INTEGER, runner_start TEXT, hold_until REAL,
  child_pid INTEGER, child_start TEXT, started_at REAL, ended_at REAL, cancel INTEGER NOT NULL DEFAULT 0,
  rc INTEGER, alone INTEGER, detail TEXT NOT NULL DEFAULT '');
"""


class MachineError(ValueError):
    pass


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def say(text):
    print("%s machine: %s" % (stamp(time.time()), text), flush=True)


# ---- processes -------------------------------------------------------------------------------------------

def _ps(*args):
    """ps output, or None when ps itself failed. Fixed locale and time zone: a start time is compared as text
    between employees whose environments may differ."""
    try:
        done = subprocess.run(["ps"] + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, universal_newlines=True, timeout=20,
                              env=dict(os.environ, LC_ALL="C", TZ="UTC"))
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 and done.stdout.strip():
        return None
    return done.stdout


def start_time(pid):
    """The process's start time as text, "" when there is no such process, None when we can't tell."""
    out = _ps("-o", "lstart=", "-p", str(int(pid)))
    if out is None:
        return None
    if out.strip():
        return " ".join(out.split())
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return ""
    except OSError:
        pass
    return None


def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as handle:
            return handle.read().strip()
    except OSError:
        pass
    try:
        done = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=10)
        return done.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def rebooted(row):
    now = boot_id()
    return bool(now and row["boot"] and now != row["boot"])


def gone(row, pid, started):
    """True only when that exact process is certainly not running any more."""
    if not pid:
        return True
    if rebooted(row):
        return True
    current = start_time(pid)
    return current is not None and current != started


def group_members(pgid):
    """Live (not zombie) pids in a process group; None when we can't tell."""
    out = _ps("-A", "-o", "pid=,pgid=,stat=")
    if not out or not out.strip():
        return None  # -A always lists something, so an empty answer is a failure, not an empty group
    found = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == str(pgid) and not parts[2].startswith("Z"):
            found.append(int(parts[0]))
    return found


def stop_group(pgid, grace):
    """TERM, then KILL, a group the caller has already proved is ours. Returns (stopped anything, all gone)."""
    if group_members(pgid) == []:
        return False, True
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 3.0)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass  # nothing left, or only zombies (macOS answers EPERM); the count below decides
        end = time.monotonic() + wait
        while True:
            if group_members(pgid) == []:
                return True, True
            if time.monotonic() >= end:
                break
            time.sleep(0.2)
    return True, False


def others_cpu():
    """(percent of one core used by processes outside this one's tree, the busiest of them as text)."""
    out = _ps("-A", "-o", "pid=,ppid=,pcpu=,comm=")
    rows = []
    for line in (out or "").splitlines():
        parts = line.split(None, 3)
        try:
            rows.append((int(parts[0]), int(parts[1]), float(parts[2]), parts[3]))
        except (IndexError, ValueError):
            continue
    if not rows:
        return None, "ps gave no answer"
    ours, grew = {os.getpid()}, True
    while grew:
        more = {pid for pid, parent, _, _ in rows if parent in ours and pid not in ours}
        ours |= more
        grew = bool(more)
    rest = sorted(((cpu, pid, name) for pid, _, cpu, name in rows if pid not in ours), reverse=True)
    busiest = ", ".join("%s (pid %d) %.0f%%" % (os.path.basename(name), pid, cpu) for cpu, pid, name in rest[:4])
    return sum(cpu for cpu, _, _ in rest), busiest


# ---- who is asking ---------------------------------------------------------------------------------------

def actor(env=None):
    """{id, name, owner}. Same rule as authority.actor: a session must be running in its own home; without a session
    the caller is the owner of this account."""
    env = os.environ if env is None else env
    run, home = env.get("SYNTHETICS_SESSION_RUN"), env.get("SYNTHETICS_HOME")
    if not run:
        return {"id": "owner", "name": "owner", "owner": True}
    if not home:
        raise MachineError("SYNTHETICS_SESSION_RUN is set but SYNTHETICS_HOME is not; a session needs both.")
    state = Path(home).expanduser().resolve() / "state.sqlite3"
    try:
        db = sqlite3.connect(state.as_uri() + "?mode=ro", uri=True, timeout=30)
        try:
            row = db.execute("SELECT data FROM runs WHERE id=?", (run,)).fetchone()
            who = db.execute("SELECT data FROM identity LIMIT 1").fetchone()
        finally:
            db.close()
    except sqlite3.Error as error:
        raise MachineError("can't read this session's home %s: %s" % (state.parent, error))
    if row is None or json.loads(row[0]).get("status") != "running" or who is None:
        raise MachineError("run %s is not running in %s; book from a current session." % (run, state.parent))
    who = json.loads(who[0])
    return {"id": who["id"], "name": who.get("name") or who["id"], "owner": False}


def job_deadline():
    """When the surrounding `synthetics job` will be stopped (seconds since 1970), or None when we are not its
    direct command. The job's folder is the last argument of our parent, synthetics.jobrun."""
    found = re.search(r"synthetics\.jobrun (/.+)$", (_ps("-ww", "-o", "args=", "-p", str(os.getppid())) or "").strip())
    if not found:
        return None
    spec = Path(found.group(1)) / "cmd.json"
    try:
        return spec.stat().st_mtime + float(json.loads(spec.read_text())["max_seconds"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


# ---- the line --------------------------------------------------------------------------------------------

def default_root(home=None, env=None):
    env = os.environ if env is None else env
    if env.get(ROOT_ENV):
        return Path(env[ROOT_ENV]).expanduser()
    home = home or env.get("SYNTHETICS_HOME")
    if not home:
        raise MachineError("say where the bookings are: --root DIR, %s or SYNTHETICS_HOME." % ROOT_ENV)
    return Path(home).expanduser().resolve().parent / "management" / "machine-time"


class Line:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.path = self.root / "bookings.sqlite3"
        if not self.path.is_file():
            raise MachineError("machine time isn't set up here (%s); the manager runs `machine setup`." % self.path)
        with self.open() as db:
            saved = {r["name"]: json.loads(r["value"]) for r in db.execute("SELECT * FROM settings")}
        self.settings = dict(DEFAULTS, **saved)

    @classmethod
    def create(cls, root, lock_script, marker, manager):
        root = Path(root)
        lock_script, marker = Path(lock_script).resolve(), Path(marker)
        if not lock_script.is_file():
            raise MachineError("no lock script at %s." % lock_script)
        if not marker.is_absolute() or not marker.parent.is_dir():
            raise MachineError("--marker must be an absolute path in an existing folder.")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = root / "bookings.sqlite3"
        # Built beside its final name, then linked: a half-made file is never seen, an existing one never replaced.
        draft = root / (".bookings-%d.new" % os.getpid())
        os.close(os.open(str(draft), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        try:
            db = sqlite3.connect(str(draft))
            db.executescript(SCHEMA)
            db.executemany("INSERT INTO settings VALUES (?, ?)",
                           [(k, json.dumps(v)) for k, v in (("lock_script", str(lock_script)), ("marker", str(marker)),
                                                           ("manager", manager))])
            db.commit()
            db.close()
            os.link(str(draft), str(path))
        except FileExistsError:
            raise MachineError("already set up: %s." % path)
        finally:
            draft.unlink()
        return cls(root)

    def open(self):
        return _Connection(self.path)

    # -- lock and marker --

    def lock(self, *args):
        try:
            done = subprocess.run(["/bin/bash", self.settings["lock_script"]] + [str(a) for a in args],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  universal_newlines=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as error:
            return None, str(error)
        return done.returncode, done.stdout.strip()

    def busy(self):
        """Why the computer is taken by something outside the line, or "" when it is free."""
        if os.path.lexists(self.settings["marker"]):
            return "%s exists" % self.settings["marker"]
        rc, state = self.lock("check")
        if rc != 0 or state != "FREE":
            return "screen lock: %s" % (state or "no answer")
        return ""

    def log(self):
        return str(self.root / "lock.log")

    def release(self, row):
        """Give back the lock and the marker if, and only if, they carry this booking's tag. True when neither does
        any more."""
        clean = True
        marker = Path(self.settings["marker"])
        try:
            if not marker.is_symlink() and marker.read_text().split()[:1] == [tag(row)]:
                marker.unlink()
        except FileNotFoundError:
            pass
        except (OSError, UnicodeDecodeError):
            clean = False
        rc, state = self.lock("check")
        words = state.split()
        if rc != 0:
            return False
        if len(words) >= 3 and words[1] == tag(row):
            clean = self.lock("drop", words[2], self.log())[0] == 0 and clean
        return clean

    def take(self, row):
        """Take the lock (and put up the marker) for a booking whose turn it is. Returns "" or why not."""
        why = self.busy()
        if why:
            return why
        if not row["own_lock"]:
            rc, out = self.lock("take", tag(row), os.getpid(), self.log())
            if rc != 0:
                return "screen lock was taken first (%s)" % (out or "rc %s" % rc)
        if row["quiet"]:
            try:
                fd = os.open(self.settings["marker"], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.write(fd, ("%s %s\n" % (tag(row), stamp(time.time()))).encode())
                os.close(fd)
            except OSError as error:
                self.release(row)
                return "marker: %s" % error
        return ""

    # -- the line itself; every method here runs inside one write transaction --

    def sweep(self, db):
        """Settle bookings whose own runner is gone. Returns False while a leftover blocks the line."""
        clear = True
        for row in db.execute("SELECT * FROM bookings WHERE state IN ('waiting', 'running') ORDER BY place").fetchall():
            if row["runner_pid"] is None and row["state"] == "waiting":
                continue
            if not gone(row, row["runner_pid"], row["runner_start"]):
                continue
            if row["state"] == "waiting":
                if self.release(row):
                    db.execute("UPDATE bookings SET runner_pid=NULL, hold_until=?, detail=? WHERE id=?",
                               (time.time() + self.settings["gone_hold"], "its job is gone; place kept", row["id"]))
                else:
                    clear = False
                continue
            left = self.stop_leftover(row)
            if left or not self.release(row):
                clear = False
                db.execute("UPDATE bookings SET detail=? WHERE id=?",
                           (left or "its lock or marker could not be cleared", row["id"]))
                continue
            db.execute("UPDATE bookings SET state='interrupted', ended_at=?, detail=? WHERE id=?",
                       (time.time(), "its job died while it was running; look at the result and book again",
                        row["id"]))
        return clear

    def settle(self):
        """sweep() in its own transaction, so a refusal afterwards doesn't undo its record."""
        with self.open() as db:
            return self.sweep(db)

    def running_now(self, db):
        """A cheap look (no ps) at whether a booking runs, so a long line doesn't disturb a timed run."""
        row = db.execute("SELECT runner_pid FROM bookings WHERE state='running'").fetchone()
        try:
            return bool(row) and os.kill(row["runner_pid"], 0) is None
        except OSError:
            return False

    def stop_leftover(self, row):
        """Stop the command of a dead runner. Returns "" or why something may still be running."""
        pid = row["child_pid"]
        if not pid or rebooted(row):
            return ""
        current = start_time(pid)
        if current is None:
            return "can't tell whether its command (pid %d) still runs" % pid
        if current == row["child_start"]:
            if not stop_group(pid, self.settings["grace"])[1]:
                return "its command (group %d) did not stop" % pid
            return ""
        if current:
            return ""  # the pid belongs to someone else now, so the old group is gone too
        members = group_members(pid)
        if members is None:
            return "can't tell whether processes of its command are left"
        if members:
            # Its leader is gone, so nothing proves these are ours: a person decides.
            return "processes left in its group, not proved ours: %s" % ", ".join(map(str, members))
        return ""

    def next_waiting(self, db):
        """The first waiting booking that could start by itself, or None: the manager allowed its length, and its job
        is there or its place is still kept. try_start passes over the others in the same way."""
        return db.execute("SELECT * FROM bookings WHERE state='waiting' AND allowed AND (hold_until IS NULL OR "
                          "hold_until > ?) ORDER BY place", (time.time(),)).fetchone()

    def try_start(self, db, booking, only_place=False):
        """Start `booking` if it is its turn. Returns (started, what it waits for). With only_place it doesn't start:
        its place is kept for its owner, who comes back with a command, and the answer is (True, until when). That is
        written in this same transaction, so nobody can get in between."""
        if not self.sweep(db):
            return False, "an interrupted booking that isn't cleaned up yet; see `machine list`"
        running = db.execute("SELECT * FROM bookings WHERE state='running'").fetchone()
        if running:
            return False, "%s (%s)" % (running["id"], running["owner_name"])
        for row in db.execute("SELECT * FROM bookings WHERE state='waiting' ORDER BY place").fetchall():
            if not row["allowed"]:
                if row["id"] == booking:
                    return False, "the manager's OK for %d minutes (`machine allow %s`)" % (row["minutes"], row["id"])
                continue
            if row["id"] == booking:
                why = self.busy() if only_place else self.take(row)
                if why:
                    return False, why
                if only_place:
                    until = time.time() + self.settings["left_hold"]
                    db.execute("UPDATE bookings SET runner_pid=NULL, hold_until=?, detail=? WHERE id=?",
                               (until, "its turn; place kept for its owner until %s" % stamp(until), booking))
                    return True, stamp(until)
                db.execute("UPDATE bookings SET state='running', detail='' WHERE id=?", (booking,))
                return True, ""
            if row["hold_until"] is None or time.time() < row["hold_until"]:
                return False, "%s (%s) is before it" % (row["id"], row["owner_name"])
            why = self.busy()
            if why:
                return False, why
            db.execute("UPDATE bookings SET state='skipped', ended_at=?, detail='no job was there at its turn' "
                       "WHERE id=?", (time.time(), row["id"]))
        return False, "it is no longer in the line"

    def inside(self):
        """The booking this process is part of, or "". The variable alone proves nothing: a job started by a booked
        command inherits it and may outlive the booking."""
        booking = os.environ.get(BOOKING_ENV, "")
        with self.open() as db:  # no sweep: from inside a booking it could stop the caller itself
            return booking if db.execute("SELECT 1 FROM bookings WHERE id=? AND state='running'",
                                         (booking,)).fetchone() else ""

    def find(self, db, booking):
        rows = db.execute("SELECT * FROM bookings WHERE id=?", (booking,)).fetchall()
        if not rows:
            raise MachineError("no booking %s." % booking)
        return rows[0]

    def open_row(self, db, booking):
        row = self.find(db, booking)
        if row["state"] not in OPEN:
            raise MachineError("%s is already %s." % (booking, row["state"]))
        return row

    def is_manager(self, who):
        return who["owner"] or who["id"] == self.settings["manager"]

    def manager_only(self, who, what):
        if not self.is_manager(who):
            raise MachineError("only the manager can %s; ask them." % what)

    def book(self, who, minutes, why, label, own_lock=False, quiet=False, rejoin=None):
        """Join the line, or take an earlier place again. Returns the booking."""
        if why is not None and why not in WHY:
            raise MachineError("--why must be screen or timing; other work needs no booking.")
        if minutes is not None and not 1 <= minutes <= HARD_MAX_MINUTES:
            raise MachineError("--minutes must be between 1 and %d." % HARD_MAX_MINUTES)
        me, started = os.getpid(), start_time(os.getpid())
        if not started:
            raise MachineError("ps gives no start time for this process, so a booking could not be checked later.")
        self.settle()
        with self.open() as db:
            if rejoin:
                row = self.open_row(db, rejoin)
                if row["owner"] != who["id"]:
                    raise MachineError("%s belongs to %s." % (rejoin, row["owner_name"]))
                if row["state"] != "waiting" or row["runner_pid"]:
                    raise MachineError("%s still has its job; nothing to rejoin." % rejoin)
                if minutes is not None and minutes > row["minutes"]:
                    raise MachineError("a rejoined booking can't get longer than its %d minutes." % row["minutes"])
                db.execute("UPDATE bookings SET runner_pid=?, runner_start=?, boot=?, hold_until=NULL, minutes=?, "
                           "why=?, label=?, own_lock=?, quiet=?, detail='' WHERE id=?",
                           (me, started, boot_id(), minutes or row["minutes"], why or row["why"],
                            label or row["label"], int(own_lock), int(quiet), rejoin))
                return dict(self.find(db, rejoin))
            if minutes is None or why is None:
                raise MachineError("say --minutes and --why.")
            mine = db.execute("SELECT id FROM bookings WHERE owner=? AND state IN ('waiting', 'running')",
                              (who["id"],)).fetchall()
            if len(mine) >= self.settings["per_owner"]:
                raise MachineError("you already have %d open bookings (%s); cancel or rejoin one."
                                   % (len(mine), ", ".join(r["id"] for r in mine)))
            booking = "mt-" + os.urandom(4).hex()
            place = db.execute("SELECT COALESCE(MAX(place), 0) + 1 FROM bookings").fetchone()[0]
            allowed = minutes <= self.settings["max_minutes"] or self.is_manager(who)
            db.execute("INSERT INTO bookings (id, place, owner, owner_name, minutes, why, label, own_lock, quiet, "
                       "allowed, state, created_at, boot, runner_pid, runner_start) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,'waiting',?,?,?,?)",
                       (booking, place, who["id"], who["name"], minutes, why, label, int(own_lock), int(quiet),
                        int(allowed), time.time(), boot_id(), me, started))
            return dict(self.find(db, booking))

    def cancel(self, who, booking):
        self.settle()
        with self.open() as db:
            row = self.open_row(db, booking)
            if row["owner"] != who["id"]:
                self.manager_only(who, "cancel another employee's booking")
            if row["state"] == "running":
                if gone(row, row["runner_pid"], row["runner_start"]):  # nobody is left to act on the flag
                    raise MachineError("%s can't be stopped from here. Its job is gone; %s. It holds the line until "
                                       "that is cleared up (docs/machine.md, \"What it stops\")."
                                       % (booking, row["detail"] or "its command isn't cleaned up yet"))
                db.execute("UPDATE bookings SET cancel=1 WHERE id=?", (booking,))
                return "%s is being stopped" % booking
            db.execute("UPDATE bookings SET state='cancelled', cancel=1, ended_at=?, detail=? WHERE id=?",
                       (time.time(), "cancelled by %s" % who["name"], booking))
            return "%s left the line" % booking

    def move(self, who, booking, before=None):
        """Put a waiting booking before another one, or first in the line."""
        self.manager_only(who, "change the order")
        with self.open() as db:
            for each in [booking] + ([before] if before else []):
                if self.open_row(db, each)["state"] != "waiting":
                    raise MachineError("%s is running; only waiting bookings move." % each)
            line = [r["id"] for r in db.execute("SELECT id FROM bookings WHERE state='waiting' ORDER BY place")
                    if r["id"] != booking]
            if before == booking:
                raise MachineError("a booking can't move before itself.")
            line.insert(line.index(before) if before else 0, booking)
            base = db.execute("SELECT COALESCE(MAX(place), 0) FROM bookings").fetchone()[0]
            for step, each in enumerate(line, 1):
                db.execute("UPDATE bookings SET place=? WHERE id=?", (base + step, each))
        return "the line is now: %s" % ", ".join(line)

    def allow(self, who, booking):
        self.manager_only(who, "allow a longer booking")
        with self.open() as db:
            row = self.open_row(db, booking)
            db.execute("UPDATE bookings SET allowed=1 WHERE id=?", (booking,))
        return "%s may use %d minutes" % (booking, row["minutes"])

    def expected_start(self, booking):
        """When `booking` would start if everybody before it uses all their minutes. Reads only and starts no ps.
        A booking before it that still needs the manager's OK isn't counted; `booking` itself may need it."""
        now = at = time.time()
        with self.open() as db:
            for row in db.execute("SELECT * FROM bookings WHERE state IN ('waiting', 'running') "
                                  "ORDER BY state='waiting', place"):
                if row["id"] == booking:
                    break
                if row["state"] == "running":
                    at = max(now, (row["started_at"] or now) + row["minutes"] * 60)
                elif row["allowed"]:
                    at += row["minutes"] * 60
        return at

    def view(self):
        """The line as shown to people. Reads only: it settles nothing."""
        with self.open() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM bookings WHERE state IN ('waiting', 'running') "
                                                "ORDER BY state='waiting', place")]
            ended = [dict(r) for r in db.execute("SELECT * FROM bookings WHERE state NOT IN ('waiting', 'running') "
                                                 "ORDER BY ended_at DESC LIMIT 5")]
        at, now = time.time(), time.time()
        for row in rows:
            row["job_gone"] = gone(row, row["runner_pid"], row["runner_start"])
            if row["state"] == "running":
                at = max(now, (row["started_at"] or now) + row["minutes"] * 60)
            elif row["allowed"]:
                row["estimate"] = at
                at += row["minutes"] * 60
        running = any(r["state"] == "running" for r in rows)
        return {"line": rows, "ended": ended, "outside": "" if running else self.busy()}


class _Connection:
    """One short write transaction: BEGIN IMMEDIATE, so two callers can never see the same state and both act."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.db = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=60, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("BEGIN IMMEDIATE")
        except BaseException:
            self.db.close()
            raise
        return self.db

    def __exit__(self, kind, value, trace):
        try:
            self.db.execute("COMMIT" if kind is None else "ROLLBACK")
        finally:
            self.db.close()


def calm_wait(settings, why):
    """Seconds a booking may wait for a calm computer. A screen run needs the screen, not a quiet processor."""
    return 0 if why == "screen" else settings["calm_wait"]


def tag(row):
    """The lock's owner name for a booking. Unique per booking, in the characters lock.sh accepts."""
    return "%s.%s" % (re.sub(r"[^A-Za-z0-9_-]", "", row["owner_name"]).lower() or "employee", row["id"])


# ---- running one booking ---------------------------------------------------------------------------------

class Runner:
    """argv None: only wait for the turn (`machine place`)."""

    def __init__(self, line, row, argv, deadline=None):
        self.line, self.row, self.argv, self.deadline = line, row, argv, deadline
        self.id = row["id"]
        self.stopping = False
        self.child = None
        self.again = ("machine place --rejoin %s" if argv is None else "machine run --rejoin %s -- COMMAND") % self.id

    def on_signal(self, signum, frame):
        self.stopping = True

    def latest(self):
        with self.line.open() as db:
            return dict(self.line.find(db, self.id))

    def leave(self, why):
        with self.line.open() as db:
            db.execute("UPDATE bookings SET runner_pid=NULL, hold_until=?, detail=? WHERE id=? AND state='waiting'",
                       (time.time() + self.line.settings["left_hold"], why + "; place kept", self.id))
        say("%s: %s. Your place is kept for %d minutes: start a new job with `%s`, or free the place with "
            "`machine cancel %s`." % (self.id, why, self.line.settings["left_hold"] // 60, self.again, self.id))
        return RC_LEFT

    def called(self, until):
        """`machine place` at its turn: end, so that the job wakes the owner."""
        say("%s: IT IS YOUR TURN. Your place is kept until %s. Before then, run `machine run --rejoin %s -- COMMAND` "
            "directly in your session, or free the place with `machine cancel %s`."
            % (self.id, until, self.id, self.id))
        return 0

    def warn(self, needed):
        """Say it when the job may have to leave the line before its turn. Only advice: it never stops a booking."""
        try:
            start = self.line.expected_start(self.id)
        except (sqlite3.Error, OSError):
            return
        if self.deadline and start + needed > self.deadline:
            say("%s WARNING: it may not get its turn in this job. Estimated start: %s. It must start by %s, "
                "because the job's time limit includes the waiting. Either book later (`machine cancel %s` now), or "
                "stay in the line: if the job has to leave, your place is kept for %d minutes, and a new job with "
                "`%s` takes it again."
                % (self.id, stamp(start), stamp(self.deadline - needed), self.id,
                   self.line.settings["left_hold"] // 60, self.again))

    def run(self):
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, self.on_signal)
        shown, poll, looked = None, self.line.settings["poll"], None
        needed = 60  # to say it's the owner's turn and end; the command itself runs outside this job
        if self.argv is not None:
            needed += self.row["minutes"] * 60 + calm_wait(self.line.settings, self.row["why"])
        self.warn(needed)
        while True:
            row = self.latest()
            if row["state"] != "waiting":
                say("%s: %s (%s)" % (self.id, row["state"], row["detail"]))
                return RC_CANCELLED
            if self.stopping:
                return self.leave("its job was told to stop while waiting")
            if self.deadline and time.time() > self.deadline - needed:
                return self.leave("its job would end before the booking could finish")
            with self.line.open() as db:
                if self.line.find(db, self.id)["state"] != "waiting":
                    continue
                # While somebody runs, the full check (it starts ps for every booking) is once a minute.
                skip = looked is not None and time.monotonic() - looked < 60 and self.line.running_now(db)
                if not skip:
                    looked = time.monotonic()
                    started, why = self.line.try_start(db, self.id, only_place=self.argv is None)
            if skip:
                self.pause(poll)
                continue
            if started:
                return self.called(why) if self.argv is None else self.turn()
            if why != shown:
                say("%s waits for: %s" % (self.id, why))
                shown = why
            self.pause(poll)

    def pause(self, seconds):
        end = time.monotonic() + seconds
        while not self.stopping and time.monotonic() < end:
            time.sleep(min(0.2, seconds))

    def cancelled(self):
        try:
            return bool(self.latest()["cancel"])
        except (sqlite3.Error, OSError):
            return False  # a busy database must not end somebody's run; the limit still holds

    def turn(self):
        state, rc, detail, alone, stopped_all = "failed", 1, "the booking tool failed", None, True
        try:
            go, alone, busiest = self.calm()
            if go:
                state, rc, detail = self.command()
                if alone is False:
                    detail = "%s; not alone, busiest others at the start: %s" % (detail, busiest)
            elif self.stopping:
                state, rc, detail = "stopped", RC_STOPPED, "its job was stopped before the command started"
            else:
                state, rc, detail = "cancelled", RC_CANCELLED, "cancelled before the command started"
        except Exception as error:
            detail = "the booking tool failed: %r" % error
        finally:
            if self.child is not None:
                stopped, stopped_all = stop_group(self.child.pid, self.line.settings["grace"])
                if stopped and state == "done":
                    detail += "; processes left by the command were stopped"
                # Only now reap it: until here the unreaped child kept its pid, and so the group number, ours.
                if stopped_all or state == "done":
                    code = self.child.wait()
                    if state == "done":
                        rc = code if code >= 0 else 128 - code
            self.finish(state, rc, detail, alone, stopped_all)
        say("%s %s: %s, exit code %s" % (self.id, state, detail, rc))
        return rc

    def finish(self, state, rc, detail, alone, stopped_all):
        """Free the computer. If anything is left, the booking stays `running`, so the next one can't start."""
        with self.line.open() as db:
            if not stopped_all or not self.line.release(self.row):
                db.execute("UPDATE bookings SET detail=? WHERE id=?",
                           ("%s, but its processes, lock or marker could not be cleared" % detail, self.id))
                return
            if self.row["own_lock"]:
                rc_lock, left = self.line.lock("check")
                if left != "FREE":
                    detail += "; the command left the screen lock behind (%s)" % left
            db.execute("UPDATE bookings SET state=?, rc=?, detail=?, alone=?, ended_at=? WHERE id=?",
                       (state, rc, detail, None if alone is None else int(alone), time.time(), self.id))

    def calm(self):
        """Wait until the others are quiet. Returns (whether to start, alone, who is busy). alone is None when nobody
        looked: always for `screen`, and when stopped meanwhile."""
        look = self.row["why"] != "screen"
        end = time.monotonic() + calm_wait(self.line.settings, self.row["why"])
        while True:
            used, busiest = others_cpu() if look else (None, "")
            if self.stopping or self.cancelled():
                return False, None, ""
            if not look:
                return True, None, ""
            if used is not None and used <= self.line.settings["calm_cpu"]:
                return True, True, ""
            if time.monotonic() >= end:
                return True, False, busiest
            self.pause(self.line.settings["poll"])

    def command(self):
        """Run the command in its own process group. Returns (state, rc, detail)."""
        # The shell waits for "go" until its pid is on record, then becomes the command. If we die before that, it
        # reads end-of-file and exits, so there is never a command nobody knows about.
        gate = 'IFS= read -r go && [ "$go" = go ] || exit 125; exec "$@" </dev/null'
        self.child = child = subprocess.Popen(["/bin/sh", "-c", gate, "sh"] + self.argv, stdin=subprocess.PIPE,
                                              start_new_session=True, env=dict(os.environ, **{BOOKING_ENV: self.id}))
        began = start_time(child.pid)
        if not began:
            raise MachineError("ps gives no start time for the command")
        with self.line.open() as db:
            db.execute("UPDATE bookings SET child_pid=?, child_start=?, started_at=? WHERE id=?",
                       (child.pid, began, time.time(), self.id))
        watch = _Exit(child.pid)
        say("%s starts (at most %d minutes)" % (self.id, self.row["minutes"]))
        end = time.monotonic() + self.row["minutes"] * 60
        child.stdin.write(b"go\n")
        child.stdin.close()
        look = time.monotonic() + self.line.settings["poll"]
        while not watch.exited(0.5):
            if self.stopping:
                return "stopped", RC_STOPPED, "its job was stopped"
            if time.monotonic() >= end:
                return "limit", RC_LIMIT, "stopped at its limit of %d minutes" % self.row["minutes"]
            if time.monotonic() >= look:
                look = time.monotonic() + self.line.settings["poll"]
                if self.cancelled():
                    return "cancelled", RC_CANCELLED, "cancelled while running"
        return "done", None, "finished"  # turn() stops what is left of the group, then reads the exit code


class _Exit:
    """Notice that our child exited without reaping it, so its pid (and group number) can't be reused yet."""

    def __init__(self, pid):
        self.pid, self.queue, self.done = pid, None, False
        if hasattr(select, "kqueue"):
            self.queue = select.kqueue()
            try:
                self.queue.control([select.kevent(pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD,
                                                  select.KQ_NOTE_EXIT)], 0)
            except ProcessLookupError:
                self.done = True

    def exited(self, wait):
        if self.done:
            return True
        if self.queue is not None:
            self.done = bool(self.queue.control(None, 1, wait))
            return self.done
        time.sleep(wait)
        state = _ps("-o", "stat=", "-p", str(self.pid))
        self.done = state is not None and state.strip().startswith("Z")
        return self.done


# ---- commands --------------------------------------------------------------------------------------------

def add_arguments(parser):
    sub = parser.add_subparsers(dest="machine_command", required=True)
    parser.add_argument("--root", help="folder of the bookings (default: %s, or management/machine-time beside "
                                       "this home)" % ROOT_ENV)
    r = sub.add_parser("run", help="join the line, wait, run COMMAND alone; use it inside `synthetics job start`")
    r.add_argument("--minutes", type=int, help="the run's limit; it is stopped there")
    r.add_argument("--why", help="screen (needs the screen) or timing (needs a quiet computer)")
    r.add_argument("--label", help="what the line shows (default: the command's name)")
    r.add_argument("--own-lock", action="store_true", help="COMMAND takes the screen lock itself")
    r.add_argument("--quiet-marker", action="store_true", help="put up the quiet marker during the run")
    r.add_argument("--rejoin", metavar="ID", help="take a kept place again")
    r.add_argument("argv", nargs=argparse.REMAINDER, metavar="-- COMMAND")
    p = sub.add_parser("place", help="for a command that needs an open session: join the line without it, and end at "
                                     "your turn with the place kept; use it inside `synthetics job start`")
    p.add_argument("--minutes", type=int, help="the later run's limit")
    p.add_argument("--why", help="screen (needs the screen) or timing (needs a quiet computer)")
    p.add_argument("--label", help="what the line shows")
    p.add_argument("--rejoin", metavar="ID", help="wait in a kept place again")
    v = sub.add_parser("list", help="who runs now, who waits, and estimated starts")
    v.add_argument("--json", action="store_true")
    c = sub.add_parser("cancel", help="leave the line, or stop your running booking")
    c.add_argument("id")
    m = sub.add_parser("move", help="manager: put a waiting booking first, or before another")
    m.add_argument("id")
    m.add_argument("--before", metavar="ID")
    a = sub.add_parser("allow", help="manager: let a booking be longer than the limit")
    a.add_argument("id")
    f = sub.add_parser("clear", help="for work that isn't booked: exit 0 when no booking runs or is about to, else 1")
    f.add_argument("--wait", action="store_true", help="wait until it is clear")
    s = sub.add_parser("setup", help="manager: create the empty line")
    s.add_argument("--lock-script", required=True)
    s.add_argument("--marker", required=True)
    s.add_argument("--manager", required=True, help="the manager's employee ID")
    return parser


def show(view):
    lines = []
    for row in view["line"]:
        if row["state"] == "running":
            when = "RUNNING since %s" % stamp(row["started_at"]) if row["started_at"] else "RUNNING, waits for quiet"
        elif row["allowed"]:
            when = "about %s" % stamp(row["estimate"])
        else:
            when = "needs the manager's OK"
        note = row["detail"] or ("its job is gone" if row["job_gone"] else "")
        lines.append("%s  %-10s %3d min  %-6s  %s  %s%s" % (row["id"], row["owner_name"], row["minutes"], row["why"],
                                                          when, row["label"], "  [%s]" % note if note else ""))
    lines = lines or ["Nobody is in the line."]
    if view["outside"]:
        lines.append("Taken by work outside the line: %s" % view["outside"])
    if view["ended"]:
        lines.append("Ended:")
        lines += ["%s  %-10s %s  %s  %s" % (r["id"], r["owner_name"], stamp(r["ended_at"]), r["state"], r["detail"])
                  for r in view["ended"]]
    return "\n".join(lines)


def cli(args, home=None):
    try:
        return dispatch(args, home)
    except (MachineError, sqlite3.Error) as error:
        print("machine: %s" % error, file=sys.stderr)
        return 2


def dispatch(args, home):
    root = args.root or default_root(home)
    command = args.machine_command
    if command == "setup":
        who = actor()
        if not who["owner"] and who["id"] != args.manager:
            raise MachineError("only the manager sets this up.")
        print("ready: %s" % Line.create(root, args.lock_script, args.marker, args.manager).path)
        return 0
    line = Line(root)
    if command == "list":
        view = line.view()
        print(json.dumps(view, indent=2) if args.json else show(view))
        return 0
    if command == "clear":
        if line.inside():
            return 0  # part of the running booking itself
        while True:
            with line.open() as db:
                line.sweep(db)  # nothing after it can fail, so its record stays
                running = db.execute("SELECT id FROM bookings WHERE state='running'").fetchone()
                coming = line.next_waiting(db)  # it may start any second, also between two bookings
            busy = running["id"] if running else "%s waits for its turn" % coming["id"] if coming else line.busy()
            if not busy or not args.wait:
                print("busy: %s" % busy if busy else "clear")
                return 1 if busy else 0
            time.sleep(line.settings["poll"])
    who = actor()
    if command == "cancel":
        print(line.cancel(who, args.id))
        return 0
    if command == "move":
        print(line.move(who, args.id, args.before))
        return 0
    if command == "allow":
        print(line.allow(who, args.id))
        return 0
    argv = None  # `place`: no command yet
    if command == "run":
        argv = args.argv[1:] if args.argv[:1] == ["--"] else list(args.argv)
        if not argv:
            raise MachineError("machine run needs a command after --.")
    inside = line.inside()
    if inside:
        raise MachineError("this already runs inside booking %s; a second one would wait for itself." % inside)
    deadline = job_deadline()
    if (deadline and argv and args.minutes
            and time.time() + args.minutes * 60 + calm_wait(line.settings, args.why) + 60 > deadline):
        raise MachineError("this job ends too soon for %d minutes; start it with --max-seconds 21600." % args.minutes)
    # A rejoined booking keeps its label unless a new one is given.
    label = args.label or ("" if args.rejoin else os.path.basename(argv[0]) if argv else "for an open session")
    row = line.book(who, args.minutes, args.why, " ".join(label.split())[:80], own_lock=bool(argv) and args.own_lock,
                    quiet=bool(argv) and args.quiet_marker, rejoin=args.rejoin)
    say("%s booked: %d minutes, %s" % (row["id"], row["minutes"], row["why"]))
    return Runner(line, row, argv, deadline).run()


def main(argv=None):
    parser = add_arguments(argparse.ArgumentParser(prog="machine", description="Book this computer for work that "
                                                                              "must run alone (docs/machine.md)."))
    return cli(parser.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
