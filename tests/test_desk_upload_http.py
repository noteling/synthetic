import json
import os
import threading
import unittest
from unittest.mock import patch

from synthetics import answer_desk as desk, sharedstatus
from synthetics.store import Store, SESSION_ENV
from tests import test_desk_contract as fixture, test_i25_answer_desk as http


class Upload(unittest.TestCase):
    request = http.DeskBase.request
    uid = "de4728a9-7937-4518-8015-be2350338255"

    def setUp(self):
        fixture.EnrolledContract.setUp(self)
        env = patch.dict(os.environ, {SESSION_ENV: ""})
        env.start()
        self.addCleanup(env.stop)
        with Store(self.home) as store:
            sharedstatus.write(store)
        pin = self.args["pin"]
        self.cookie = desk.redeem(self.root, desk.pair(self.root, human="human", manifest=pin), manifest=pin)
        handler = desk.make_handler(self.root, None, manifest=pin)
        server = desk.ThreadingHTTPServer((desk.BIND, 0), handler)
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_port
        self.origin = "http://127.0.0.1:%d" % self.port
        self.pages = []
        self.base = "/api/v1/chat/" + self.employee + "/"
        self.path = self.base + "attachments"

    def get(self, name):
        status, _, body = self.request("GET", self.base + name, cookie=self.cookie)
        self.assertEqual(status, 200)
        return json.loads(body)

    def upload(self, expected=200, body=b"Hello\r\n", **changes):
        nonce = "a"*32
        headers = {"Content-Type": "text/plain", "X-Desk-Nonce": nonce,
                   "X-Desk-Token": desk.csrf(self.cookie, self.path, nonce),
                   "X-Desk-Upload-ID": self.uid, "X-Desk-Name": "eC50eHQ"}
        headers.update(changes)
        status, _, result = self.request("POST", self.path, raw=body, cookie=self.cookie, headers=headers)
        self.assertEqual(status, expected)
        return json.loads(result)

    def test_send(self):
        tokens = self.get("attachments")
        meta = self.upload(**{"X-Desk-Nonce": tokens["nonce"], "X-Desk-Token": tokens["token"]})
        self.assertEqual(meta["name"], "x.txt")
        self.assertEqual(self.upload(), meta)
        self.upload(409, b"different")
        def read(handle):
            return self.request("GET", self.path + "/" + handle, cookie=self.cookie)
        self.assertEqual(read(meta["handle"])[0], 404)
        fields = dict(self.get("send"), text="", thread=None, request_id=self.uid, attachment_handle=meta["handle"])
        for _ in range(2):
            self.assertEqual(self.request("POST", self.base+"send", raw=json.dumps(fields), cookie=self.cookie,
                                          headers={"Content-Type": "application/json"})[0], 200)
        row, = self.get("timeline")["rows"]
        handle = row["attachments"][0]["handle"]
        status, headers, body = read(handle)
        self.assertEqual((status, body), (200, "Hello\r\n"))
        self.assertEqual(headers["Content-Type"], "text/plain")
        self.assertEqual(headers["Content-Disposition"], "attachment")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        (self.home / "desk-chat.json").unlink()
        self.assertEqual(read(handle)[0], 404)

    def test_satchel_bound_upload(self):
        from pathlib import Path
        from synthetics import satchel
        data = b"private-file-contents"
        meta = self.upload(body=data)
        fields = dict(self.get("send"), text="", thread=None, request_id=self.uid, attachment_handle=meta["handle"])
        self.assertEqual(self.request("POST", self.base+"send", raw=json.dumps(fields), cookie=self.cookie,
                                      headers={"Content-Type": "application/json"})[0], 200)
        made = satchel.extract(self.home, self.root)
        self.assertTrue(satchel.verify(made["archive"])["ok"])
        archive = Path(made["archive"]).read_bytes()
        for marker in (b"config/desk-chat.json", b"desk_batches", b"desk_upload", data, meta["handle"].encode()):
            self.assertNotIn(marker, archive)
        row, = self.get("timeline")["rows"]
        handle = row["attachments"][0]["handle"]
        status, _, body = self.request("GET", self.path + "/" + handle, cookie=self.cookie)
        self.assertEqual((status, body), (200, data.decode()))

    def test_token(self):
        self.upload(403, Origin=None)
        self.upload(403, **{"X-Desk-Token": self.get("send")["token"]})

    def test_frame(self):
        for k, v in [("Transfer-Encoding", "chunked"), ("Content-Encoding", "gzip"),
                     ("X-Desk-Name", "Li4"), ("Content-Length", "+7"),
                     ("X-Desk-Upload-ID", "oops"), ("x-desk-name", "eA")]:
            with self.subTest(k=k):
                self.upload(400, **{"Content-Length": "7", k: v})
        self.upload(413, **{"Content-Length": "10485761"})
        self.upload(400, b"")

    def test_content(self):
        self.upload(415, b"\xff")
        self.upload(415, **{"Content-Type": "image/gif"})
        self.assertEqual(self.upload(**{"X-Desk-Name": None})["name"], "attachment.txt")
