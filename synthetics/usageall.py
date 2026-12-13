"""Owner usage across a single root. No Store opens or migrations; never return a full why block."""
import json
import shlex
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

from . import authority, capture, companyjoin, costwhy, sqlro


def _row(home, today):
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
    return {"employee": employee, "week": why["week"],
            "top_waker": next(iter(why["woke_by"]), None),
            "suggestion": next(iter(why["suggestions"]), None)}


def report(home):
    authority.owner_only("usage --all-homes")
    today = datetime.now(timezone.utc).date().isoformat()
    employees = []
    for target in companyjoin.homes_of(home, True):
        try:
            employees.append(_row(target, today))
        except (sqlite3.Error, OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
            raise ValueError("cannot read usage for %s (%s)" % (target.name, type(exc).__name__)) from None
    return {"employees": employees}
