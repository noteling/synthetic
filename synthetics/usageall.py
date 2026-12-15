"""Owner usage across a single root. No Store opens or migrations; never return a full why block."""
import hashlib
import json
import shlex
import sqlite3
from contextlib import closing
from decimal import Decimal, localcontext

from . import authority, capture, companyjoin, costwhy, sqlro, weekly


class _WeeklyReader:
    """The read interface for weekly.load, without opening a Store."""
    def __init__(self, home, db):
        self.home, self.db = home, db

    def routed_by(self, to):
        return any(to in (json.loads(data).get("routes") or [])
                   for data, in self.db.execute("SELECT data FROM channels"))

    def consent(self, raw):
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='weekly_state'").fetchone():
            return False, False
        row = self.db.execute("SELECT data FROM weekly_state WHERE id='local'").fetchone()
        state = json.loads(row[0]) if row else {}
        digest = hashlib.sha256(raw).hexdigest()
        enabled = state.get("enabled") == digest
        return enabled, enabled and state.get("pace") == digest


def _weekly(reader, at):
    try:
        p, raw = weekly.load(reader, reader.home / "weekly.json")
    except FileNotFoundError:
        return {"status": "missing"}
    except (ValueError, LookupError, OSError, TypeError, AttributeError, ArithmeticError):
        return {"status": "invalid"}
    runs = (json.loads(data) for data, in reader.db.execute("SELECT data FROM runs ORDER BY rowid"))
    r = weekly.compute(runs, at, p)
    value = r["value"]
    rolling = p["window"]["kind"] == "rolling7d"
    with localcontext() as ctx:
        ctx.prec = 800
        remaining = None if value is None else str(p["allowance"] - value)
    notices, pacing = reader.consent(raw)
    result = dict(status="configured", unit=p["unit"], executor=p["executor"], window=p["window"],
                  fields=sorted(p.get("token_fields", [])), cap=str(p["allowance"]),
                  known=None if value is None else str(value), remaining=remaining, level=r["level"],
                  partial=bool(weekly.incomplete(r, p) or not r["earliest"] or r["earliest"] > r["start"]),
                  notices=notices, pacing=pacing)
    result["next_expiry" if rolling else "reset"] = r["next"].isoformat() if r["next"] else None
    return result


def _totals(employees):
    groups = {}
    for employee in employees:
        row = employee["weekly"]
        if row["status"] == "configured":
            basis = {k: row[k] for k in ("unit", "executor", "window", "fields")}
            groups.setdefault(json.dumps(basis, sort_keys=True), []).append(row)
    for key, rows in groups.items():
        caps = {Decimal(r["cap"]) for r in rows}
        values = [Decimal(r["known"]) for r in rows if r["known"] is not None]
        with localcontext() as ctx:
            ctx.prec = 800
            yield dict(json.loads(key), homes=len(rows), known=str(sum(values)) if values else None,
                       reference_cap=rows[0]["cap"] if len(caps) == 1 else None,
                       partial=any(r["partial"] for r in rows) or len(rows) != len(employees))


def _row(home, at):
    today = at.date().isoformat()
    db = home / "state.sqlite3"
    if db.is_symlink() or (home / "humans.json").is_symlink():
        raise ValueError("linked input")
    with closing(sqlro.connect_ro(db)) as conn:
        conn.execute("BEGIN")
        identity = conn.execute("SELECT data FROM identity LIMIT 1").fetchone()
        employee = json.loads(identity[0])["id"]
        works = {}
        for data, in conn.execute("SELECT data FROM works"):
            work = json.loads(data)
            works[work["id"]] = work
        runs = (json.loads(data) for data, in conn.execute("SELECT data FROM runs ORDER BY rowid"))
        why = costwhy.why(runs, works, capture.humans(home), home=shlex.quote("./" + home.name), today=today)
        estimate = _weekly(_WeeklyReader(home, conn), at)
    return {"employee": employee, "weekly": estimate, "week": why["week"],
            "top_waker": next(iter(why["woke_by"]), None),
            "suggestion": next(iter(why["suggestions"]), None)}


def report(home):
    authority.owner_only("usage --all-homes")
    at = weekly.now()
    employees = []
    for target in companyjoin.homes_of(home, True):
        try:
            employees.append(_row(target, at))
        except (sqlite3.Error, OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
            raise ValueError("cannot read usage for %s (%s)" % (target.name, type(exc).__name__)) from None
    return {"employees": employees, "weekly_totals": list(_totals(employees))}
