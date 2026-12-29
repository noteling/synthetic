"""A need from a human: what one of my works needs a person for, kept until it is met or withdrawn.

A question is one time a need was asked. Any correlated reply closes the question ("what do you mean?" does too);
only the employee closes the need, with evidence. Whose turn it is follows from the newest question and is never
stored, so a question closed by an older engine can't leave a need showing falsely:

- ``with_human``: the newest question is open. A lost message changes nothing here.
- ``to_check``: it was answered, or closed some other way. The employee closes the need or asks again.

The human sees an ordinary question, so every channel and answer page works unchanged. The ``needs`` table is
created with the first need: a home that never opened one stays exactly as an older engine left it.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from . import roster

TABLE = "needs"
KINDS = ("decide", "approve", "do", "access", "information")
TO_DO = ("do", "access")  # the person has to act, so the Desk card offers Done
OUTCOMES = ("met", "withdrawn")
TITLE_CHARS = 55  # with "[do] " in front it still fits docket.SUMMARY_CHARS, so no list cuts it
FIELD_CHARS = 600
LINE_ROWS = 20
TO_CHECK_MINUTES = 60  # doctor says nothing earlier: the answer wakes a session, which settles the need
DETAIL_CHARS = 6000
NEED_ID = re.compile(r"\bneed-[0-9a-f]{8,32}\b")
_CHECK = "it was answered, so it is yours to settle: need_close it, or need_ask_again."
NOT_AN_ANSWER = {"", "none", "n/a", "na", "tbd", "todo", "unknown", "no recommendation", "nothing"}


def _field(value, name, limit=FIELD_CHARS):
    if not isinstance(value, str) or re.sub(r"[\s.!?-]+", " ", value).strip().casefold() in NOT_AN_ANSWER:
        raise ValueError("A need must say its %s; an empty or placeholder text is refused." % name)
    value = value.strip()
    if len(value) > limit:
        raise ValueError("%s: at most %d characters." % (name, limit))
    return value


def _title(value):
    value = _field(value, "title", TITLE_CHARS)
    if "\n" in value or "\r" in value:
        raise ValueError("title must be one line.")
    if value.startswith("["):
        raise ValueError("title can't start with a [mark]; the kind says what the person has to do.")
    return value


def is_human(store, to):
    try:
        return bool(human(store, to))
    except ValueError:
        return False


def human(store, to=None):
    """The address to ask, when it belongs to a human (default: this home's default human)."""
    from . import capture
    cfg = capture.humans(store)
    to = cfg.get("default_human") if to is None else to
    if not isinstance(to, str) or not to.strip():
        raise ValueError("No person given and this home's humans.json has no default_human; pass to.")
    to = to.strip()
    try:
        state = roster.company_state_for_home(store.home)
    except Exception:  # noqa: BLE001 - no or unreadable company log: humans.json alone decides
        state = roster.company_fold([])
    pid = roster.resolve(state, to)["id"] or to
    if pid == cfg.get("default_human") or (state.get("people", {}).get(pid) or {}).get("kind") == "human":
        return pid
    if to in (cfg.get("senders") or []):
        return to
    raise ValueError("%s isn't a human this home knows, so it can't be a need; ask a colleague with question_ask." % to)


def body(need, note=None):
    """What the person reads. ``[do]`` gives the Desk card its Done button."""
    first = ("[do] " if need["kind"] in TO_DO else "") + need["title"]
    guess = "My best guess, or what I'll do meanwhile" if need["kind"] == "information" else "My recommendation"
    parts = [first]
    if note:
        parts.append("Asking again: " + note)
    if need["detail"]:
        parts.append(need["detail"])
    parts += ["%s: %s" % (guess, need["recommendation"]), "What your answer changes: " + need["impact"],
              "Done when: " + need["done_when"]]
    return "\n\n".join(parts)


def has_table(store):
    return store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone() is not None


def every(store):
    return store._all(TABLE) if has_table(store) else []


def get(store, need_id):
    need_id = store._resolve(need_id)
    need = store._find(TABLE, need_id) if isinstance(need_id, str) and has_table(store) else None
    if need is None:
        raise ValueError("No need %s." % need_id)
    return need


def is_open(store, need_id):
    return bool(need_id) and has_table(store) and (store._find(TABLE, need_id) or {}).get("status") == "open"


def open_ids(needs):
    return {need["id"] for need in needs if need["status"] == "open"}


def of(store, need_id):
    """The need a question asks for; None for a plain question."""
    return store._find(TABLE, need_id) if need_id and has_table(store) else None


def relay_hop(store, question):
    """What the asker of a question this one carries is told: an answer counts only once the need is met."""
    if question["status"] == "open":
        return "with-person"
    need = of(store, question.get("need_id"))
    return "answered-pending-relay" if need is None or need["status"] == "met" else "with-manager"


def carrier(store, question):
    """While its need is open, a link belongs on the need's newest question, which is the one asked again."""
    if is_open(store, question.get("need_id")):
        return store._get("questions", store._get(TABLE, question["need_id"])["question_ids"][-1])
    return question


def turn(store, need):
    """with_human | to_check for an open need, else its final status."""
    if need["status"] != "open":
        return need["status"]
    question = store._find("questions", need["question_ids"][-1]) or {}
    return "with_human" if question.get("status") == "open" else "to_check"


def view(store, need):
    return dict(need, state=turn(store, need))


def _replayed(store, key):
    row = store.db.execute("SELECT record_id FROM idempotency WHERE namespace='question' AND key=?", (key,)).fetchone()
    return store._find("questions", row["record_id"]) if row else None


def _result(store, question):
    need = view(store, store._get(TABLE, question["need_id"]))
    extra = {k: question[k] for k in ("routed_by", "warning", "project_default") if k in question}
    return dict(need, question_id=question["id"], message_id=question["message_id"], **extra)


def open_need(store, kind, title, recommendation, impact, done_when, key, to=None, detail="", work_ids=None,
              thread=None, in_reply_to=None, relays=None, project=None):
    if kind not in KINDS:
        raise ValueError("kind must be one of: %s." % ", ".join(KINDS))
    if not isinstance(detail, str) or len(detail) > DETAIL_CHARS:
        raise ValueError("detail must be text of at most %d characters." % DETAIL_CHARS)
    to = human(store, to)
    need = dict(id="need-" + uuid.uuid4().hex, status="open", kind=kind, to=to, title=_title(title),
                recommendation=_field(recommendation, "recommendation"),
                impact=_field(impact, "impact (what the answer changes)"),
                done_when=_field(done_when, "done_when"), detail=detail.strip(), work_ids=[], question_ids=[])
    if isinstance(project, str) and not project.strip():
        need["untagged"] = True  # project="" stays in force when it is asked again

    def record(question, now):
        if not has_table(store):
            store.db.execute("CREATE TABLE IF NOT EXISTS needs (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        need.update(work_ids=list(question.get("work_ids") or []), question_ids=[question["id"]], opened_at=now,
                    updated_at=now, opened_by_run=store.run_id)
        store._save(TABLE, need, "need.opened")

    question = store._with_route(store._send(
        to, body(need), None, key, True, thread, in_reply_to, None, project, work_ids or None, relays or None,
        marks=dict(need_id=need["id"]), on_question=record))
    if not question.get("need_id") or store._get(TABLE, question["need_id"])["kind"] != kind:
        raise ValueError("Idempotency key was already used with different content.")
    return _result(store, question)


def ask_again(store, need_id, note, key):
    """The last answer didn't settle it: send the need again, saying what is still missing."""
    need, note = get(store, need_id), _field(note, "note (what is still missing)")
    done = _replayed(store, key)
    if done is not None:
        if done.get("need_id") != need["id"] or done.get("need_note") != note:
            raise ValueError("Idempotency key was already used with different content.")
        return _result(store, done)
    works = [w["id"] for w in (store._find("works", i) for i in need["work_ids"])
             if w and w["status"] in ("ready", "waiting") and not store._is_routine(w)]

    def record(question, now):
        fresh = store._get(TABLE, need["id"])
        state = turn(store, fresh)
        if state != "to_check":
            raise ValueError("Need %s is %s; ask again only after an answer that didn't settle it." % (
                fresh["id"], "still with the person" if state == "with_human" else "already " + state))
        # Colleagues' questions this need carries move to the new question, so none is ever reported as answered.
        old = store._get("questions", fresh["question_ids"][-1])
        moved = [link for link in old.get("relays") or [] if not link.get("settled")]
        if moved:
            question["relays"] = moved
            old["relays"] = [link for link in old["relays"] if link.get("settled")]
            store._save("questions", old, "question.relays_moved")
        fresh.update(question_ids=fresh["question_ids"] + [question["id"]], updated_at=now)
        store._save(TABLE, fresh, "need.asked_again")

    last = store._find("questions", need["question_ids"][-1]) or {}
    # A project tag that came from the work by default is worked out afresh; only a chosen one is repeated.
    project = "" if need.get("untagged") else last.get("project") if last.get("project_by") != "work" else None
    question = store._with_route(store._send(
        need["to"], body(need, note), None, key, True, last.get("thread"), None, None, project,
        works or None, None, marks=dict(need_id=need["id"], need_note=note), on_question=record))
    return _result(store, question)


def close(store, need_id, outcome, reason, evidence=None):
    """met needs evidence; without a ref the newest answer is it. An open question is withdrawn with the need, and a
    work left with nothing to wait for becomes ready."""
    if outcome not in OUTCOMES:
        raise ValueError("outcome must be met or withdrawn.")
    reason = _field(reason, "reason")
    if evidence is not None:
        evidence = store._resolve_evidence_ref(store._resolve(evidence))
    freed = []
    with store._tx():
        need = get(store, need_id)
        if need["status"] != "open":
            if need["status"] == outcome:
                return dict(view(store, need), already=True)
            raise ValueError("Need %s is already %s." % (need["id"], need["status"]))
        question = store._find("questions", need["question_ids"][-1]) or {}
        now = store._now()
        if outcome == "met":
            if evidence is None:
                if not question.get("answer_event_id"):
                    raise ValueError("A need is met only with evidence: nobody has answered it, so pass evidence "
                                     "(an event, a file or another record that shows \"%s\")." % need["done_when"])
                evidence = question["id"]
            need["evidence"] = store._evidence_item(dict(level="observed", ref=evidence, note=reason), need["id"])
        elif evidence is not None:
            raise ValueError("evidence applies to outcome met only.")
        need.update(status=outcome, close_reason=reason, closed_at=now, updated_at=now, closed_by_run=store.run_id)
        store._save(TABLE, need, "need." + outcome)
        # From now on I owe the carried questions' askers word, met or not. Only a need withdrawn before anyone
        # replied owes nothing, like a plain question withdrawn unanswered.
        asked = [q for q in (store._find("questions", i) for i in need["question_ids"]) if q]
        if outcome == "met" or any(q.get("answer_event_id") for q in asked):
            for item in asked:
                item["relay_due_at"] = now
                store._save("questions", item, "question.relays_due")
                if outcome == "met" and item["status"] != "open":
                    store._queue_hops(item, "answered-pending-relay", now)
            question = asked[-1]
        stranded = []
        if question.get("status") == "open":
            result = store._question_withdraw(question, "need %s: %s" % (outcome, reason), now,
                                              "answered-pending-relay" if outcome == "met" else "with-manager")
            need["outbox"] = result["outbox"]
            store._save(TABLE, need, "need.question_withdrawn")
            stranded = result["work_unlinked"]
        elif question.get("status") == "withdrawn":  # by an older engine, which left the works waiting
            # and put "(withdrawn)" in their waiting_for. Without it a work waits for something else by now.
            stranded = [i for i in need["work_ids"] if "(withdrawn)" in store._get("works", i)["waiting_for"]]
        for work_id in stranded:
            if store._without_wake(work_id):
                work = store._get("works", work_id)
                work.update(status="ready", waiting_for="", updated_at=now)
                store._save("works", work, "work.need_closed")
                freed.append(work_id)
    return dict(view(store, need), work_ready=freed)


def refuse_plain(store, to, body, key, linked):
    """A session's question_ask to a human must be a need. Two exceptions: a ``[suggest]`` that blocks no work, and a
    keyed repeat of a question that was already sent (an interrupted session reconciling)."""
    if not isinstance(to, str) or not isinstance(body, str) or not is_human(store, to):
        return
    if isinstance(key, str) and _replayed(store, key) is not None:
        return
    if body.startswith("[suggest] "):
        if not linked:
            return
        raise ValueError("A [suggest] can't block a work. Leave out work_id and work_ids, or ask with need_open.")
    raise ValueError("%s is a human, so ask with need_open. Your text can be its detail; add kind (%s), title (one line, "
                     "at most %d characters), recommendation, impact (what the answer changes) and done_when. An idea "
                     "that blocks nothing can stay a question_ask starting with \"[suggest] \"." % (
                         to.strip(), ", ".join(KINDS), TITLE_CHARS))


def join(store, question, work_id, now):
    """A work that starts waiting on a need's question belongs to the need, so asking again links it again."""
    need = of(store, question.get("need_id"))
    if need and need["status"] == "open" and work_id not in need["work_ids"]:
        need.update(work_ids=need["work_ids"] + [work_id], updated_at=now)
        store._save(TABLE, need, "need.work_joined")


def mentioned(store, text):
    """The open question of each need a waiting_for names; one that isn't with the person is no reason to wait."""
    out = []
    for need_id in dict.fromkeys(NEED_ID.findall(text)):
        need = get(store, need_id)
        state = turn(store, need)
        if state != "with_human":
            raise ValueError("Cannot wait for need %s: %s" % (need["id"], _CHECK if state == "to_check" else
                                                              "it is already %s." % state))
        out.append(store._get("questions", need["question_ids"][-1]))
    return out


def ends_wait(work, questions, jobs, reminders):
    """What will end this waiting work: "question", "job", "clock" (a wake_at or a reminder), or None. Plain records
    in, so doctor can ask it of a home it only reads."""
    if "waiting_question_ids" in work:
        linked = work["waiting_question_ids"] or []
    elif "waiting_question_id" in work:
        linked = [work["waiting_question_id"]]
    else:  # before links were stored
        linked = [q["id"] for q in questions if q.get("work_id") == work["id"]]
    if any(q["id"] in linked and q.get("status") == "open" for q in questions):
        return "question"
    if any(j.get("work_id") == work["id"] and j.get("status") == "running" for j in jobs):
        return "job"
    if work.get("wake_at") or any(r.get("work_id") == work["id"] and r.get("fired_at") is None for r in reminders):
        return "clock"
    return None


def wait_problem(store, work):
    """None, or why this waiting work has nothing that will end the wait."""
    if store._is_routine(work) or ends_wait(work, store._all("questions"), store._all("jobs"), store._all("reminders")):
        return None
    answered = [n["id"] for n in listing(store) if n["state"] == "to_check" and work["id"] in n["work_ids"]]
    if answered:
        return "Need %s: %s" % (", ".join(answered), _CHECK)
    return ("Nothing will end this wait; text alone doesn't. Give it an open question (question_ask to a colleague, "
            "need_open to a human), a running job or a wake_at, or leave it ready.")


def waits(works, questions, jobs, reminders, needs, now=None):
    """For doctor: IDs of waiting works nothing will end, of those only a clock ends, and of needs answered over
    TO_CHECK_MINUTES ago that nobody settled. Routines are left out: they always wait on the clock."""
    asked = {q["id"]: q for q in questions}
    late = ((now or datetime.now(timezone.utc)) - timedelta(minutes=TO_CHECK_MINUTES)).strftime("%Y-%m-%dT%H:%M:%S")

    def overdue(question):
        return question.get("status") != "open" and (question.get("answered_at") or "") < late
    found = dict(no_reason=[], clock_only=[], needs_to_check=[])
    for work in works:
        if work.get("status") == "waiting" and not isinstance(work.get("routine"), dict):
            end = ends_wait(work, questions, jobs, reminders)
            if end in (None, "clock"):
                found["clock_only" if end else "no_reason"].append(work["id"])
    found["needs_to_check"] = [n["id"] for n in needs if n["status"] == "open"
                               and overdue(asked.get(n["question_ids"][-1]) or {})]
    return found


def listing(store, status="open"):
    if status not in ("open", "all"):
        raise ValueError("status must be open or all.")
    return [view(store, need) for need in every(store) if status == "all" or need["status"] == "open"]


def line(store):
    """Snapshot ``needs``: open ones only, those I have to check first, and how many more need_list has."""
    rows = sorted(listing(store), key=lambda n: (n["state"] != "to_check", n["opened_at"]))
    view = [dict(id=n["id"], state=n["state"], kind=n["kind"], to=n["to"], title=n["title"], done_when=n["done_when"],
                 question_id=n["question_ids"][-1], work_ids=n["work_ids"]) for n in rows[:LINE_ROWS]]
    return view, len(rows) - len(view)


def brief(need):
    """What the shared status file may carry: nothing beyond the title, like a question's first line."""
    return dict(id=need["id"], kind=need["kind"], title=need["title"], opened_at=need["opened_at"],
                asked=len(need["question_ids"]))


def _tool(name, description, properties, required):
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties, "required": list(required),
                            "additionalProperties": False}}


