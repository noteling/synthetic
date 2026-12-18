"""One owner poll. Only delivery of a recorded outcome may be retried."""
from __future__ import annotations

import fcntl
import json
import stat
from contextlib import contextmanager
import os
import re
from pathlib import Path

from . import authority, hire, hire_profiles
from .store import Store

CLAIM = "hire.runner.claim"
STEP = "hire.runner.step"
RESULT = "hire.runner.result"
RECONCILED = "hire.runner.reconciled"
SENT = "hire.runner.reported"


def _record(store, action, employee, **data):
    with store._tx():
        store._audit(action, employee, data)


def _pickup(store, employee):
    # Serialize even across two runner processes. Never expire a claim.
    with store._tx():
        row = store.db.execute(
            "SELECT action,data FROM audit WHERE record_id=? AND action IN (?,?,?,?,?) "
            "ORDER BY seq DESC LIMIT 1", (employee, CLAIM, STEP, RESULT, SENT, RECONCILED)).fetchone()
        if row:
            return row[0], json.loads(row[1])
        store._audit(CLAIM, employee, {"step": "preflight"})
        return None, {}


def _run(store, employee, pin, agents, start):
    step = "preflight"

    def stage(name):
        nonlocal step
        if name not in ("relay", "config", "routes", "worker", "doctor", "verify"):
            raise ValueError("unknown runner step")
        step = name
        _record(store, STEP, employee, step=step)

    ok = False
    try:
        plan = hire_profiles.preflight(store.home, employee, pin, agents=agents)
        ok = start(plan, stage) is True
    except hire.HireError as exc:
        if re.fullmatch(r"hire_[a-z_]{1,32}", exc.code):
            step = exc.code[5:]
    except Exception:
        # Never put exception text (paths, subprocess output etc) in the inbox.
        pass
    result = dict(employee=employee, state="started" if ok else ("uncertain" if step == "cleanup" else "stopped"), step=step)
    _record(store, RESULT, employee, state=result["state"], step=step)
    return result


def _report(store, result):
    employee = result["employee"]
    ok = result["state"] == "started"
    store.feed("hire-runner", "Hire {employee}: {state} at {step}. ".format(**result) +
               ("Confirm first reply separately." if ok else "Inspect partial setup. Do not retry."),
               source="hire-runner", external_id="hire-result-" + employee,
               level="normal" if ok else "urgent")
    _record(store, SENT, employee, state=result["state"], step=result["step"])


def _orphans(root, actor, published):
    # Advisory only: a request can still be between file creation and enqueue.
    for child in sorted(root.iterdir()):
        if child.name == "company" or child.is_symlink() or not child.is_dir():
            continue
        record = hire.read_record(child)
        if (record and record.get("version") == 2 and record.get("hired_by") == actor
                and isinstance(record.get("employee"), str) and record["employee"] not in published):
            yield dict(directory=child.name, state="unpublished")


@contextmanager
def _exclusive(manager, actor):
    check = hire_profiles._check
    check(authority.SESSION_ENV not in os.environ and authority.HOME_ENV not in os.environ, "session")
    manager = Path(manager)
    check(manager.resolve() == manager and actor and authority.home_identity(manager) == actor, "manager")
    hire._no_company_mode(manager, "hire runner")
    path = manager / ".hire-runner.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        meta = os.fstat(fd)
        check(stat.S_ISREG(meta.st_mode) and meta.st_uid == os.getuid()
              and not meta.st_mode & 0o077 and meta.st_nlink == 1, "lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise hire.HireError("hire_busy", "runner busy") from None
        with Store(manager) as store:
            store._refuse_sealed()
            yield store
    finally:
        os.close(fd)


def reconcile(manager, actor, employee):
    """Owner acknowledgement only. Never unclaim or resume this hire."""
    with _exclusive(manager, actor) as store, store._tx():
        row = store.db.execute(
            "SELECT action,data FROM audit WHERE record_id=? AND action IN (?,?) "
            "ORDER BY seq DESC LIMIT 1", (employee, SENT, RECONCILED)).fetchone()
        hire_profiles._check(row and row[0] == SENT and
                             json.loads(row[1])["state"] in ("uncertain", "stopped"), "reconcile")
        store._audit(RECONCILED, employee, {})


def consume(manager, actor, pin, *, agents, start):
    """Trusted arguments from owner installation. start(plan, stage) must attest success."""
    results = []
    with _exclusive(manager, actor) as store:
        published = [row[0] for row in store.db.execute(
            "SELECT record_id FROM audit WHERE action=? GROUP BY record_id ORDER BY MIN(seq)",
            (hire_profiles.REQUEST,))]
        for employee in published:
            hire_profiles._check(re.fullmatch("employee-[a-f0-9]{32}", employee), "request")
            action, data = _pickup(store, employee)
            if action == RECONCILED:
                continue
            if action == SENT:
                if data["state"] != "started":
                    results.append(dict(employee=employee, state="blocked", step=data["step"]))
                    break
                continue
            if action in (CLAIM, STEP):
                # No other poll holds the lock: a previous process died mid-hire.
                data = dict(state="uncertain", step=data["step"])
                _record(store, RESULT, employee, **data)
                action = RESULT
            result = (dict(data, employee=employee) if action == RESULT else
                      _run(store, employee, pin, agents, start))
            _report(store, result)
            results.append(result)
            if result["state"] != "started":
                break
        results.extend(_orphans(store.home.parent, actor, set(published)))
    return results


def main(argv=None):
    import argparse
    from . import hire_control

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    poll = commands.add_parser("poll")
    ack = commands.add_parser("reconcile", help="after manual repair only; never retries")
    for command in (poll, ack):
        command.add_argument("manager", type=Path)
        command.add_argument("actor")
    ack.add_argument("employee")
    poll.add_argument("manifest_sha256")
    poll.add_argument("agents", type=Path)
    poll.add_argument("routes", type=Path)
    poll.add_argument("key_file", type=Path)
    poll.add_argument("key_hash")
    poll.add_argument("relay_plist", type=Path)
    poll.add_argument("relay_sha256")
    poll.add_argument("undo", type=Path)
    args = parser.parse_args(argv)

    def start(plan, stage):
        return hire_control.start(plan, stage, args.manager, args.agents, args.routes,
                                  args.key_file, args.key_hash, args.relay_plist,
                                  args.relay_sha256, args.undo, hire_control.Control())

    try:
        if args.command == "reconcile":
            reconcile(args.manager, args.actor, args.employee)
            return 0
        results = consume(args.manager, args.actor, args.manifest_sha256,
                          agents=args.agents, start=start)
    except Exception as exc:
        print(json.dumps({"error": exc.code if isinstance(exc, hire.HireError) else "poll_failed"}))
        return 2
    if results:
        print(json.dumps(results))
    return int(any(r["state"] != "started" for r in results))


if __name__ == "__main__":
    raise SystemExit(main())
