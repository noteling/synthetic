"""Read-only attention sources. Sources emit (group, row), never actions."""
import json
import math
import os
import re
from datetime import datetime, timezone

from . import capture, desk_fix, docket, lookout, needs, projectlog, remoteproject, roster, sharedstatus
from .store import SEALED_FILE

GROUPS = ("needs_you", "worth_noticing", "blockers", "you_could")
RECENT_LIMIT = 50


def _row(home, employee, title, at, kind, key, project=None):
    ref = dict(kind=kind, id=key)
    if project:
        ref["project"] = project
    namespace = project if kind == "notice" else home
    return dict(id=f"{namespace}:{key}", employee=employee, home=home, title=title,
                timestamp=at, ref=ref)


def _rows(rows, required, optional=()):
    """Check only fields projected by Desk. One damaged row must not hide its neighbors."""
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        if not all(isinstance(row.get(k), str) and row[k] for k in required):
            continue
        if all(row.get(k) is None or isinstance(row[k], str) for k in optional):
            yield row


def _name(status, home):
    name = status.get("name")
    return name if isinstance(name, str) and name else home.name


def _mark(line, prefix):
    if line.startswith(prefix):
        label = line[len(prefix):].strip()
        if label and not label.startswith("["):
            return label
    return None


# The line a manager puts above a message to say who is speaking: "🟦 Codex · Synthetics".
_HEADER = re.compile("[🟥🟧🟨🟩🟦🟪🟫⬛⬜🔴🟠🟡🟢🔵🟣🟤⚫⚪]\ufe0f? [^·]{1,40} · [^·]{1,40}")
_NEED = "NEED FROM YOU:"


def _opening(body):
    """The first line that says something, without a manager's header or a leading NEED FROM YOU."""
    lines = body.splitlines() or [""]
    rest = lines
    if _HEADER.fullmatch(lines[0].strip()):
        rest = [line for line in lines[1:] if line.strip()]
    if rest and rest[0].strip().startswith(_NEED):
        after = rest[0].strip()[len(_NEED):].strip()
        rest = [after] if after else [line for line in rest[1:] if line.strip()]
    return rest[0].strip() if rest else lines[0]


def question_title(body, approval, need=None):
    """(group, title). A need says its own title; for a plain question it is read from the text."""
    if need and not approval:
        return "needs_you", need["title"]
    first = (body.splitlines() or [""])[0]
    label = None if approval else _mark(first, "[suggest] ")
    if label:
        return "you_could", docket.summary(label)
    opening = _opening(body)
    return "needs_you", docket.summary((None if approval else _mark(opening, "[do] ")) or opening)


def asks_to_do(body, approval, need=None):
    """The owner has to do something himself, so the card offers Done. Never for an approval."""
    if need and not approval:
        return need["kind"] in needs.TO_DO
    return not approval and _mark(_opening(body), "[do] ") is not None


def _questions(scope, home, status):
    dock = status.get("docket")
    if not isinstance(dock, dict) or not isinstance(dock.get("items"), list):
        return
    seen = set()
    for item in dock["items"]:
        qid = item.get("question_id") if isinstance(item, dict) else None
        if not isinstance(qid, str) or qid in seen:
            continue
        seen.add(qid)
        record = scope.question(home, qid)
        if not record or record.get("error") or not isinstance(record.get("body"), str):
            continue
        created = record.get("created_at")
        if not isinstance(created, str) or not created:
            continue
        group, title = question_title(record["body"], record.get("approval") is not None)
        yield group, _row(home.name, _name(status, home), title, created, "question", qid)


READERS = 8  # child processes one request may run at once


