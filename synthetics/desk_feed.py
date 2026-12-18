"""Read-only attention sources. Sources emit (group, row), never actions."""
from datetime import datetime, timezone

from . import lookout, projectlog, sharedstatus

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


def local(root):
    """One shared export per home; no per-question contract calls on refresh."""
    people = {}
    for home in lookout.homes(root):
        status = sharedstatus.read(home)
        if not status:
            continue
        name = status.get("name")
        if not isinstance(name, str) or not name:
            name = home.name
        if isinstance(status.get("employee"), str):
            people[status["employee"]] = (home.name, name)
        docket = status.get("docket")
        items = docket.get("items") if isinstance(docket, dict) else None
        for ask in _rows(items, ("question_id", "summary"), ("asked_at",)):
            title = ask["summary"]
            group = "needs_you"
            if title.startswith("[suggest]"):
                group = "you_could"
                title = title[len("[suggest]"):].strip() or title
            yield group, _row(home.name, name, title, ask.get("asked_at"), "question", ask["question_id"])

        recipients = {q["id"]: q["to"] for q in _rows(status.get("questions_open"), ("id", "to"))}
        for work in _rows(status.get("works"), ("id", "title"),
                          ("updated_at", "published", "waiting_for", "wake_at")):
            if work.get("status") != "waiting" or work.get("routine"):
                continue
            linked = work.get("waiting_question_ids") or []
            if not isinstance(linked, list) or not all(isinstance(q, str) for q in linked):
                continue
            row = _row(home.name, name, work["title"], work.get("updated_at"), "work", work["id"],
                       work.get("published"))
            row.update(waiting_for=work.get("waiting_for") or "", wake_at=work.get("wake_at"),
                       on_whom=sorted({recipients[q] for q in linked if recipients.get(q)}), since=None)
            yield "blockers", row

    for project in lookout.projects(root):
        entries, _ = lookout.project_entries(root, project)
        board = projectlog.fold([e for e in entries if e["kind"] in ("post", "backlog", "retract", "redact")])
        for item in board["backlog"].values():
            if item["status"] == "done":
                owner = item["owner"]
                home, name = people.get(owner, ("", owner))
                yield "worth_noticing", _row(home, name, item["title"], item["at"], "work",
                                            item["work_id"], project)
        for post in board["posts"].values():
            if not post["redacted"] and post["topic"].startswith("[notice]"):
                author = post["author"]
                home, name = people.get(author, ("", author))
                title = post["topic"][len("[notice]"):].strip() or post["topic"]
                yield "worth_noticing", _row(home, name, title, post["at"], "notice", post["id"], project)


def inbox(root, sources=(local,)):
    """Pass additional trusted source callables at composition time; first row per ID wins."""
    data = {group: [] for group in GROUPS}
    seen = set()
    for source in sources:
        for group, row in source(root):
            if row["id"] not in seen:
                data[group].append(row)
                seen.add(row["id"])
    for group, rows in data.items():
        rows.sort(key=lambda row: row["timestamp"] or "", reverse=group == "worth_noticing")
    del data["worth_noticing"][RECENT_LIMIT:]
    data["as_of"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return data
