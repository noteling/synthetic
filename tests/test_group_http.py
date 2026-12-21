import unittest
from unittest.mock import patch
import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from uuid import uuid4

from synthetics import answer_desk as desk, group_gate as gate, chat_pages
from tests import test_group_gate as fixtures


class GroupHTTP(fixtures.GateFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        handler = desk.make_handler(self.root, self.state / "absent", manifest=self.pin)
        server = ThreadingHTTPServer((desk.BIND, 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.address = server.server_address
        self.pair()

    def pair(self):
        code = desk.pair(self.root, human="owner", manifest=self.pin)
        self.cookie = desk.redeem(self.root, code, manifest=self.pin)

    def call(self, suffix="", data=None, status=200, origin=True):
        connection = http.client.HTTPConnection(*self.address, timeout=15)
        headers = {"Cookie": "desk=" + self.cookie, "Content-Type": "application/json"}
        if origin:
            headers["Origin"] = "http://%s:%d" % self.address
        try:
            connection.request("POST" if data is not None else "GET", "/api/v1/chat/groups" + suffix,
                               None if data is None else json.dumps(data), headers)
            response = connection.getresponse()
            body = response.read()
            self.assertEqual(response.status, status, body)
            if status == 200:
                return json.loads(body)
        finally:
            connection.close()

    def test_flow(self):
        self.call(status=404)
        self.enable()
        fields = dict(self.request, **self.call("/create"))
        self.call("/create", fields, 403, origin=False)
        self.call("/create", dict(fields, author="human"), 400)
        room = self.call("/create", fields)["id"]
        self.assertEqual(self.call("/create", fields)["id"], room)
        self.call("/create", dict(fields, name="B"), 409)
        self.assertEqual(self.call()["rows"][0]["id"], room)
        send = "/" + room + "/send"
        fields.update(text="Hello", mentions=[], request_id=str(uuid4()))
        del fields["name"], fields["members"]
        self.call(send, fields, 403)
        fields.update(self.call(send))
        receipt = self.call(send, fields)
        self.assertEqual(receipt["receipt"], "accepted")
        self.assertEqual(self.call("/" + room + "/timeline")["rows"][0]["id"], receipt["id"])

    def test_fences(self):
        self.enable()
        fields = dict(self.request, **self.call("/create"))
        gate.disable(self.root)
        self.enable()
        self.call("/create", fields, 403)
        fields.update(self.call("/create"))
        self.pair()
        self.call("/create", fields, 403)
        desk.logout_all(self.root)
        self.call(status=401)

    def test_cursor(self):
        epoch = self.enable()
        with self.open(epoch) as (ledger, _):
            for _ in range(chat_pages.SIZE + 1):
                ledger.create(dict(self.request, request_id=str(uuid4())))
        suffix = "?older=" + self.call()["older"]
        self.assertEqual(len(self.call(suffix)["rows"]), 1)
        gate.disable(self.root)
        self.enable()
        self.call(suffix, status=404)

    def test_logout_during_validation(self):
        from synthetics import group_contract
        self.enable()
        fields = dict(self.request, **self.call("/create"))
        verify = gate._verify

        def revoke(*args):
            result = verify(*args)
            desk.logout_all(self.root)
            return result

        with patch.object(gate, "_verify", revoke):
            status, _ = group_contract.handle(self.root, self.pin, self.cookie,
                                              "/api/v1/chat/groups/create", fields)
        self.assertEqual(status, 401)
        self.pair()
        self.assertEqual(self.call()["rows"], [])

    def test_worker_round_trip(self):
        from synthetics import engine
        from synthetics.brain import BrainResult
        from synthetics.promptcontext import render_context
        from synthetics.store import Store

        class Tick:
            done = False

            def is_set(self):
                return self.done

            def wait(self, seconds):
                self.done = True

        def tick():
            desk._drain_groups(self.root, self.pin, Tick())

        self.enable()
        room = self.call("/create", dict(self.request, **self.call("/create")))["id"]
        send = "/" + room + "/send"
        timeline = "/" + room + "/timeline"
        post = self.call(send, dict(self.call(send), text="human-canary",
                                    mentions=self.members[1:], request_id=str(uuid4())))["id"]
        seen = []

        class Brain:
            def run(self, context):
                seen.append(render_context(context, ""))
                return BrainResult('{"reply":"answer-canary @everyone"}' if len(seen) == 1
                                   else '{"reply":null}', cost=0.05)

        workers = [engine.Engine(self.root / i, Brain()) for i in ("1", "2")]
        tick()
        self.assertEqual(workers[0].run(), [])
        self.assertEqual(len(workers[1].run()), 1)
        self.assertIn("human-canary", seen[0])
        self.assertNotIn("answer-canary", seen[0])
        tick()
        self.assertEqual(len(workers[0].run()), 1)
        self.assertIn("answer-canary", seen[1])
        tick()
        for worker in workers:
            self.assertEqual(worker.run(), [])
        self.assertEqual(len(seen), 2)
        answer, original = self.call(timeline)["rows"]
        self.assertEqual((answer["parent"], answer["author"]), (post, self.members[1]))
        self.assertEqual({d["employee"]: d["turn"] for d in original["delivery"]},
                         dict(zip(self.members, ["passed", "answered"])))
        for d in answer["delivery"]:
            self.assertEqual((d["state"], d["turn"]), ("delivered", None))
        for i in ("1", "2"):
            with Store(self.root / i) as store:
                self.assertNotIn("-canary", str(store.context()))
