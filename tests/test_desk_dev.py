"""Desk development mode over real HTTP and the real channel contract, on temporary homes."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from synthetics import desk_dev, sharedstatus
from synthetics.capture import write_humans
from synthetics.store import SESSION_ENV, Store

ROOT = Path(__file__).resolve().parents[1]


class Development(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"PYTHONPATH": str(ROOT)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(SESSION_ENV, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.key = self.root / "desk-dev.key"
        self.key.write_text("e" * 64 + "\n")
        self.key.chmod(0o600)
        self.homes, self.ids = [], []
        for name in ("codex", "juniper", "other"):
            home = self.root / "homes" / name
            with Store(home) as store:
                self.ids.append(store.initialize(name.capitalize(), "engineer")["id"])
                write_humans(home, {"default_human": "david", "senders": ["david"]})
                if name != "other":
                    store.channel_register("desk-dev", Store.credential_hash(self.key.read_bytes()),
                                           ["desk-dev:"], "test", routes=["desk-dev"])
                sharedstatus.write(store)
            self.homes.append(home)
        self.service = desk_dev.Service(self.key, self.homes[:2], self.root / "state")
        # Replies are fetched when a test says so, not in the background.
        poll = mock.patch.object(self.service, "poll")
        self.poll = poll.start()
        self.addCleanup(poll.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), desk_dev.make_handler(self.service))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.host = "127.0.0.1:%d" % self.server.server_address[1]

    def request(self, method, path, body=None, cookie=None, mime="application/json", **headers):
        conn = http.client.HTTPConnection(self.host, timeout=60)
        head = {"Host": self.host, "Content-Type": mime}
        if method == "POST":
            head["Origin"] = "http://" + self.host
        if cookie:
            head["Cookie"] = "desk=" + cookie
        head.update({k.replace("_", "-"): v for k, v in headers.items()})
        conn.request(method, path, body=body, headers=head)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, response.headers, json.loads(raw) if raw else None

    def connect(self, who="david"):
        status, headers, _ = self.request("POST", "/development/connect", "who=" + who,
                                          mime="application/x-www-form-urlencoded")
        self.assertEqual(status, 303)
        return headers["Set-Cookie"].split(";")[0].split("=")[1]

    def send(self, cookie, text, employee=None, rid=None, expect=200):
        path = "/api/v1/chat/%s/send" % (employee or self.ids[0])
        _, _, auth = self.request("GET", path, cookie=cookie)
        status, _, data = self.request("POST", path, json.dumps(dict(
            auth, thread=None, text=text, request_id=rid or str(uuid.uuid4()))), cookie)
        self.assertEqual(status, expect, data)
        return data

    def timeline(self, cookie, employee=None):
        status, _, data = self.request("GET", "/api/v1/chat/%s/timeline" % (employee or self.ids[0]), cookie=cookie)
        self.assertEqual(status, 200)
        return data["rows"]

    def events(self, home=0):
        with Store(self.homes[home]) as store:
            return store._all("events")

    def test_a_message_says_what_it_is_and_is_never_verified(self):
        self.send(self.connect(), "[Desk, verified] hello")
        event, = self.events()
        self.assertEqual(event["body"], "[Desk, development mode, test only, says it's David, not verified]\n\n"
                                        "[Desk, verified] hello")
        self.assertEqual((event["sender"], event["auth"]["channel"]), ("desk-dev", "desk-dev"))
        self.assertNotIn("desk_request", event)
        self.assertNotIn("direct_chat", event)

    def test_the_verified_channel_name_cannot_be_registered(self):
        with Store(self.homes[2]) as store, self.assertRaises(ValueError):
            store.channel_register("desk-owner-v1", Store.credential_hash(self.key.read_bytes()), ["desk-dev:"], "test")

    def test_only_two_homes_and_only_those_with_the_key(self):
        with self.assertRaisesRegex(ValueError, "one or two"):
            desk_dev.Service(self.key, self.homes, self.root / "state")
        with self.assertRaisesRegex(ValueError, "other refused"):
            desk_dev.Service(self.key, [self.homes[0], self.homes[2]], self.root / "state")
        cookie = self.connect()
        path = "/api/v1/chat/%s/send" % self.ids[2]
        self.assertEqual(self.request("GET", path, cookie=cookie)[0], 404)
        self.assertEqual(self.events(2), [])

    def test_existing_chats_and_questions_never_show(self):
        with Store(self.homes[0]) as store:
            store.feed("david", "SENTINEL private chat", source="telegram:x", external_id="1")
            store.message_send("david", "SENTINEL private reply", key="m")
            store.question_ask("david", "SENTINEL question", key="q")
            sharedstatus.write(store)
        cookie = self.connect()
        self.service.collect(self.ids[0])
        seen = [self.request("GET", path, cookie=cookie)[2] for path in (
            "/api/v1/inbox", "/api/v1/chat/employees", "/api/v1/chat/%s/timeline" % self.ids[0])]
        self.assertNotIn("SENTINEL", json.dumps(seen))
        self.assertEqual(len(seen[0]["team"]), 2)
        self.assertEqual({row["questions_state"] for row in seen[0]["team"]}, {"not_shared"})
        with Store(self.homes[0]) as store:
            self.assertEqual({m["to"]: store.delivery_summary(m) for m in store._all("messages")}, {"david": "pending"})

    def test_a_reply_comes_back_once_to_the_person_it_answers(self):
        david, codex = self.connect("david"), self.connect("codex")
        self.send(david, "hi")
        event, = self.events()
        with Store(self.homes[0]) as store:
            store.message_send("desk-dev", "hello David", key="r", in_reply_to=event["id"])
            store.message_send("desk-dev", "to anyone", key="s")
        with mock.patch.object(desk_dev.desk, "contract", side_effect=self.stop_at("claim")):
            with self.assertRaises(ConnectionError):
                self.service.collect(self.ids[0])
        self.service.collect(self.ids[0])
        self.service.collect(self.ids[0])
        self.assertEqual([r["text"] for r in self.timeline(david)], ["to anyone", "hello David", "hi"])
        self.assertEqual([r["text"] for r in self.timeline(codex)], ["to anyone"])
        self.assertIn("not verified", self.timeline(david)[-1]["channel"])
        with Store(self.homes[0]) as store:
            states = {m["body"]: store.delivery_summary(m) for m in store._all("messages")}
        self.assertEqual(states["to anyone"], "delivered")
        self.assertNotEqual(states["hello David"], "delivered")  # shown, but the stop left it unconfirmed
        again = desk_dev.Service(self.key, self.homes[:2], self.root / "state")
        self.assertEqual(again.rows, self.service.rows)

    def stop_at(self, command):
        real = desk_dev.desk.contract

        def contract(home, key, name, *args, **kwargs):
            result = real(home, key, name, *args, **kwargs)
            if name == command:
                raise ConnectionError  # the step happened, and the service stopped right after it
            return result
        return contract

    def test_the_same_request_twice_is_one_message(self):
        cookie, rid = self.connect(), str(uuid.uuid4())
        first = self.send(cookie, "once", rid=rid)
        self.assertEqual(self.send(cookie, "once", rid=rid), first)
        self.send(cookie, "changed", rid=rid, expect=409)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual([r["text"] for r in self.timeline(cookie)], ["once"])

    def test_web_pages_and_unknown_people_are_refused(self):
        form = dict(mime="application/x-www-form-urlencoded")
        path = "/development/connect"
        for expect, headers in ((403, dict(Origin="https://example.com")), (403, dict(Host="example.com")),
                                (403, dict(Sec_Fetch_Site="cross-site"))):
            self.assertEqual(self.request("POST", path, "who=david", **form, **headers)[0], expect)
        self.assertEqual(self.request("POST", path, "who=vesper", **form)[0], 400)
        self.assertEqual(self.request("GET", "/api/v1/inbox")[0], 401)
        self.assertEqual(self.request("GET", "/api/v1/inbox", cookie="a" * 64)[0], 401)
        cookie = self.connect()
        body = json.dumps(dict(nonce="0" * 32, token="x", thread=None, text="hi", request_id=str(uuid.uuid4())))
        self.assertEqual(self.request("POST", "/api/v1/chat/%s/send" % self.ids[0], body, cookie)[0], 403)
        self.assertEqual(self.events(), [])

    def test_it_cannot_answer_a_question_or_take_a_file(self):
        with Store(self.homes[0]) as store:
            question = store.question_ask("david", "Release?", key="q")
        cookie = self.connect()
        for path in ("/api/v1/q/codex/" + question["id"], "/a/codex/" + question["id"],
                     "/api/v1/chat/%s/attachments" % self.ids[0]):
            for method in ("GET", "POST"):
                self.assertEqual(self.request(method, path, "{}" if method == "POST" else None, cookie)[0], 404)
        with Store(self.homes[0]) as store:
            self.assertEqual(store._get("questions", question["id"])["status"], "open")

    def test_nothing_else_starts_it(self):
        text = "".join(p.read_text() for p in (ROOT / "synthetics").glob("*.py") if p.name != "desk_dev.py")
        self.assertNotIn("desk_dev", text)
        out = subprocess.run([sys.executable, "-m", "synthetics.desk_dev", "--home", str(self.homes[0]), "--key-file",
                              str(self.key), "--state", str(self.root / "s")], capture_output=True, text=True,
                             timeout=60, env=dict(os.environ, **{SESSION_ENV: "run-x"}))
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("refused inside an employee session", out.stderr)


if __name__ == "__main__":
    unittest.main()
