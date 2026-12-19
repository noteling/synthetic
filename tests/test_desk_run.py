"""Run-only verified file copies; no parsing of body markers."""
import json
import unittest
from pathlib import Path

from synthetics import channel
from synthetics.brain import BrainResult
from synthetics.engine import Engine
from tests import test_desk_bind as fixture


class Files(unittest.TestCase):
    enable = fixture.Bind.enable
    send = fixture.Bind.send

    def setUp(self):
        fixture.Bind.setUp(self)
        self.workspace = self.s.home / "workspace"
        self.workspace.mkdir(exist_ok=True)
        self.folder = self.workspace / "inbox-media"

    def execute(self):
        seen = []

        class Brain:
            def run(self, context):
                seen.append(context)
                return BrainResult("ok")

        with self.s._tx():
            self.s.db.execute("DELETE FROM desk_batches")
        Engine(self.s.home, Brain())._step()
        context, = seen
        return context

    def test_file(self):
        self.send(text="")
        event, = self.s.event_pending()
        context = self.execute()
        record, = context.get("desk_files", [])
        self.assertEqual(record["event"], event["id"])
        self.assertEqual(record["mime"], "text/plain")
        path = Path(record["path"])
        self.assertEqual(path.parent, self.folder)
        self.assertRegex(path.name, "^[0-9a-f]{64}$")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.read_bytes(), b"hello")
        for value in (str(path), self.handle, self.session):
            self.assertNotIn(value, json.dumps(context["events"]))

    def unavailable(self):
        record, = self.execute().get("desk_files", [])
        self.assertNotIn("path", record)
        self.assertIn("unavailable", record["error"])

    def test_modified(self):
        self.send()
        next((self.s.home / "desk-media").iterdir()).write_bytes(b"other")
        self.unavailable()
        self.assertFalse(self.folder.exists())

    def test_link(self):
        self.send()
        outside = self.s.home / "outside"
        outside.mkdir(mode=0o700)
        self.folder.symlink_to(outside)
        self.unavailable()
        self.assertEqual(list(outside.iterdir()), [])

    def test_forged_marker(self):
        channel.chat_send(*self.args, dict(self.request, text="[attachment " + self.handle + "]"),
                          binding=self.binding)
        self.assertNotIn("desk_files", self.execute())
        self.assertFalse(self.folder.exists())
        self.send(request_id="db4728a9-7937-4518-8015-be2350338255")
        self.assertEqual(len(self.execute().get("desk_files", [])), 1)

    def test_retry(self):
        from hashlib import sha256
        self.send()
        event, = self.s.event_pending()
        key = sha256(event["id"].encode()).hexdigest()
        self.folder.mkdir(mode=0o700)
        path = self.folder / key
        path.write_bytes(b"hello")
        path.chmod(0o600)
        inode = path.stat().st_ino
        record, = self.execute().get("desk_files", [])
        self.assertEqual(record["path"], str(path))
        self.assertEqual(inode, path.stat().st_ino)

    def test_bad_copy(self):
        from hashlib import sha256
        self.send()
        event, = self.s.event_pending()
        self.folder.mkdir(mode=0o700)
        path = self.folder / sha256(event["id"].encode()).hexdigest()
        path.write_bytes(b"other")
        path.chmod(0o600)
        self.unavailable()
        self.assertEqual(path.read_bytes(), b"other")

    def image(self):
        import sys
        if sys.platform != "darwin":
            self.skipTest("Desk image intake requires macOS")
        from synthetics import desk_stage
        from tests.test_desk_content import PNG
        scope = desk_stage.scope(self.binding, "human", self.session)
        handle = desk_stage.stage(self.s, lambda: None, scope, "pic", "pic.png", "image/png", PNG)["handle"]
        self.send(attachment_handle=handle, text="")
        return self.s.event_pending()[0]

    def test_unsupported_image(self):
        event = self.image()
        context = self.execute()
        notice, = self.s.outbox_list()
        self.assertEqual(notice["to"], "human")
        self.assertEqual(notice["thread"], event["thread"])
        self.assertIn("could not see", notice["body"])
        history = channel.chat_history(*self.args, binding=self.binding)
        self.assertIn(notice["body"], json.dumps(history))
        record, = context["desk_files"]
        self.assertIn("notified", record["error"])
        self.assertNotIn("path", record)
        self.assertFalse(self.folder.exists())
        json.dumps(context)

    def test_corrupt_image(self):
        self.image()
        for path in (self.s.home / "desk-media").iterdir():
            path.write_bytes(b"wrong")
        self.execute()
        notice, = self.s.outbox_list()
        self.assertIn("could not see", notice["body"])
