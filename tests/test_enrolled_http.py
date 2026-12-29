import hashlib
import json
import os
import unittest
import uuid
from unittest.mock import patch

from synthetics import answer_desk as desk, capture, needs, sharedstatus
from synthetics.store import SESSION_ENV, Store
from tests.test_i25_answer_desk import BODY, DeskBase


class EnrolledHTTP(DeskBase):
    index = "/api/v1/chat/employees"

    def setUp(self):
        super().setUp()
        state = desk.state_dir(self.root)
        self.members = []
        generation = "b"*32
        for i, home in enumerate([self.home, self.root / "fern", self.root / "excluded"], 1):
            if i > 1:
                home.mkdir()
                capture.write_humans(home, dict(default_human="david", senders=["david"]))
                with Store(home) as store:
                    store.initialize(home.name, "developer")
                    sharedstatus.write(store)
            employee = sharedstatus.read(home)["employee"]
            if i == 3:
                self.excluded = employee
                break
            slot = str(i)*32
            key = state / slot
            key.write_bytes(str(i).encode()*64)
            key.chmod(0o600)
            digest = Store.credential_hash(key.read_bytes())
            self.members.append(dict(employee=employee, home=home.name, slot=slot, digest=digest))
            desk._write_private(home / "desk-chat.json", dict(
                employee=employee, human="david", reader="desk-owner-v1", compose=True,
                connectors={"desk-owner-v1": "Desk"}, enrollment=dict(slot=slot, generation=generation, digest=digest)))
        self.manifest = state / "enrollment.json"
        desk._write_private(self.manifest, dict(v=1, generation=generation, human="david", homes=self.members))
        pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        code = desk.pair(self.root, human="david", manifest=pin)
        self.server.RequestHandlerClass = desk.make_handler(self.root, self.key, manifest=pin)
        status, headers, _ = self.request("POST", "/pair", {"code": code})
        self.assertEqual(status, 303)
        self.cookie = headers["Set-Cookie"].split(";")[0].split("=")[1]
        self.send = "/api/v1/chat/" + self.members[0]["employee"] + "/send"

    def api(self, path, data=None, status=200):
        kwargs = {} if data is None else dict(raw=json.dumps(data).encode(), headers={"Content-Type": "application/json"})
        code, _, raw = self.request("GET" if data is None else "POST", path, cookie=self.cookie, **kwargs)
        self.assertEqual(code, status)
        return json.loads(raw)

    def grant(self, second=True):
        for member, enabled in zip(self.members, (True, second)):
            member["owner_questions"] = enabled
            path = self.root / member["home"] / "desk-chat.json"
            desk._write_private(path, dict(json.loads(path.read_bytes()), owner_questions=enabled))
        desk._write_private(self.manifest, dict(v=2, generation="b"*32, human="david", homes=self.members))
        pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        self.server.RequestHandlerClass = desk.make_handler(self.root, self.key, manifest=pin)
        self.cookie = desk.redeem(self.root, desk.pair(self.root, human="david", manifest=pin), manifest=pin)

    def listed(self):
        return {row["name"]: row.get("unavailable", False) for row in self.api(self.index)["rows"]}

    def test_a_moved_employee_does_not_hide_the_others(self):
        self.assertEqual(self.listed(), {"Rowan": False, "fern": False})
        (self.root / "fern" / "SEALED.json").write_text("{}")
        self.assertEqual(self.request("GET", self.index, cookie=self.cookie)[0], 200)
        self.assertEqual(self.listed(), {"Rowan": False})
        first, moved = (member["employee"] for member in self.members)
        self.api("/api/v1/chat/%s/timeline" % first)
        self.api("/api/v1/chat/%s/timeline" % moved, status=404)

    def test_an_unreadable_employee_stays_listed_and_is_reported(self):
        told = []
        pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        more = {"report": lambda *args: told.append(args)} if "report" in desk.make_handler.__kwdefaults__ else {}
        self.server.RequestHandlerClass = desk.make_handler(self.root, self.key, manifest=pin, **more)
        self.assertEqual(self.listed(), {"Rowan": False, "fern": False})
        self.assertEqual(told, [])
        database = self.root / "fern" / "state.sqlite3"
        kept = database.read_bytes()
        database.write_bytes(b"damaged" * 1000)
        self.assertEqual(self.request("GET", self.index, cookie=self.cookie)[0], 200)
        fern, = [row for row in self.api(self.index)["rows"] if row["name"] == "fern"]
        self.assertEqual(fern, dict(id=self.members[1]["employee"], name="fern", route="unavailable",
                                    latest_reply_id=None, processing=None, unavailable=True))
        self.assertEqual(self.listed()["Rowan"], False)
        self.assertEqual(set(told), {("fern", "no_response")})
        self.api("/api/v1/chat/%s/timeline" % fern["id"], status=503)  # never an empty history
        database.write_bytes(kept)
        self.assertEqual(self.listed(), {"Rowan": False, "fern": False})
        told.clear()
        sharedstatus.path(self.root / "fern").unlink()
        self.assertEqual(self.listed(), {"Rowan": False})
        self.assertEqual(told, [("fern", "no_status")])

    def test_pinned_read(self):
        member = self.members[0]
        path = self.home / "desk-chat.json"
        desk._write_private(path, dict(json.loads(path.read_bytes()), owner_questions=True))

        def read():
            pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
            binding = desk.ChatBinding(self.home, member["employee"], "david", pin)
            return binding.call(None, "questions")

        self.assertIn("error", read())  # v1, even with policy drift
        self.grant()
        self.assertNotIn("error", read())
        self.assertEqual(read()["rows"][0].get("body"), BODY)
        member["owner_questions"] = False
        desk._write_private(self.manifest, dict(v=2, generation="b"*32, human="david", homes=self.members))
        self.assertIn("error", read())

    def test_missing_owner_row(self):
        self.grant()
        sharedstatus.path(self.home).unlink()
        data = self.api("/api/v1/inbox")
        self.assertTrue(data.get("questions_incomplete"))
        self.assertEqual(len(data["team"]), 1)
        self.assertFalse(data["needs_you"])

    def test_partial_grant(self):
        self.grant(False)
        data = self.api("/api/v1/inbox")
        self.assertTrue(data.get("questions_incomplete"))
        self.assertEqual([(r.get("questions_state"), r.get("needs_count")) for r in data["team"]],
                         [("ok", 1), ("not_shared", None)])
        # Even a real legacy key cannot enable detail or writes under this scope.
        path = "/api/v1/q/rowan/" + self.question["id"]
        self.assertEqual(self.api(path, status=404), {"error": "not_open"})
        card = data["needs_you"][0]
        self.assertEqual(card.get("body"), BODY)
        self.assertFalse({"nonce", "token", "can_answer"} & card.keys())
        nonce = "a"*32
        token = desk.csrf(self.cookie, "v1/rowan/" + self.question["id"], nonce)
        self.api(path, dict(nonce=nonce, token=token, answer="no"), status=403)
        self.assertEqual(self.request("GET", "/", cookie=self.cookie)[0], 403)
        for kind in ("answer", "approve"):
            qid = self.question["id"]
            fields = dict(nonce=nonce, csrf=desk.csrf(self.cookie, qid, nonce), kind=kind, answer="no")
            self.assertEqual(self.request("POST", "/a/rowan/" + qid, fields, cookie=self.cookie)[0], 403)
        self.assertEqual(self.stored()[0], "open")

    def test_failed_owner_read(self):
        self.grant()
        with patch.object(desk.ChatBinding, "call", side_effect=desk.Refused(503, "failed")):
            data = self.api("/api/v1/inbox")
        self.assertTrue(data.get("questions_incomplete"))
        self.assertEqual([r.get("questions_state") for r in data["team"]], ["error", "error"])
        self.assertFalse(data["needs_you"])

    def test_owner_policy(self):
        self.grant()
        path = self.home / "desk-chat.json"
        desk._write_private(path, dict(json.loads(path.read_bytes()), owner_questions=1))
        data = self.api("/api/v1/inbox")
        self.assertTrue(data.get("questions_incomplete"))
        self.assertEqual([(r.get("questions_state"), r.get("needs_count")) for r in data["team"]],
                         [("refused", None), ("ok", 0)])
        self.assertFalse(data["needs_you"])

    def owner_only(self):
        self.grant()
        # Start Desk deliberately has no legacy credential.
        self.key.write_bytes(b"")
        with Store(self.root / "fern") as store:
            q = store.question_ask("david", "Second owner ask?\n雪\x00end", key="second")
            store.question_ask("david", "[suggest] Second suggestion?", key="opt")
            store.question_ask("peer", "PRIVATE peer?", key="peer")
            closed = store.question_ask("david", "PRIVATE closed?", key="closed")
            # Reproduce a historical withdrawal whose delivery was never cancelled.
            with patch.object(store, "_cancel_question_message", return_value={}):
                withdrawn = store.question_close(closed["id"], "withdrawn")
            self.assertEqual(withdrawn["status"], "withdrawn")
            self.assertIn(closed["id"], [m.get("question_id") for m in store.outbox_list("pending")])
            drift = store.question_ask("david", "PRIVATE routed elsewhere", key="drift")
            store.question_routed(drift["id"], "peer", "fixture")
            # Deliberately leave the shared docket stale.
        return q["id"]

    def test_owner_inbox(self):
        second = self.owner_only()
        data = self.api("/api/v1/inbox")
        self.assertEqual({r["ref"]["id"]: r.get("employee_id") for r in data["needs_you"]},
                         {self.question["id"]: self.members[0]["employee"], second: self.members[1]["employee"]})
        self.assertEqual([r["title"] for r in data["you_could"]], ["Second suggestion?"])
        card = next(r for r in data["needs_you"] if r["ref"]["id"] == second)
        self.assertEqual(card.get("body"), "Second owner ask?\n雪\x00end")
        self.assertEqual(data["you_could"][0].get("body"), "[suggest] Second suggestion?")
        self.assertNotIn("PRIVATE", json.dumps(data))
        self.assertNotIn("body", json.dumps(data["team"]))
        self.assertIs(data.get("questions_incomplete"), False)
        self.assertEqual(data["you_could"][0].get("employee_id"), self.members[1]["employee"])
        self.assertEqual([(r.get("questions_state"), r.get("needs_count")) for r in data["team"]],
                         [("ok", 1), ("ok", 1)])
        with Store(self.root / "fern") as store:
            audit = list(store.db.execute("SELECT record_id FROM audit WHERE action='channel.question_read'"))
            self.assertIn(second, [r[0] for r in audit])

    def test_a_moved_employee_is_not_in_the_inbox(self):
        for second in (True, False):  # also one whose questions aren't shared
            with self.subTest(shared=second):
                self.grant(second)
                self.assertEqual(len(self.api("/api/v1/inbox")["team"]), 2)
                seal = self.root / "fern" / "SEALED.json"
                seal.write_text("{}")
                data = self.api("/api/v1/inbox")
                self.assertEqual([(r["employee"], r["questions_state"]) for r in data["team"]], [("Rowan", "ok")])
                self.assertIs(data["questions_incomplete"], False)
                self.assertEqual(len(data["needs_you"]), 1)
                # Someone who wasn't moved still counts as missing: refused, or not found at all.
                for path in (self.home / "desk-chat.json", sharedstatus.path(self.home)):
                    path.rename(self.home / "kept")
                    self.assertIs(self.api("/api/v1/inbox")["questions_incomplete"], True)
                    (self.home / "kept").rename(path)
                seal.unlink()

    @unittest.skipIf(os.geteuid() == 0, "root can read any folder")
    def test_a_folder_that_cannot_be_read_does_not_break_the_inbox(self):
        self.grant()
        fern = self.root / "fern"
        self.addCleanup(fern.chmod, fern.stat().st_mode & 0o777)
        fern.chmod(0)
        self.assertEqual(self.request("GET", "/api/v1/inbox", cookie=self.cookie)[0], 200)
        data = self.api("/api/v1/inbox")
        self.assertEqual([r["employee"] for r in data["team"]], ["Rowan"])
        self.assertIs(data["questions_incomplete"], True)
        self.assertEqual(len(data["needs_you"]), 1)

    RID = "de4728a9-7937-4518-8015-be2350338255"

    def allow_answers(self, value=True):
        path = self.home / "desk-chat.json"
        desk._write_private(path, dict(json.loads(path.read_bytes()), owner_answers=value))

    def answer(self, status=200, question=None, **changes):
        path = self.send[:-4] + "answer"
        data = dict(question=question or self.question["id"], text="Friday", done=False, request_id=self.RID)
        return self.api(path, dict(self.api(path), **dict(data, **changes)), status)

    def ask(self, body, **kwargs):
        with Store(self.home) as store:
            return store.question_ask("david", body, key=body, **kwargs)["id"]

    def test_answer_closes_the_question(self):
        self.grant()
        self.allow_answers()
        card, = self.api("/api/v1/inbox")["needs_you"]
        self.assertEqual([card.get(k) for k in ("answer", "approval", "do")], [True, False, False])
        first = self.answer()
        self.assertEqual(first, dict(question=self.question["id"], receipt="answered"))
        self.assertEqual(self.answer(), first)  # sent again after a lost reply
        with Store(self.home) as store:
            event, = [e for e in store.event_pending() if e.get("reply_to") == self.question["id"]]
            question = store._get("questions", self.question["id"])
        self.assertEqual((event["body"], event["sender"], event["level"]), ("Friday", "david", "urgent"))
        self.assertEqual(event["auth"]["channel"], "desk-owner-v1")
        self.assertEqual((question["status"], question["answer_event_id"]), ("answered", event["id"]))
        self.assertFalse(self.api("/api/v1/inbox")["needs_you"])
        self.answer(409, text="Monday")  # same request, other words
        self.answer(410, request_id=self.RID[:-1] + "6")  # a second answer: too late, nothing stored
        with Store(self.home) as store:
            self.assertEqual([e["body"] for e in store.event_pending() if e.get("reply_to")], ["Friday"])

    def test_answer_keeps_the_question_thread(self):
        self.grant()
        self.allow_answers()
        qid = self.ask("Which Friday?", thread="room-7")
        first = self.answer(question=qid)
        self.assertEqual(self.answer(question=qid), first)  # sent again: the same saved answer, no conflict
        with Store(self.home) as store:
            event, = [e for e in store.event_pending() if e.get("reply_to") == qid]
        self.assertEqual(event["thread"], "room-7")

    def test_a_click_question_is_an_approval(self):
        self.grant()
        self.allow_answers()
        with Store(self.home) as store:
            q = store.question_ask("david", "Press it?", key="click")
            store._save("questions", dict(q, click_id="click-1"), "question.asked")
        card = next(r for r in self.api("/api/v1/inbox")["needs_you"] if r["ref"]["id"] == q["id"])
        self.assertEqual([card.get(k) for k in ("answer", "approval")], [False, True])
        self.answer(403, question=q["id"])

    def test_answer_needs_its_own_permission(self):
        self.grant()
        self.assertIs(self.api("/api/v1/inbox")["needs_you"][0].get("answer"), False)
        self.answer(403)
        for value in (False, 1, "yes"):
            self.allow_answers(value)
            self.answer(403)
        self.allow_answers()
        self.members[0]["owner_questions"] = False
        desk._write_private(self.manifest, dict(v=2, generation="b"*32, human="david", homes=self.members))
        pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        self.server.RequestHandlerClass = desk.make_handler(self.root, self.key, manifest=pin)
        self.cookie = desk.redeem(self.root, desk.pair(self.root, human="david", manifest=pin), manifest=pin)
        self.answer(403)
        self.assertEqual(self.stored()[0], "open")

    def test_answer_only_what_the_owner_was_asked(self):
        self.grant()
        self.allow_answers()
        with Store(self.home) as store:
            peer = store.question_ask("peer", "PRIVATE?", key="peer")["id"]
            approval = store.question_ask("david", "Press it?", key="approval")
            store._save("questions", dict(approval, approval_id="approval-1"), "question.asked")
        self.answer(404, question=peer)
        self.answer(404, question="question-" + "0"*32)
        self.answer(403, question=approval["id"])
        self.answer(400, question="question-1")
        self.answer(400, text="  ")
        self.answer(400, done="yes")
        card = next(r for r in self.api("/api/v1/inbox")["needs_you"] if r["ref"]["id"] == approval["id"])
        self.assertEqual([card.get(k) for k in ("answer", "approval")], [False, True])
        with Store(self.home) as store:
            self.assertEqual({store._get("questions", q)["status"] for q in (peer, approval["id"])}, {"open"})

    def test_a_need_names_its_own_card(self):
        self.grant()
        self.allow_answers()
        plain, = self.api("/api/v1/inbox")["needs_you"]
        self.assertNotIn("need", plain)
        for kind in needs.KINDS:
            with self.subTest(kind=kind):
                title = "NEED FROM YOU: the %s form" % kind  # read as text, the first words would be dropped
                with Store(self.home) as store:
                    need = needs.open_need(store, kind, title, "Use the short one.", "We can send it.",
                                           "The form is in.", key=kind, detail="[do] Not the title")
                card = next(r for r in self.api("/api/v1/inbox")["needs_you"]
                            if r["ref"]["id"] == need["question_id"])
                self.assertEqual((card["title"], card.get("need")), (title, dict(id=need["id"], kind=kind)))
                self.assertIs(card["do"], kind in ("do", "access"))
                self.answer(200 if card["do"] else 400, question=need["question_id"], text="", done=True,
                            request_id=self.RID[:-1] + str(needs.KINDS.index(kind)))

    def test_done_follows_the_need_not_its_text(self):
        self.grant()
        self.allow_answers()
        with Store(self.home) as store:
            for kind, body, status in (("decide", "[do] Sign it", 400), ("do", "Sign it", 200)):
                need = needs.open_need(store, kind, "Sign the form", "Today.", "We can send it.", "It is signed.",
                                       key=kind)
                store._save("questions", dict(store._get("questions", need["question_id"]), body=body),
                            "question.asked")
                with self.subTest(kind=kind):
                    card = next(r for r in self.api("/api/v1/inbox")["needs_you"]
                                if r["ref"]["id"] == need["question_id"])
                    self.assertEqual((card["title"], card["do"]), ("Sign the form", status == 200))
                    self.answer(status, question=need["question_id"], text="", done=True,
                                request_id=self.RID[:-1] + str(status)[0])

    def test_done_only_where_something_is_to_be_done(self):
        self.grant()
        self.allow_answers()
        self.answer(400, done=True)
        self.assertEqual(self.stored()[0], "open")
        for body, text, expected in (
                ("[do] Renew it", "", "David pressed Done, no text"),
                ("[do] Close it", " \n", "David pressed Done, no text"),
                ("[do] Sign it", "Used the  blue pen.\n\nNot the red one", "David pressed Done and wrote:\n\nUsed the  blue pen.\n\nNot the red one"),
                ("[do] Read it", "x"*8192, "David pressed Done and wrote:\n\n" + "x"*8192)):
            with self.subTest(body=body):
                qid = self.ask(body)
                self.answer(question=qid, text=text, done=True, request_id=str(uuid.uuid4()))
                with Store(self.home) as store:
                    event, = [e for e in store.event_pending() if e.get("reply_to") == qid]
                self.assertEqual(event["body"], expected)

    def timeline(self, member=0):
        return self.api("/api/v1/chat/%s/timeline" % self.members[member]["employee"])["rows"]

    def answered(self, member=0):
        return [(row["text"], row.get("answered")) for row in self.timeline(member) if "answered" in row]

    def test_answers_stay_in_the_timeline(self):
        self.grant()
        self.allow_answers()
        chat = lambda text, n: self.api(self.send, dict(self.api(self.send), text=text, thread=None,
                                                        request_id=self.RID[:-1] + n))
        chat("before", "1")
        self.answer()
        self.answer()  # sent again after a lost reply: still one row
        chat("after", "2")
        rows = self.timeline()
        self.assertEqual([row["text"] for row in rows], ["after", "Friday", "before"])
        row = rows[1]
        self.assertEqual({k: row.get(k) for k in ("direction", "kind", "channel", "receipt", "parent", "request_id")},
                         dict(direction="human", kind="message", channel="Desk", receipt="accepted", parent=None,
                              request_id=self.RID))
        self.assertEqual(row["answered"], dict(title=desk.desk_feed.question_title(BODY, False)[1], done=False))
        # Other rows look as they did, so an app that doesn't know answers reads the page as before.
        self.assertFalse([r for r in rows if r is not row and "answered" in r])
        self.assertEqual(self.answered(1), [])
        # Turning answers off stops new ones only.
        self.allow_answers(False)
        self.assertEqual(self.timeline(), rows)

    def test_done_in_the_timeline(self):
        self.grant()
        self.allow_answers()
        self.answer(text="David pressed Done, no text")  # his own words, on a card without Done
        for body, text, done in (("[do] Renew it", "", True), ("[do] Sign it", "Blue pen.\n\nNot red", True),
                                 ("[do] Call them", "Tomorrow", False)):
            self.answer(question=self.ask(body), text=text, done=done, request_id=str(uuid.uuid4()))
        title = desk.desk_feed.question_title(BODY, False)[1]
        self.assertEqual(self.answered(), [
            ("Tomorrow", dict(title="Call them", done=False)),
            ("Blue pen.\n\nNot red", dict(title="Sign it", done=True)),
            ("Done", dict(title="Renew it", done=True)),
            ("David pressed Done, no text", dict(title=title, done=False))])

    def test_an_answered_need_keeps_its_cards_title_and_done(self):
        """The chat takes both from the need, as its card did, not from the question's text."""
        self.grant()
        self.allow_answers()
        said = []
        for kind, body, text, done in (("do", None, "", True), ("do", "Reworded", "Blue pen", True),
                                       ("decide", "[do] Reworded", "Friday", False)):
            title = "NEED FROM YOU: form %d" % len(said)  # read as text, the first words would be dropped
            with Store(self.home) as store:
                need = needs.open_need(store, kind, title, "Today.", "We can send it.", "It is in.", key=title)
                if body:
                    store._save("questions", dict(store._get("questions", need["question_id"]), body=body),
                                "question.asked")
            card = next(r for r in self.api("/api/v1/inbox")["needs_you"] if r["ref"]["id"] == need["question_id"])
            self.assertEqual((card["title"], card["do"]), (title, kind == "do"))
            self.answer(question=need["question_id"], text=text, done=done, request_id=str(uuid.uuid4()))
            said.insert(0, (text or "Done", dict(title=title, done=done)))
        self.assertEqual(self.answered(), said)

    def test_answers_show_only_where_questions_are_shared(self):
        self.grant()
        self.allow_answers()
        self.answer()
        path = self.home / "desk-chat.json"
        policy = json.loads(path.read_bytes())
        self.assertEqual(len(self.answered()), 1)
        for value in (False, 1, None):
            desk._write_private(path, dict(policy, owner_questions=value))
            self.assertEqual(self.timeline(), [], value)
        desk._write_private(path, policy)
        self.assertEqual(len(self.answered()), 1)
        # The manifest has the last word, whatever the home's own file says.
        self.members[0]["owner_questions"] = False
        desk._write_private(self.manifest, dict(v=2, generation="b"*32, human="david", homes=self.members))
        pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        self.server.RequestHandlerClass = desk.make_handler(self.root, self.key, manifest=pin)
        self.cookie = desk.redeem(self.root, desk.pair(self.root, human="david", manifest=pin), manifest=pin)
        self.assertEqual(self.timeline(), [])

    def test_only_a_desk_card_answer_is_shown(self):
        self.grant()
        self.allow_answers()
        self.answer()
        with Store(self.home) as store:
            real, = [e for e in store.event_pending() if e.get("reply_to") == self.question["id"]]
            other = store.question_ask("david", "PRIVATE other way?", key="other")
            store.feed("david", "PRIVATE by another way", source="telegram:1", reply_to=other["id"])
            peer = store.question_ask("peer", "PRIVATE to a peer?", key="peer")
            store.feed("peer", "PRIVATE from a peer", source="chat:1", reply_to=peer["id"])

            def stored(table, row):
                store.db.execute("UPDATE %s SET data=? WHERE id=?" % table, (json.dumps(row), row["id"]))

            asked = store._get("questions", self.question["id"])
            # Trusted for chat too, with its own label, so only its name tells it from Desk.
            store.channel_register("other", Store.credential_hash(b"other-key-long-enough-to-use"), ["other:"], "test")
        path = self.home / "desk-chat.json"
        policy = json.loads(path.read_bytes())
        desk._write_private(path, dict(policy, connectors=dict(policy["connectors"], other="Other")))
        rows = self.timeline()
        self.assertEqual([row["text"] for row in rows], ["Friday"])
        # Each check alone keeps the row out, even when everything else about it is right.
        event = lambda **changes: ("events", dict(real, **changes), real)
        question = lambda **changes: ("questions", dict(asked, **changes), asked)
        for name, (table, changed, back) in dict(
                sender=event(sender="peer"), channel=event(auth=dict(channel="other", at=real["auth"]["at"])),
                unlabelled=event(auth=dict(channel="telegram", at=real["auth"]["at"])),
                unkeyed=event(auth=None), source=event(source="telegram:1"), kind=event(kind="image"),
                request=event(external_id="desk:web-form"),
                employee=event(external_id=real["external_id"].replace(":", ":0", 1)),
                gone=event(reply_to="question-" + "0"*32), addressee=question(to="peer"),
                routed=question(to_id="peer"), approval=question(approval_id="approval-1"), click=question(click_id="click-1"),
                another=question(answer_event_id="event-" + "0"*32)).items():
            with self.subTest(name), Store(self.home) as store:
                stored(table, changed)
                try:
                    self.assertEqual(self.timeline(), [])
                finally:
                    stored(table, back)
        self.assertEqual(self.timeline(), rows)

    def test_an_answer_changes_no_thread_receipt_or_status(self):
        self.grant()
        self.allow_answers()
        self.api(self.send, dict(self.api(self.send), text="Hello", thread=None, request_id=self.RID[:-1] + "1"))
        member = self.members[0]["employee"]
        people = self.api(self.index)["rows"]
        threads = self.api("/api/v1/chat/%s/threads" % member)["rows"]
        self.answer()
        self.assertEqual(self.api(self.index)["rows"], people)  # processing still names his message
        self.assertEqual(self.api("/api/v1/chat/%s/threads" % member)["rows"], threads)
        with Store(self.home) as store:
            hello, answer = [e for e in store.event_pending() if e["sender"] == "david"]
            store.message_send("david", "Thanks", key="thanks", thread=hello["thread"], in_reply_to=answer["id"])
        reply = self.timeline()[0]
        self.assertEqual((reply["text"], reply["parent"], reply.get("display_ack")), ("Thanks", None, True))
        path = "/api/v1/chat/%s/display" % member
        self.assertEqual(self.api(path, dict(self.api(path), id=reply["id"]))["receipt"], "delivered")

    def test_answer_over_the_byte_limit_is_refused(self):
        self.grant()
        self.allow_answers()
        qid = self.ask("[do] Read it")
        for text in ("x"*8193, "\u00e9"*4096 + "x"):  # 8193 bytes each, the second in fewer characters
            for done in (False, True):
                with self.subTest(characters=len(text), done=done):
                    self.answer(400, question=qid, text=text, done=done)
        with Store(self.home) as store:
            self.assertEqual(store._get("questions", qid)["status"], "open")
            self.assertFalse([e for e in store.event_pending() if e.get("reply_to") == qid])

    def test_a_chat_message_leaves_the_question_open(self):
        self.grant()
        self.allow_answers()
        data = dict(self.api(self.send), text="Which card?", thread=None, request_id=self.RID)
        self.api(self.send, data)
        self.assertEqual(self.stored()[0], "open")
        self.assertEqual(len(self.api("/api/v1/inbox")["needs_you"]), 1)

    def test_live_needs_state(self):
        self.owner_only()
        fern = self.root / "fern"
        (fern / "worker.lock").write_text(str(os.getpid()))
        data = self.api("/api/v1/inbox")
        self.assertEqual(data["team"][1]["reason"], "Waiting on you")
        with Store(fern) as store:
            sharedstatus.write(store)
            for q in store.question_list("open"):
                if q["body"].startswith("Second owner"):
                    store.question_close(q["id"], "withdrawn")
        # Shared status is stale, and the remaining asks are optional or not addressed here.
        data = self.api("/api/v1/inbox")
        self.assertEqual(data["team"][1]["needs_count"], 0)
        self.assertIsNone(data["team"][1]["reason"])

    def test_refused_owner_read(self):
        second = self.owner_only()
        key = self.manifest.parent / self.members[1]["slot"]
        key.write_bytes(b"3"*64)
        data = self.api("/api/v1/inbox")
        self.assertTrue(data.get("questions_incomplete"))
        self.assertEqual([r["ref"]["id"] for r in data["needs_you"]], [self.question["id"]])
        self.assertEqual(data["team"][1].get("questions_state"), "refused")
        self.assertNotIn(second, json.dumps(data))
        self.assertNotIn("Second", json.dumps(data))

    def test_scope(self):
        with patch.object(desk.lookout, "homes", side_effect=AssertionError), patch.object(
                desk, "home_of", wraps=desk.home_of) as lookup:
            self.assertEqual({r["id"] for r in self.api(self.index)["rows"]}, {m["employee"] for m in self.members})
            self.api("/api/v1/chat/" + self.excluded + "/send", status=404)
            self.api("/api/v1/q/excluded/" + self.question["id"], status=404)
            card, = self.api("/api/v1/inbox")["needs_you"]
            self.assertEqual(card["employee_id"], self.members[0]["employee"])
            self.assertNotIn("excluded", [c.args[1] for c in lookup.call_args_list])

    def test_send(self):
        for m in self.members:
            path = "/api/v1/chat/" + m["employee"] + "/send"
            data = dict(self.api(path), text=m["home"], thread=None, request_id="de4728a9-7937-4518-8015-be2350338255")
            receipt = self.api(path, data)
            self.assertEqual(self.api(path, data), receipt)
            row, = self.api(path[:-4]+"timeline")["rows"]
            self.assertEqual(row["text"], m["home"])
        self.assertEqual(self.stored()[0], "open")

    def test_display(self):
        with Store(self.home) as store:
            store.message_send("david", "hello", key="reply")
        row, = self.api(self.send[:-4]+"timeline")["rows"]
        path = self.send[:-4]+"display"
        self.api(path, dict(self.api(path), id=row["id"]), 404)

    def test_drift(self):
        data = dict(self.api(self.send), text="test", thread=None, request_id="de4728a9-7937-4518-8015-be2350338255")
        with patch.dict(os.environ, {SESSION_ENV: "run"}):
            self.api(self.send, data, 503)
        key = self.manifest.parent / self.members[0]["slot"]
        key.write_bytes(b"2"*64)
        self.api(self.send, data, 403)  # refused by the write itself
        key.write_bytes(b"1"*64)
        capture.write_humans(self.home, dict(default_human="other", senders=["other"]))
        self.api(self.send, data, 404)
        self.manifest.unlink()
        self.api(self.send, data, 503)  # can't check, not ended: test_desk_keep
        with Store(self.home) as store:
            self.assertFalse(store.event_pending())

    def test_scope_guards(self):
        pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        with self.assertRaises(desk.Refused):
            desk.Scope(self.root, self.key, "other", pin)
        scope = desk.Scope(self.root, self.key, "david", pin)
        with patch.object(sharedstatus, "read", return_value={"employee": self.excluded}):
            self.assertIsNone(scope.home("rowan"))
        with patch.object(scope, "homes", return_value=[self.home]), patch.object(
                sharedstatus, "read", return_value={"employee": self.excluded}), patch.object(
                desk.ChatBinding, "call") as call:
            self.assertEqual(list(scope.histories()), [])
            call.assert_not_called()
        with patch.object(desk, "home_of") as lookup:
            self.assertIsNone(scope.home("excluded"))
            lookup.assert_not_called()

    def test_maintenance_blocks_startup(self):
        (self.manifest.parent / "maintenance").touch()
        for pin in (None, hashlib.sha256(self.manifest.read_bytes()).hexdigest()):
            with self.subTest(legacy=pin is None), self.assertRaises(ValueError):
                desk.serve(self.root, self.key, 0, ready=lambda _: self.fail("published"), manifest=pin)

    def test_shutdown_drains_accepted_requests(self):
        import queue
        import threading
        from concurrent.futures import ThreadPoolExecutor, TimeoutError

        pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        ready = queue.Queue()
        entered, release, closing = threading.Event(), threading.Event(), threading.Event()
        original = desk.ChatBinding.call

        def paused(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise AssertionError("drain timed out")
            return original(*args, **kwargs)

        with patch.object(desk.ChatBinding, "call", paused), ThreadPoolExecutor(2) as pool:
            running = pool.submit(desk.serve, self.root, self.key, 0, ready.put, manifest=pin)
            server = ready.get(timeout=5)
            self.port = server.server_port
            close = server.server_close

            def signal_close():
                closing.set()
                close()

            server.server_close = signal_close
            request = pool.submit(self.api, self.index)
            try:
                self.assertTrue(entered.wait(5))
            finally:
                server.shutdown()
            try:
                self.assertTrue(closing.wait(5))
                with self.assertRaises(TimeoutError):
                    running.result(timeout=0.2)
            finally:
                release.set()
            self.assertEqual(len(request.result(timeout=10)["rows"]), 2)
            running.result(timeout=5)

    def test_ready_failure_closes_listener(self):
        published = []

        def refuse(server):
            published.append(server)
            self.addCleanup(server.server_close)
            raise RuntimeError

        with self.assertRaises(RuntimeError):
            desk.serve(self.root, self.key, 0, ready=refuse,
                       manifest=hashlib.sha256(self.manifest.read_bytes()).hexdigest())
        self.assertEqual(published[0].fileno(), -1)

    def test_typing(self):
        path = self.index + "/" + self.members[0]["employee"] + "/typing"
        self.api(self.index + "/" + self.excluded + "/typing", status=404)
        auth = self.api(path)
        headers = {"Content-Type": "application/json", "X-Desk-Nonce": auth["nonce"], "X-Desk-Token": auth["token"]}

        def post(status, body='{"typing":true}', **changes):
            code, response, raw = self.request("POST", path, cookie=self.cookie, raw=body.encode(),
                                               headers=dict(headers, **changes))
            self.assertEqual(code, status)
            if status == 204:
                self.assertEqual(raw, "")
                self.assertNotIn("Content-Length", response)

        for bad in ('{"typing":true,"typing":false}', '{"typing":1}', '{"typing":"true"}',
                    '{"typing":true,"text":"draft"}', json.dumps(dict(auth, typing=True))):
            post(400, bad)
        post(403, Origin="null")
        for name in ("X-Desk-Nonce", "X-Desk-Token"):
            post(403, **{name: None})
            post(403, **{name.lower(): headers[name]})
        send = self.api(self.send)
        post(403, **{"X-Desk-Nonce": send["nonce"], "X-Desk-Token": send["token"]})
        post(204)
        with Store(self.home) as store:
            self.assertFalse(store.event_pending())
        self.api(self.send, dict(send, text="hi", thread=None, request_id="de4728a9-7937-4518-8015-be2350338255"))
        with Store(self.home) as store:
            due = store._desk_batch("david")["due"]
            post(204, '{"typing":false}')
            self.assertEqual(store._desk_batch("david")["due"], due)
            post(204)
            self.assertGreater(store._desk_batch("david")["due"], due)
        policy = self.home / "desk-chat.json"
        desk._write_private(policy, dict(json.loads(policy.read_text()), compose=False))
        post(403)
        self.api(path, status=403)