def _text(description):
    return {"type": "string", "description": description}


_KEY = _text("Stable descriptive key for this intended operation. Reuse after interruption; a different payload "
             "with the same key is rejected.")
_IDS = {"type": "array", "items": {"type": "string"}}
TOOLS = [
    _tool("need_open", "Record something only a human can give (a decision, an approval, an action, access or "
          "information) and ask them for it. It stays open through any number of replies until you close it with "
          "need_close. Linked works wait on it. Ask colleagues with question_ask instead.", {
              "kind": {"type": "string", "enum": list(KINDS), "description":
                       "decide: choose between options. approve: a plain yes or no (it never replaces the engine's "
                       "own approval of a click or app action). do: something only a person can do. access: grant "
                       "access. information: tell you something."},
              "title": _text("What you need from them, in one line of at most %d characters." % TITLE_CHARS),
              "recommendation": _text("What you recommend. For information: your best guess, or what you'll do "
                                      "meanwhile."),
              "impact": _text("What their answer changes."),
              "done_when": _text("What has to be true for this need to be met."),
              "detail": _text("Optional: the background they need, in plain words."),
              "to": _text("Optional: the human; default this home's default human."),
              "work_ids": dict(_IDS, description="Optional: your own works this blocks. Each waits on it."),
              "thread": _text("Preserve the incoming conversation ID when asking in that conversation."),
              "in_reply_to": _text("Message or event being replied to."),
              "relays": dict(_IDS, description="Optional: question IDs from received messages' question-id: headers "
                                               "that this need carries onward."),
              "project": _text("Optional: one project this is for, when you hold a write grant on it."),
              "key": _KEY}, ["kind", "title", "recommendation", "impact", "done_when", "key"]),
    _tool("need_ask_again", "The person answered, but the need isn't met: ask again on the same need. Refused while "
          "the last question is still open.", {
              "need_id": _text("Your open need."),
              "note": _text("What is still missing, or the answer to what they asked back."),
              "key": _KEY}, ["need_id", "note", "key"]),
    _tool("need_close", "Close your own need. met: done_when is true; the newest answer counts as evidence unless you "
          "pass another ref. withdrawn: no longer needed. A question still open is withdrawn with it, and a work "
          "left with nothing to wait for becomes ready.", {
              "need_id": _text("Your open need."),
              "outcome": {"type": "string", "enum": list(OUTCOMES)},
              "reason": _text("What settled it, or why it is no longer needed."),
              "evidence": _text("Optional, met only: an event, question, run, delivered message or file that shows "
                                "it.")}, ["need_id", "outcome", "reason"]),
    _tool("need_list", "Read your own needs with their full text. state: with_human (waiting for them) or to_check "
          "(they answered; close it or ask again).", {
              "status": {"type": "string", "enum": ["open", "all"], "description": "Default open."}}, []),
]
NAMES = {t["name"] for t in TOOLS}
MUTATIONS = NAMES - {"need_list"}


