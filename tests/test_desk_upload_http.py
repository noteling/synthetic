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

    def test_unknown_file(self):
        mime = "application/octet-stream"
        data = b"PK\x03\x04opaque"
        headers = {"Content-Type": mime}
        # ../x: reject before staging, then reuse the ID with a safe name.
        self.upload(400, data, **headers, **{"X-Desk-Name": "Li4veA"})
        meta = self.upload(body=data, **headers, **{"X-Desk-Name": None})
        self.assertEqual((meta["mime"], meta["name"]), (mime, "attachment.bin"))
        fields = dict(self.get("send"), text="", thread=None, request_id=self.uid, attachment_handle=meta["handle"])
        self.assertEqual(self.request("POST", self.base+"send", raw=json.dumps(fields), cookie=self.cookie,
                                      headers={"Content-Type": "application/json"})[0], 200)
        row, = self.get("timeline")["rows"]
        info, = row["attachments"]
        self.assertEqual(info["mime"], mime)
        status, response, body = self.request("GET", self.path + "/" + info["handle"], cookie=self.cookie)
        self.assertEqual((status, body), (200, data.decode()))
        self.assertEqual(response["Content-Type"], mime)
        self.assertEqual(response["Content-Disposition"], "attachment")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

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

    def sent_file(self, text=""):
        self.stage_handle = self.upload()["handle"]
        fields = dict(self.get("send"), text=text, thread=None, request_id=self.uid,
                      attachment_handle=self.stage_handle)
        self.assertEqual(self.request("POST", self.base+"send", raw=json.dumps(fields), cookie=self.cookie,
                                      headers={"Content-Type": "application/json"})[0], 200)
        row, = self.get("timeline")["rows"]
        self.handle = row["attachments"][0]["handle"]
        return row

    def remove(self, expected=200, handle=None, token_path="remove"):
        fields = dict(self.get(token_path), handle=handle or self.handle)
        status, _, body = self.request("POST", self.base+"remove", raw=json.dumps(fields), cookie=self.cookie,
                                       headers={"Content-Type": "application/json"})
        self.assertEqual(status, expected)
        if status == 200:
            self.assertEqual(json.loads(body), {"receipt": "removed"})

    def test_remove(self):
        from pathlib import Path
        from synthetics import desk_stage
        before = self.sent_file()
        with Store(self.home) as store:
            events = store.event_pending()
            files, _ = desk_stage.run_files(store, events, None)
            copy = Path(files[0]["path"])
            self.assertTrue(copy.exists())
        self.remove()
        self.assertEqual(self.request("GET", self.path + "/" + self.handle, cookie=self.cookie)[0], 404)
        self.assertEqual(copy.read_bytes(), b"Hello\r\n")
        self.assertFalse(list((self.home / "desk-media").iterdir()))
        with Store(self.home) as store:
            self.assertEqual(desk_stage.used(store), 0)
            self.assertIsNone(store.db.execute("SELECT 1 FROM desk_upload WHERE handle=?",
                                              (self.stage_handle,)).fetchone())
            self.assertEqual(desk_stage.run_files(store, events, None), ([], []))
        after, = self.get("timeline")["rows"]
        self.assertEqual((after["id"], after["text"], after["kind"]), (before["id"], "file removed", "message"))
        self.assertNotIn("attachments", after)
        self.remove(404)

    def test_remove_during_employee_save(self):
        from pathlib import Path
        from synthetics import desk_stage
        self.sent_file()
        with Store(self.home) as store:
            files, _ = desk_stage.run_files(store, store.event_pending(), None)
            copy = Path(files[0]["path"])
            private, = (self.home / "desk-media").iterdir()
        unlink = os.unlink

        def save_then_unlink(key, *args, **kwargs):
            # Force an atomic editor save at the first attachment unlink,
            # after any content check but before a pathname can be removed.
            if key in (copy.name, private.name) and not saved:
                tmp = copy.with_suffix(".tmp")
                tmp.write_bytes(b"edited")
                tmp.replace(copy)
                saved.append(key)
            return unlink(key, *args, **kwargs)

        saved = []
        with Store(self.home) as store, store._tx():
            row = store.db.execute("SELECT * FROM desk_upload WHERE state='bound'").fetchone()
            with patch.object(os, "unlink", save_then_unlink):
                desk_stage.remove(store, row)
        self.assertTrue(saved)
        self.assertTrue(copy.exists(), "employee edit was deleted")
        self.assertEqual(copy.read_bytes(), b"edited")

    def test_remove_wrong_sender(self):
        self.sent_file()
        with Store(self.home) as store:
            event, = store.event_pending()
            event["sender"] = "another-owner"
            store.db.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(event), event["id"]))
        self.remove(404)
        self.assertTrue(list((self.home / "desk-media").iterdir()))

    def test_remove_employee_session(self):
        self.sent_file()
        # Same request with and without the employee session guard.
        args = dict(action="remove", scope=desk._sha(self.cookie),
                    request=dict(employee=self.employee, handle=self.handle))
        invoke = fixture.EnrolledContract.invoke
        self.assertEqual(invoke(self, session=True, **args).get("error", {}).get("code"), "in_session")
        self.assertEqual(invoke(self, **args).get("receipt"), "removed")

    def test_remove_wrong_token(self):
        self.sent_file("caption")
        self.remove(403, token_path="send")
        self.remove(404, handle=self.stage_handle)
        self.remove()
        self.assertEqual(self.get("timeline")["rows"][0]["text"], "caption\nfile removed")

    def test_upload_size_hint(self):
        result = self.upload(413, **{"Content-Length": "10485761"})
        self.assertIn("10 MiB", result.get("message", ""))

    def test_upload_type_hint(self):
        for result in [self.upload(415, b"\xff"), self.upload(415, **{"Content-Type": "image/gif"})]:
            self.assertIn("PNG", result.get("message", ""))
            self.assertIn("generic", result.get("message", ""))

    def test_upload_cap_hint(self):
        from synthetics import desk_stage
        self.upload()
        with Store(self.home) as store:
            store.db.execute("UPDATE desk_upload SET size=?", (desk_stage.QUOTA,))
        result = self.upload(413, **{"X-Desk-Upload-ID": "00000000" + self.uid[8:]})
        self.assertIn("remove", result.get("message", ""))

    def test_remove_outgoing_image(self):
        from synthetics import imagefile
        from tests.test_desk_content import PNG
        with Store(self.home) as store:
            path = store.workspace / "image.png"
            path.write_bytes(PNG)
            sent = store.message_send("human", "caption", image=str(path), key="test")
        row, = self.get("timeline")["rows"]
        self.remove(404, handle=row["attachments"][0]["handle"])
        self.assertEqual(imagefile.snapshot_path(self.home, sent["image"]).read_bytes(), PNG)
