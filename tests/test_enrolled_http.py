import hashlib
import json
import os
from unittest.mock import patch

from synthetics import answer_desk as desk, capture, sharedstatus
from synthetics.store import SESSION_ENV, Store
from tests.test_i25_answer_desk import DeskBase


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