def call(store, name, arguments):
    if name == "need_open":
        return open_need(store, **arguments)
    if name == "need_ask_again":
        return ask_again(store, **arguments)
    if name == "need_close":
        return close(store, **arguments)
    if name == "need_list":
        return dict(needs=listing(store, **arguments))
    raise ValueError("Unknown tool: %s" % name)


def add_parsers(sub):
    need = sub.add_parser("need", help="needs from a human: open, again, close, list").add_subparsers(
        dest="need_command", required=True)
    add = need.add_parser("open", help="record a need and ask for it")
    add.add_argument("kind", choices=KINDS)
    for name in ("title", "recommendation", "impact", "done-when", "key"):
        add.add_argument("--" + name, required=True)
    add.add_argument("--detail", default="")
    for name in ("to", "thread", "in-reply-to", "project"):
        add.add_argument("--" + name)
    add.add_argument("--work", action="append", dest="work_ids", metavar="WORK_ID")
    add.add_argument("--relay", action="append", dest="relays", metavar="QUESTION_ID")
    again = need.add_parser("again", help="the answer didn't settle it: ask again")
    again.add_argument("need_id")
    again.add_argument("--note", required=True)
    again.add_argument("--key", required=True)
    end = need.add_parser("close", help="met or withdrawn")
    end.add_argument("need_id")
    end.add_argument("outcome", choices=OUTCOMES)
    end.add_argument("--reason", required=True)
    end.add_argument("--evidence")
    show = need.add_parser("list", help="read-only: this home's needs")
    show.add_argument("--all", action="store_true")


def run(store, args):
    if args.need_command == "list":
        return listing(store, "all" if args.all else "open")
    if args.need_command == "close":
        return close(store, args.need_id, args.outcome, args.reason, args.evidence)
    if args.need_command == "again":
        return ask_again(store, args.need_id, args.note, args.key)
    return open_need(store, **{name: getattr(args, name) for name in (
        "kind", "title", "recommendation", "impact", "done_when", "key", "to", "detail", "work_ids", "thread",
        "in_reply_to", "relays", "project")})
