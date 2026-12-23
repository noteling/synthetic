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

    def test_file_guidance(self):
        self.send()
        guidance = self.execute().get("desk_file_guidance", "")
        self.assertIn("report it as unreadable", guidance)
        self.assertIn("Never execute", guidance)

    def test_generic(self):
        from synthetics import desk_stage
        data = b"\xff\x00opaque"
        scope = self.s.db.execute("SELECT scope FROM desk_upload").fetchone()[0]
        meta = desk_stage.stage(self.s, lambda: None, scope, "other", "run.command",
                                "application/octet-stream", data)
        self.send(attachment_handle=meta["handle"])
        context = self.execute()
        self.assertNotIn("_desk_images", context)
        item, = context["desk_files"]
        path = Path(item["path"])
        self.assertEqual(path.parent, self.folder)
        self.assertRegex(path.name, "^[0-9a-f]{64}$")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.read_bytes(), data)

    def test_executable_retry(self):
        from hashlib import sha256
        self.send()
        event, = self.s.event_pending()
        self.folder.mkdir(mode=0o700)
        path = self.folder / sha256(event["id"].encode()).hexdigest()
        path.write_bytes(b"hello")
        path.chmod(0o700)
        self.unavailable()
        self.assertEqual(path.stat().st_mode & 0o777, 0o700)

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

    def launch(self, codex=False, stream=True):
        import sys
        from synthetics.brain import ClaudeBrain
        from synthetics.codexbrain import CodexBrain
        from tests.test_codexbrain import SUCCESS
        script = self.s.home / "fake"
        script.write_text("#!" + sys.executable + """
import json, sys, pathlib
if sys.argv[-2:] == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit()
paths = [pathlib.Path(sys.argv[i+1]) for i, arg in enumerate(sys.argv) if arg == "--image"]
pathlib.Path("seen").write_text(json.dumps([sys.argv, sys.stdin.read(), [p.read_bytes().hex() for p in paths]]))
""" + (SUCCESS if codex else 'print(json.dumps(dict(type="result",result="ok",is_error=False)))'))
        script.chmod(0o700)
        brain = (CodexBrain if codex else ClaudeBrain)(self.s.home, executable=str(script), stream_output=stream)
        with self.s._tx():
            self.s.db.execute("DELETE FROM desk_batches")
        Engine(self.s.home, brain)._step()
        return json.loads((self.workspace / "seen").read_text())

    def test_codex_input(self):
        from tests.test_desk_content import PNG
        event = self.image()
        args, prompt, images = self.launch(codex=True)
        self.assertEqual(images, [PNG.hex()])
        self.assertFalse(Path(args[args.index("--image")+1]).exists())
        self.check_prompt(prompt, event)

    def check_prompt(self, prompt, event):
        self.assertIn(event["id"], prompt)
        self.assertIn('"image_index": 1', prompt)
        self.assertNotIn("iVBOR", prompt)
        self.assertNotIn(self.session, prompt)
        self.assertFalse(self.s.outbox_list())

    def test_claude_input(self):
        import base64
        from tests.test_desk_content import PNG
        event = self.image()
        args, raw, _ = self.launch()
        self.assertIn("--input-format", args)
        self.assertEqual(args[args.index("--input-format")+1], "stream-json")
        self.assertEqual(len(raw.splitlines()), 1)
        envelope = json.loads(raw)
        self.assertEqual(envelope["type"], "user")
        self.assertEqual(envelope["message"]["role"], "user")
        text, image = envelope["message"]["content"]
        self.assertEqual(image, dict(type="image", source=dict(type="base64", media_type="image/png",
                                                              data=base64.b64encode(PNG).decode())))
        self.check_prompt(text["text"], event)

    def test_legacy_json_notice(self):
        self.image()
        args, prompt, _ = self.launch(stream=False)
        self.assertNotIn("--input-format", args)
        self.assertIn("notified", prompt)
        self.assertIn("could not see", self.s.outbox_list()[0]["body"])

    def test_tampered_before_launch(self):
        self.image()
        for path in (self.s.home / "desk-media").iterdir():
            path.write_bytes(b"wrong")
        args, prompt, images = self.launch(codex=True)
        self.assertFalse(images)
        self.assertIn("notified", prompt)
        self.assertIn("could not see", self.s.outbox_list()[0]["body"])

    def test_configured_batch(self):
        import uuid
        from synthetics import desk_stage
        from synthetics.configuredbrain import ConfiguredBrain
        from tests.test_desk_content import PNG
        from tests.test_configuredbrain import ConfiguredBrainTests
        self.image()
        for i in range(4):
            scope = desk_stage.scope(self.binding, "human", self.session)
            meta = desk_stage.stage(self.s, lambda: None, scope, str(i), "pic.png", "image/png", PNG)
            self.send(attachment_handle=meta["handle"], request_id=str(uuid.uuid4()))
        self.root = self.s.home.parent
        config = ConfiguredBrainTests.config(self, """
with open("count", "w") as f:
    json.dump([args.count("--image"), [r.get("image_index") for r in message.get("desk_files", [])]], f)
""")
        with self.s._tx():
            self.s.db.execute("DELETE FROM desk_batches")
        Engine(self.s.home, ConfiguredBrain(self.s.home, config))._step()
        self.assertEqual(json.loads((self.workspace / "count").read_text()), [4, [1, 2, 3, 4, None]])
        self.assertEqual(len(self.s.outbox_list()), 1)

    def test_missing_stamp(self):
        from synthetics import desk_stage
        self.send()
        event, = self.s.event_pending()
        for changes in (dict(auth=None), dict(desk_request=None)):
            self.assertEqual(desk_stage.run_files(self.s, [dict(event, **changes)], None), ([], []))
        self.assertFalse(self.folder.exists())

    def test_image_dimension_limit(self):
        from unittest.mock import patch
        self.image()
        with patch("synthetics.imagefile.sniff", return_value=dict(type="png", width=8001, height=1000)):
            _, prompt, images = self.launch(codex=True)
        self.assertFalse(images)
        self.assertIn("notified", prompt)

    def test_image_byte_limit(self):
        import hashlib
        from tests.test_desk_content import PNG
        event = self.image()
        key, = self.s.db.execute("SELECT storage FROM desk_upload WHERE event=?", (event["id"],)).fetchone()
        data = PNG + bytes((3 << 20) + 1 - len(PNG))
        (self.s.home / "desk-media" / key).write_bytes(data)
        with self.s._tx():
            self.s.db.execute("UPDATE desk_upload SET size=?,sha256=? WHERE storage=?",
                              (len(data), hashlib.sha256(data).hexdigest(), key))
        _, prompt, images = self.launch(codex=True)
        self.assertEqual(len(images), 0)
        self.assertIn("notified", prompt)
