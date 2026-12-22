import hashlib
import json
import os
from unittest.mock import patch

from synthetics import answer_desk as desk, capture, sharedstatus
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
        self.api(self.send, data, 404)
        key.write_bytes(b"1"*64)
        capture.write_humans(self.home, dict(default_human="other", senders=["other"]))
        self.api(self.send, data, 404)
        self.manifest.unlink()
        self.api(self.send, data, 401)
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

    def answers(self, pin_grant=True, policy_grant=True):
        for member in self.members:
            member.pop("owner_answers", None)
        self.grant()
        for member, enabled in zip(self.members, (pin_grant, False)):
            member["owner_answers"] = enabled
        path = self.home / "desk-chat.json"
        desk._write_private(path, dict(json.loads(path.read_bytes()), owner_answers=policy_grant))
        desk._write_private(self.manifest, dict(v=3, generation="b"*32, human="david", homes=self.members))
        pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        self.server.RequestHandlerClass = desk.make_handler(self.root, self.key, manifest=pin)
        self.cookie = desk.redeem(self.root, desk.pair(self.root, human="david", manifest=pin), manifest=pin)

    def test_answer_scope(self):
        def check(enabled):
            data = self.api("/api/v1/inbox")
            self.assertEqual([c.get("body") for c in data["needs_you"]
                              if c["ref"]["id"] == self.question["id"]], [self.question["body"]])
            self.assertNotIn("SENTINEL", json.dumps(data["team"]))
            for card in data["needs_you"] + data["you_could"]:
                self.assertFalse({"nonce", "token", "answer"} & card.keys())
            self.assertEqual([c["ref"]["id"] for g in ("needs_you", "you_could")
                              for c in data[g] if c.get("can_answer")], [self.question["id"]] if enabled else [])

        with Store(self.home) as store:
            store.question_ask("david", "[suggest] Try later", key="later")
            for mark in ("approval_id", "click_id", "consent", "unknown"):
                row = store.question_ask("david", "Special " + mark, key=mark)
                with store._tx():
                    store._save("questions", dict(row, **{mark: None}), "fixture")
        self.grant()
        check(False)
        self.answers()
        check(True)
        self.answers(False)
        check(False)
        self.answers(policy_grant=1)
        check(False)

    def owner_call(self, action="review", session="1"*64, **fields):
        pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        employee = self.members[0]["employee"]
        binding = desk.ChatBinding(self.home, employee, "david", pin)
        request = dict(employee=employee, question_id=self.question["id"], **fields)
        return binding.call(None, action, request, session=session)

    def test_owner_commit(self):
        self.answers()
        form = self.owner_call()
        self.assertEqual(form.pop("body", None), self.question["body"])
        self.assertEqual(form.pop("question_id"), self.question["id"])
        form["answer"] = " yes\nsecond "
        saved = self.owner_call("answer", **form)
        self.assertEqual(saved.get("status"), "accepted")
        self.assertEqual(self.owner_call("answer", **form), saved)
        self.assertEqual(self.owner_call("answer", **dict(form, answer="yes\nsecond"))["error"]["code"], "conflict")
        with Store(self.home) as store:
            event = store._get("events", saved["event_id"])
            self.assertEqual(event["body"], form["answer"])
            self.assertEqual(event["auth"]["channel"], "desk-owner-v1")
            self.assertEqual(event["level"], "urgent")
            self.assertEqual(event["reply_to"], self.question["id"])
            self.assertEqual(store._get("questions", self.question["id"])["answer_event_id"], event["id"])
            self.assertEqual(store._get("works", self.work["id"])["status"], "ready")
            self.assertFalse(store.outbox_list("pending"))
            self.assertEqual(store.db.execute("SELECT count(*) FROM events WHERE id=?", (event["id"],)).fetchone()[0], 1)
        self.answers(policy_grant=False)
        self.assertIn("error", self.owner_call("answer", **form))

    def test_owner_stale(self):
        self.answers()
        form = self.owner_call()
        self.assertIn("nonce", form)
        args = dict(nonce=form["nonce"], token=form["token"], answer="ok")
        self.assertEqual(self.owner_call("answer", session="2"*64, **args)["error"]["code"], "auth_failed")
        with Store(self.home) as store, store._tx():
            for table, key in (("questions", "id"), ("messages", "message_id")):
                store._save(table, dict(store._get(table, self.question[key]), body="Changed?"), "fixture")
        self.assertEqual(self.owner_call("answer", **args)["error"]["code"], "conflict")
        self.assertEqual(self.stored()[0], "open")

    def test_owner_native(self):
        self.answers()
        self.key.write_bytes(b"")
        path = "/api/v1/q/rowan/" + self.question["id"]
        code, headers, raw = self.request("GET", path, cookie=self.cookie)
        self.assertEqual(code, 200)
        self.assertIn("no-store", headers["Cache-Control"])
        form = json.loads(raw)
        self.assertEqual(form.pop("body"), self.question["body"])
        self.assertEqual(form.pop("question_id"), self.question["id"])
        self.assertEqual(set(form), {"nonce", "token"})
        form["answer"] = "é"*4096
        for fields in (dict(form, extra="1"), dict(form, answer=1), dict(form, answer=" \n"),
                       dict(form, answer=form["answer"]+"!"), dict(form, answer="\ud800")):
            self.api(path, fields, 400)
        duplicate = '{"answer":"other",' + json.dumps(form)[1:]
        self.assertEqual(self.request("POST", path, raw=duplicate.encode(), cookie=self.cookie,
                                      headers={"Content-Type": "application/json"})[0], 400)
        self.api(path, dict(form, token="0"*128), 403)
        self.api(path + "?answer", status=404)
        self.assertEqual(self.request("GET", path[7:], cookie=self.cookie)[0], 403)
        self.assertEqual(self.stored()[0], "open")
        saved = self.api(path, form)
        self.assertEqual(set(saved), {"status", "event_id"})
        self.assertEqual(saved["status"], "accepted")
        self.assertEqual(self.api(path, form), saved)
        self.api(path, dict(form, answer="different"), 409)
        self.api(path, status=404)
        data = self.api("/api/v1/inbox")
        self.assertEqual(data["needs_you"], [])
        self.assertEqual(data["team"][0]["needs_count"], 0)
        self.assertFalse(desk.journal(self.root))

    def test_owner_audit(self):
        self.answers()
        form = self.owner_call()
        args = dict(nonce=form["nonce"], token=form["token"], answer="PRIVATE")
        self.assertIn("error", self.owner_call("answer", session="3"*64, **args))
        with Store(self.home) as store:
            store.db.execute("""CREATE TRIGGER fail_audit BEFORE INSERT ON audit
                WHEN NEW.action='desk.owner_answer' AND json_extract(NEW.data,'$.result')='accepted'
                BEGIN SELECT RAISE(ABORT,'audit failed'); END""")
        with self.assertRaises(desk.Refused):
            self.owner_call("answer", **args)
        self.assertEqual(self.stored()[0], "open")
        with Store(self.home) as store:
            store.db.execute("DROP TRIGGER fail_audit")
            self.assertIsNone(store.db.execute("SELECT id FROM events WHERE data LIKE '%PRIVATE%'").fetchone())
        saved = self.owner_call("answer", **args)
        self.assertEqual(self.owner_call("answer", **args), saved)
        with Store(self.home) as store:
            rows = [json.loads(r[0]) for r in store.db.execute(
                "SELECT data FROM audit WHERE action='desk.owner_answer' ORDER BY seq")]
        self.assertEqual([r["result"] for r in rows], ["review", "denied", "accepted", "replay"])
        self.assertEqual(rows[1], {"result": "denied", "reason": "auth_failed", "operation": "answer"})
        for secret in (form["body"], "PRIVATE", form["nonce"], form["token"]):
            self.assertNotIn(secret, json.dumps(rows))

    def test_owner_concurrent(self):
        from concurrent.futures import ThreadPoolExecutor
        self.answers()
        form = self.owner_call()
        def submit(text):
            return self.owner_call("answer", nonce=form["nonce"], token=form["token"], answer=text)
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(submit, ["first", "other"] * 2))
        self.assertEqual(results[:2], results[2:])
        self.assertEqual(sum("event_id" in r for r in results), 2)
        self.assertIn({"error": {"code": "conflict"}}, results)
        with Store(self.home) as store:
            events = store.db.execute("SELECT data FROM events WHERE json_extract(data,'$.reply_to')=?",
                                      (self.question["id"],)).fetchall()
            self.assertEqual(len(events), 1)
            event = json.loads(events[0][0])
            self.assertEqual(event["source"], "lookout:answer")
            self.assertEqual(event["thread"], self.question.get("thread"))
            with store._tx():
                store._save("events", dict(event, auth=None), "fixture")
        self.assertEqual(submit(event["body"])["error"]["code"], "conflict")

    def test_owner_linkage(self):
        self.answers()
        path = "/api/v1/q/rowan/" + self.question["id"]
        form = self.api(path)
        submit = dict(token=form["token"], nonce=form["nonce"], answer="go")
        with Store(self.home) as store:
            row = store._get("questions", self.question["id"])
            other = store.question_ask("david", row["body"], key="other")
            message = store._get("messages", row["message_id"])
            for changes in (dict(to_id="other"), dict(to="other"), dict(approval_id=None),
                            dict(click_id=""), dict(consent=False), dict(kind="unknown"),
                            dict(message_id=other["message_id"]), dict(thread=["wrong"])):
                with self.subTest(changes=changes):
                    with store._tx():
                        store._save("questions", dict(row, **changes), "fixture")
                    self.api(path, status=404)
            with store._tx():
                store._save("questions", row, "fixture")
                store._save("messages", dict(message, question_id=other["id"]), "fixture")
            cards = self.api("/api/v1/inbox")["needs_you"]
            self.assertEqual([c["ref"]["id"] for c in cards if c.get("can_answer")], [other["id"]])
            self.api(path, submit, 409)
            self.assertEqual(store._get("questions", row["id"])["status"], "open")
            self.assertNotIn("cancelled", store._get("messages", row["message_id"]))

    def test_owner_revocation(self):
        self.answers()
        path = "/api/v1/q/rowan/" + self.question["id"]
        form = self.api(path)
        submit = dict(nonce=form["nonce"], token=form["token"], answer="private reply")
        policy = self.home / "desk-chat.json"
        original = json.loads(policy.read_bytes())

        def denied():
            for method in ("GET", "POST"):
                code, _, raw = self.request(method, path, cookie=self.cookie,
                    **(dict(raw=json.dumps(submit).encode(), headers={"Content-Type": "application/json"})
                       if method == "POST" else {}))
                self.assertIn(code, (401, 403, 404, 503))
                self.assertNotIn("SENTINEL", raw)
                self.assertNotIn("private reply", raw)

        for committed in (False, True):
            if committed:
                self.assertEqual(self.api(path, submit)["status"], "accepted")
            for field in ("owner_questions", "owner_answers", "employee", "human", "enrollment"):
                changed = original.copy()
                changed.pop(field)
                desk._write_private(policy, changed)
                denied()
            desk._write_private(policy, original)
            slot = desk.state_dir(self.root) / self.members[0]["slot"]
            key = slot.read_bytes()
            slot.write_bytes(b"2"*64)
            denied()
            slot.write_bytes(key)
            pin = self.manifest.read_bytes()
            self.manifest.write_bytes(pin + b" ")
            denied()
            self.manifest.write_bytes(pin)
            self.assertEqual(self.stored()[0], "answered" if committed else "open")

    def test_owner_other_winner(self):
        self.answers()
        form = self.owner_call()
        self.assertIn("nonce", form)
        with Store(self.home) as store:
            event = store.feed("david", "other", source="lookout:other", credential=b"d"*64,
                               reply_to=self.question["id"])
        result = self.owner_call("answer", nonce=form["nonce"], token=form["token"], answer="other")
        self.assertEqual(result["error"]["code"], "conflict")
        with Store(self.home) as store:
            self.assertEqual(store._get("questions", self.question["id"])["answer_event_id"], event["id"])
            self.assertEqual(len(store._all("events")), 1)

    def test_owner_effects(self):
        from tests.test_hops import relayed_body

        with Store(self.home) as store:
            peer = self.members[1]["employee"]
            key = b"k"*64
            store.channel_register("fieldpost", Store.credential_hash(key), ["fieldpost"], "test", routes=[peer])
            original = "question-" + "a"*32
            store.feed(peer, relayed_body(peer, "message-" + "c"*32, original, store.identity()["id"]),
                       source="fieldpost", external_id="m1", credential=key)
            work = store.work_put("Two decisions")
            other = store.question_ask(peer, "Peer decision?", key="peer", work_id=work["id"])
            self.question = store.question_ask("david", "Checkout?", thread="checkout", key="relay",
                                               relays=[original], work_id=work["id"])
            qid = self.question["id"]
            # Simulate an old routine link that cannot be made through today's API.
            routine = store.work_put("Scheduled")
            with store._tx():
                routine.update(status="waiting", routine=dict(kind="hourly-check"),
                               waiting_question_id=qid, waiting_question_ids=[qid],
                               wake_at="2030-01-01T00:00:00Z")
                store._save("works", routine, "fixture")
            capture.bind(store, "review", thread="checkout", source_prefixes=["lookout:answer"],
                         by="operator", reason="fixture")
        self.answers()
        form = self.owner_call()
        self.assertIn("token", form)
        fields = dict(nonce=form["nonce"], token=form["token"], answer="yes")
        saved = self.owner_call("answer", **fields)
        self.assertEqual(saved["status"], "accepted")
        self.assertEqual(self.owner_call("answer", **fields), saved)
        with Store(self.home) as store:
            wake = store._get("works", work["id"])["woken_by_answer"]
            self.assertEqual(wake["remaining_open"], [other["id"]])
            self.assertEqual(wake["event"], saved["event_id"])
            after = store._get("works", routine["id"])
            self.assertEqual((after["status"], after["wake_at"]), ("waiting", routine["wake_at"]))
            self.assertEqual(after["waiting_question_ids"], [])
            hops = [m["hop"]["hop"] for m in store.outbox_list() if m["kind"] == "hop"]
            self.assertEqual(hops, ["with-person", "answered-pending-relay"])
            rows = store.db.execute("SELECT project,direction,status FROM capture_outbox WHERE event_id=?",
                                    (saved["event_id"],))
            self.assertEqual(list(map(tuple, rows)), [("review", "in", "done")])