def together(read, items):
    """Results in the order given. Each read is its own process that repeats every access
    check, so running them side by side changes only the wait. The first error in that
    order is raised, after all of them have ended."""
    from concurrent.futures import ThreadPoolExecutor  # only the service needs it, not its readers
    items = list(items)
    if len(items) < 2:
        return [read(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(READERS, len(items))) as pool:
        return list(pool.map(read, items))


def _moved(home):
    """`home extract --move` sealed it: that employee works elsewhere now, so nothing here is missing."""
    return os.path.exists(str(home / SEALED_FILE))  # Path.exists raises on 3.9 if the folder can't be read


def owner_inbox(scope):
    """V2 members are explicit. A missing row or failed read is never an empty success."""
    states = {}
    expected = sum(not _moved(member.home) for member in scope.members.values())

    def cards(scope):
        homes = list(scope.homes())
        members = [scope.members[home.name] for home in homes]
        for home, member, (state, rows) in zip(homes, members, scope.all_owner_questions(members)):
            states[member.employee] = state
            name = _name(sharedstatus.read(home) or {}, home)
            for item in rows:
                card = _row(home.name, name, item["title"], item["created_at"], "question", item["id"])
                card["employee_id"] = member.employee
                card["body"] = item["body"]
                for flag in ("approval", "answer", "do"):  # what the card may offer; the write checks again
                    card[flag] = item.get(flag) is True
                if item.get("need"):
                    card["need"] = item["need"]
                if item.get("request"):  # an approval he can decide here: {id, action, answer_by}
                    card["request"] = item["request"]
                yield item["group"], card

    data = inbox(scope, (cards,))
    live = {r["home"] for r in data["needs_you"]}
    data["team"] = team(scope, data["as_of"], set(), live=live)
    visible = {row["employee_id"] for row in data["team"]}
    for group in ("needs_you", "you_could"):
        data[group] = [r for r in data[group] if r["employee_id"] in visible]
    data["questions_incomplete"] = len(visible) != expected
    for row in data["team"]:
        employee = row["employee_id"]
        row["questions_state"] = states.get(employee, "error")
        if row["questions_state"] == "ok":
            row["needs_count"] = sum(r["employee_id"] == employee for r in data["needs_you"])
        else:
            data["questions_incomplete"] = True
    return data


def questions(scope):
    for home in scope.homes():
        yield from _questions(scope, home, sharedstatus.read(home) or {})


def local(scope):
    """Use shared status as an index only; confirm every question via the keyed channel."""
    root = scope.root
    people = {}
    blockers = []
    # Even an out-of-scope home can make a project author ambiguous.
    for home in lookout.homes(root):
        if home.is_symlink():
            continue
        status = sharedstatus.read(home)
        if not status:
            continue
        visible = scope.home(home.name) is not None
        name = _name(status, home)
        author = status.get("employee")
        if isinstance(author, str) and author:
            if not visible or author in people or remoteproject.is_company(home):
                people[author] = None
            else:
                people[author] = (home.name, name)
        if not visible:
            continue
        recipients = {}
        for group, question in _questions(scope, home, status):
            recipients[question["ref"]["id"]] = scope.human
            yield group, question
        for work in _rows(status.get("works"), ("id", "title"),
                          ("updated_at", "published", "waiting_for", "wake_at")):
            if work.get("status") != "waiting" or work.get("routine"):
                continue
            linked = work.get("waiting_question_ids") or []
            if not isinstance(linked, list) or not all(isinstance(q, str) for q in linked):
                continue
            row = _row(home.name, name, work["title"], work.get("updated_at"), "work", work["id"])
            row.update(waiting_for="" if linked else work.get("waiting_for") or "", wake_at=work.get("wake_at"),
                       on_whom=sorted({recipients[q] for q in linked if recipients.get(q)}), since=None)
            blockers.append((row, work.get("published")))

    published = set()
    for project in lookout.projects(root):
        entries, posters = capture.local_board(root, project)
        allowed = {author: person for author, person in people.items() if person and author in posters}
        if not allowed:
            continue
        try:
            board = projectlog.fold(entries)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        for item in board["backlog"].values():
            if item["owner"] not in allowed:
                continue
            home, name = allowed[item["owner"]]
            if item["status"] == "waiting":
                published.add((project, home, item["work_id"]))
            if item["status"] == "done":
                yield "worth_noticing", _row(home, name, item["title"], item["at"], "work",
                                            item["work_id"], project)
        for post in board["posts"].values():
            if post["redacted"] or post["reply_to"] is not None or post["author"] not in allowed:
                continue
            title = _mark((post["topic"].splitlines() or [""])[0], "[notice] ")
            if title:
                home, name = allowed[post["author"]]
                yield "worth_noticing", _row(home, name, title, post["at"], "notice", post["id"], project)

    for row, project in blockers:
        if (project, row["home"], row["ref"]["id"]) in published:
            row["ref"]["project"] = project
        yield "blockers", row


def _instant(row):
    stamp = row.get("timestamp")
    if isinstance(stamp, str):
        try:
            value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if value.tzinfo is not None:
                return value.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    return datetime.min.replace(tzinfo=timezone.utc)


def inbox(scope, sources=(local,)):
    """Compose authorized projections. Collapse identical copies; omit conflicting IDs."""
    data = {group: [] for group in GROUPS}
    unique = {}
    for source in sources:
        for group, row in source(scope):
            key = row["id"]
            if unique.setdefault(key, (group, row)) != (group, row):
                unique[key] = None
    for item in unique.values():
        if item is not None:
            group, row = item
            data[group].append(row)

    # Stable second sort keeps ascending IDs for equal instants, even newest first.
    for group, rows in data.items():
        if group != "blockers":
            rows.sort(key=lambda row: row["id"] if group == "worth_noticing" else row["ref"]["id"])
        rows.sort(key=_instant, reverse=group == "worth_noticing")
    del data["worth_noticing"][RECENT_LIMIT:]
    data["as_of"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return data


def _today(usage, day):
    if not isinstance(usage, dict) or usage.get("day") != day:
        return None
    runs, unknown, cost = (usage.get(k) for k in ("runs", "unknown_cost_runs", "cost_usd"))
    if (type(runs) is not int or type(unknown) is not int or not 0 <= unknown <= runs
            or type(cost) not in (float, int) or not 0 <= cost < math.inf):
        return None
    return dict(runs=runs, unknown_cost_runs=unknown, cost_usd=cost, window_start=day+"T00:00:00Z")


def _state(view, human, slug, closed, *, live=None):
    status = view["status"]
    session = status.get("session")
    if not isinstance(session, dict) or session.get("state") not in ("idle", "running"):
        return "unknown", None
    service = view["service"]
    if not service["worker_alive"]:
        if service["lock_pid"] or service["worker_pid"]:
            return "blocked", "Worker down"
        return "unknown", None
    state = view["session"]["state"]
    if state == "running":
        return "working", None
    if state not in ("idle", "paused"):
        return "unknown", None
    pause = session.get("paused")
    if pause:
        if isinstance(pause, dict) and pause.get("reason") == "daily_limit":
            return "blocked", "Daily limit reached"
        return "blocked", "Paused"
    if live is not None:
        # In v2 never infer a need from a stale or unshared status row.
        return ("blocked", "Waiting on you") if slug in live else ("waiting", None)
    for question in status.get("questions_open") or []:
        if (isinstance(question, dict) and question.get("to") == human
                and (slug, question.get("id")) not in closed):
            return "blocked", "Waiting on you"
    return "waiting", None


def _next_check(status, now):
    wakes = []
    for work in status.get("works") or []:
        if not isinstance(work, dict) or work.get("status") != "waiting":
            continue
        wake = lookout._parse(work.get("wake_at"))
        if wake and wake.tzinfo and wake > now:
            wakes.append(wake)
    if wakes:
        return min(wakes).astimezone(timezone.utc)


def _roster(root):
    """(people, whole) from the company log. A plain setup makes no log: nobody listed, and that is the whole truth.
    `whole` is False if the log is there but some of it can't be read: whoever is missing may be listed, or retired."""
    try:
        with open(root / roster.COMPANY / "log.jsonl", encoding="utf-8") as log:
            rows = [json.loads(line) for line in log if line.strip()]
        return roster.company_fold(rows)["people"], True  # refuses a row that is no log entry
    except FileNotFoundError:
        return {}, True
    except Exception:  # noqa: BLE001 - as in lookout.company, which skips what it can't read
        return lookout.company(root)["people"], False


def _health(home, employee, view, now, rosters):
    """Separate from activity: even a running session can have impaired delivery."""
    person, whole = None, False  # A home on a company server has no roster here to ask.
    if not remoteproject.is_company(home):
        if home.parent not in rosters:
            rosters[home.parent] = _roster(home.parent)
        people, whole = rosters[home.parent]
        person = people.get(employee)
    if person and person.get("retired"):
        return "retired"

    if view is None:
        return "unknown"
    service = view["service"]
    pid = service.get("lock_pid")
    if type(pid) is not int or pid <= 0:
        return "unknown"
    if not service.get("worker_alive"):
        return "down" if not lookout._alive(pid) else "unknown"

    # Idle workers don't heartbeat. Fresh means from this worker's lifetime,
    # not just "recent". The MCP server can also publish, so status.pid need
    # not be the worker PID.
    runtime = lookout._json(home / "runtime.state.json") or {}
    status = view["status"]
    started = lookout._parse(runtime.get("started_at"))
    written = lookout._parse(status.get("written_at"))
    if (type(runtime.get("pid")) is not int or runtime["pid"] != pid
            or service.get("worker_pid") != pid or not started or not written
            or not started <= written <= now
            or view["session"]["state"] not in ("running", "idle", "paused")):
        return "unknown"

    session = status["session"]
    if session.get("state") not in ("idle", "running"):
        return "unknown"
    pause = session.get("paused")
    if pause:
        return "limit" if pause.get("reason") == "daily_limit" else "paused"
    works = status["works"]
    complete = isinstance(works, list)
    for work in works if complete else ():
        if not isinstance(work, dict):
            complete = False
        elif "routine" in work:
            flag = work["routine"].get("quarantined")
            if flag is True:
                return "quarantine"
            if flag is not False:
                complete = False
    problems = status["outbox_stuck"]["problems"]
    for key in ("no_route", "uncertain", "stalled"):
        count = problems.get(key)
        if type(count) is not int or count < 0:
            complete = False
        elif count:
            return "route"
    if (complete and (person.get("kind") == "employee" if person else whole)
            and "paused" in session and pause is None):
        return "up"
    return "unknown"


def team(scope, as_of, closed, *, live=None):
    """Enrolled owner only. A failed identity check is not an unknown-state employee. Moved homes are left out."""
    rows = []
    rosters, asked = {}, {}
    now = lookout._parse(as_of)
    for home in scope.homes():
        if _moved(home):
            continue
        employee = scope.members[home.name].employee
        try:
            view = lookout.liveness(home, lookout.UnknownAgents(), now)
            status = view["status"] or {}
            state, reason = _state(view, scope.human, home.name, closed, live=live)
            wake = _next_check(status, now) if state == "waiting" else None
        except (ValueError, TypeError, AttributeError, OverflowError, OSError):
            view = None
            status = sharedstatus.read(home) or {}
            state, reason, wake = "unknown", None, None
        if status.get("employee") != employee or not scope.home(home.name):
            continue
        try:
            health = _health(home, employee, view, now, rosters)
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError, OSError):
            health = "unknown"  # Incomplete health evidence must not change activity.
        row = dict(employee_id=employee, employee=_name(status, home), state=state, health=health,
                   reason=reason, today=_today(status.get("usage_today"), as_of[:10]))
        try:
            fixes = desk_fix.offered(home, employee, row["employee"], health, status, asked)
        except (KeyError, ValueError, TypeError, AttributeError, OSError):
            fixes = []  # No button is better than one based on incomplete evidence.
        if fixes:
            row["fixes"] = fixes
        if wake:
            row["reason"] = wake.strftime("Next check %H:%M UTC")
            row["next_check"] = wake.isoformat().replace("+00:00", "Z")
        rows.append(row)
    return rows
