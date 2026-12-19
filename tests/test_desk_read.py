import hashlib
import unittest

from synthetics import chat_history as chat, imagefile
from synthetics.store import ChannelError
from tests import test_desk_bind as fixture


class Read(unittest.TestCase):
    setUp = fixture.Bind.setUp
    enable = fixture.Bind.enable
    send = fixture.Bind.send
    denied = fixture.Bind.denied

    def row(self):
        history = chat.chat_history(*self.args, binding=self.binding, session=self.session)
        rows, = history["messages"].values()
        row, = rows
        return row

    def read(self, handle):
        return chat.download(*self.args, binding=self.binding, session=self.session, handle=handle)

    def missing(self, handle):
        with self.assertRaises(ChannelError) as error:
            self.read(handle)
        self.assertEqual(error.exception.code, "unknown_message")

    def test_rotate(self):
        self.send(text="")
        first, = self.row()["attachments"]
        self.assertNotEqual(first["handle"], self.handle)
        self.session = "5"*64
        row = self.row()
        self.assertEqual(row["request_id"], self.request["request_id"])
        self.assertEqual(row["text"], "")
        self.assertEqual(row["kind"], "attachment")
        current, = row["attachments"]
        self.missing(first["handle"])
        self.assertEqual(self.read(current["handle"]), ("text/plain", b"hello"))
        self.assertEqual(current, dict(name="x", sha256=hashlib.sha256(b"hello").hexdigest(),
                                     size=5, mime="text/plain", handle=current["handle"]))

    def test_purpose(self):
        self.missing(self.handle)
        self.send()
        self.missing(self.handle)
        meta, = self.row()["attachments"]
        self.missing(meta["sha256"])
        self.denied("unknown_message", attachment_handle=meta["handle"],
                    request_id=self.request["request_id"][:-1]+"6")

    def test_visibility(self):
        self.send()
        meta, = self.row()["attachments"]
        self.enable(connectors={})
        self.missing(meta["handle"])
        self.enable(human="different")
        with self.assertRaises(ChannelError) as error:
            self.read(meta["handle"])
        self.assertEqual(error.exception.code, "not_routed")

    def test_changed(self):
        self.send()
        meta, = self.row()["attachments"]
        next((self.s.home / "desk-media").iterdir()).write_bytes(b"other")
        self.missing(meta["handle"])
        self.assertEqual(self.row()["text"], "hello")

    def test_outgoing(self):
        file = self.s.workspace / "picture.png"
        data = imagefile.PNG_MAGIC + bytes(4) + b"IHDR" + (bytes(3)+b"\x01")*2
        file.write_bytes(data)
        sent = self.s.message_send("human", "caption", image=str(file), key="a")
        file.unlink()
        row = self.row()
        self.assertEqual(row["text"], "caption")
        meta, = row["attachments"]
        self.assertEqual(meta["name"], file.name)
        self.assertEqual(self.read(meta["handle"]), ("image/png", data))
        imagefile.snapshot_path(self.s.home, sent["image"]).unlink()
        self.missing(meta["handle"])

    def test_unsafe_outgoing_name(self):
        from tests.test_desk_content import PNG
        file = self.s.workspace / "picture\u202e.png"
        file.write_bytes(PNG)
        self.s.message_send("human", "caption", image=str(file), key="a")
        meta, = self.row()["attachments"]
        self.assertEqual(meta["name"], "attachment.png")
