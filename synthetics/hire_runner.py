"""One owner poll. Only delivery of a recorded outcome may be retried."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import authority, hire, hire_profiles
from .store import Store

CLAIM = "hire.runner.claim"
STEP = "hire.runner.step"
RESULT = "hire.runner.result"
SENT = "hire.runner.reported"


def _record(store, action, employee, **data):
    with store._tx():
        store._audit(action, employee, data)


def _pickup(store, employee):
    # Serialize even across two runner processes. Never expire a claim.
    with store._tx():
        row = store.db.execute(
            "SELECT action,data FROM audit WHERE record_id=? AND action IN (?,?,?,?) "
            "ORDER BY seq DESC LIMIT 1", (employee, CLAIM, STEP, RESULT, SENT)).fetchone()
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
    result = dict(employee=employee, state="started" if ok else "stopped", step=step)
    _record(store, RESULT, employee, state=result["state"], step=step)
    return result


def _report(store, result):
    employee = result["employee"]
    ok = result["state"] == "started"
    store.feed("hire-runner", "Hire {employee}: {state} at {step}. ".format(**result) +
               ("Confirm first reply separately." if ok else "Inspect partial setup. Do not retry."),
               source="hire-runner", external_id="hire-result-" + employee,
               level="normal" if ok else "urgent")
    _record(store, SENT, employee)


def _orphans(root, actor, published):
    # Advisory only: a request can still be between file creation and enqueue.
    for child in sorted(root.iterdir()):
        if child.name == "company" or child.is_symlink() or not child.is_dir():
            continue
        record = hire.read_record(child)
        if (record and record.get("version") == 2 and record.get("hired_by") == actor
                and isinstance(record.get("employee"), str) and record["employee"] not in published):
            yield dict(directory=child.name, state="unpublished")


def consume(manager, actor, pin, *, agents, start):
    """Trusted arguments from owner installation. start(plan, stage) must attest success."""
    check = hire_profiles._check
    check(authority.SESSION_ENV not in os.environ and authority.HOME_ENV not in os.environ, "session")
    manager = Path(manager)
    check(manager.resolve() == manager and actor and authority.home_identity(manager) == actor, "manager")
    hire._no_company_mode(manager, "hire runner")
    results = []
    with Store(manager) as store:
        store._refuse_sealed()
        published = [row[0] for row in store.db.execute(
            "SELECT DISTINCT record_id FROM audit WHERE action=?", (hire_profiles.REQUEST,))]
        for employee in published:
            check(re.fullmatch("employee-[a-f0-9]{32}", employee), "request")
            action, data = _pickup(store, employee)
            if action == SENT:
                continue
            if action in (CLAIM, STEP):
                results.append(dict(employee=employee, state="claimed", step=data["step"]))
                continue
            result = (dict(data, employee=employee) if action == RESULT else
                      _run(store, employee, pin, agents, start))
            _report(store, result)
            results.append(result)
        results.extend(_orphans(manager.parent, actor, set(published)))
    return results
