"""Read-only attention sources. Sources emit (group, row), never actions."""
from datetime import datetime, timezone

from . import capture, docket, lookout, projectlog, remoteproject, sharedstatus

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
        first = (record["body"].splitlines() or [""])[0]
        label = None if record.get("approval") is not None else _mark(first, "[suggest] ")
        title = docket.summary(label or first)
        name = _name(status, home)
        yield ("you_could" if label else "needs_you"), _row(
            home.name, name, title, created, "question", qid)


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
