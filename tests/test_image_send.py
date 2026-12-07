"""image-send S1: an employee sends one PNG/JPEG from its workspace to the home's default human.

Groups: P path (rule 1), T type and limits (rule 2), R recipient (rule 3), S snapshot, K idempotency, C contract,
D single-home Telegram delivery (fake client), M multipart on the wire (fake Bot API server), H multi-home adapter
through the real channel contract, X the message_send tool schema."""
import hashlib
import json
import os
import stat
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

from synthetics import capture, channel, imagefile
from synthetics import telegram_homes as th
from synthetics.store import Store
from synthetics.telegram import (MAX_CAPTION_LENGTH, MAX_MESSAGE_LENGTH, OutboxDelivery, TelegramAPIError,
                                 TelegramClient, TelegramNetworkError)
import synthetics.telegram as tg
from tests.test_telegram import FakeTelegramServer, _paired_state

KEY = b"t" * 40


def png(width=320, height=200, pad=b""):
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunk = struct.pack(">I", 13) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    return imagefile.PNG_MAGIC + chunk + pad + b"\x00\x00\x00\x00IEND\xaeB`\x82"


def jpeg(width=640, height=480):
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 17, 8, height, width, 3) + b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


class FakeClient:
    """Records every call; outcomes is a list of exceptions/None consumed in call order."""

    def __init__(self, outcomes=None):
        self.calls = []
        self.outcomes = list(outcomes or [])

    def _next(self):
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome

    def send_message(self, chat_id, text, **kwargs):
        self._next()
        self.calls.append(("text", chat_id, text, kwargs))
        return {"message_id": 1000 + len(self.calls)}

    def send_photo(self, chat_id, data, filename, caption=None, reply_markup=None):
        self._next()
        self.calls.append(("photo", chat_id, (data, filename, caption), {"reply_markup": reply_markup}))
        return {"message_id": 1000 + len(self.calls)}

    def send_chat_action(self, chat_id, action="typing"):
        return True

    def get_me(self):
        return {"id": 99, "username": "testbot"}

    def get_webhook_info(self):
        return {}


class Base(unittest.TestCase):
    def setUp(self):
        self.old_umask = os.umask(0o022)   # file-mode checks set their own environment
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.store = Store(self.home)
        self.store.initialize("Codex", "manager")
        capture.write_humans(self.home, {"default_human": "david", "senders": ["david"]})
        self.ws = self.store.workspace
        self.ws.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()
        os.umask(self.old_umask)

    def put(self, name, data):
        path = self.ws / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def send(self, image, to="david", key="k1", body="Calculator shows 42"):
        return self.store.message_send(to, body, key=key, image=str(image))

    def refused(self, image, pattern, **kw):
        with self.assertRaisesRegex(ValueError, pattern):
            self.send(image, **kw)
        self.assertEqual(self.store.outbox_list(), [])   # nothing queued


class PathTests(Base):
    def test_p1_absolute_and_relative_inside_workspace(self):
        self.put("shots/calc.png", png())
        a = self.send(self.ws / "shots" / "calc.png", key="a")
        b = self.send("shots/calc.png", key="b")
        self.assertEqual(a["kind"], "image")
        self.assertEqual(a["image"]["name"], "calc.png")
        self.assertEqual(a["image"]["sha256"], b["image"]["sha256"])

    def test_p2_outside_workspace_refused(self):
        outside = self.root / "elsewhere.png"
        outside.write_bytes(png())
        self.refused(outside, "inside your workspace")
        self.refused("../../elsewhere.png", "inside your workspace")

    def test_p3_other_file_in_home_refused(self):
        (self.home / "pic.png").write_bytes(png())
        self.refused(self.home / "pic.png", "inside your workspace")
        self.refused(self.home / "humans.json", "inside your workspace")
        self.refused(self.ws, "inside your workspace")   # the workspace itself is not a file in it

    def test_p4_symlink_out_refused_symlink_in_ok(self):
        outside = self.root / "out.png"
        outside.write_bytes(png())
        os.symlink(str(outside), str(self.ws / "link.png"))
        self.refused("link.png", "inside your workspace")
        self.put("real.png", png())
        os.symlink(str(self.ws / "real.png"), str(self.ws / "alias.png"))
        self.assertEqual(self.send("alias.png")["image"]["name"], "real.png")

    def test_p5_directory_missing_and_fifo_refused(self):
        (self.ws / "dir.png").mkdir()
        self.refused("dir.png", "not a regular file")
        self.refused("missing.png", "can't be opened")
        os.mkfifo(str(self.ws / "pipe.png"))
        self.refused("pipe.png", "not a regular file")   # with no writer, a blocking open would hang here

    def test_p6_nofollow_on_the_opened_path(self):
        # realpath resolves links first; a link swapped in at the resolved path is never followed.
        self.put("x.png", png())
        real = os.path.realpath(str(self.ws / "x.png"))
        os.unlink(real)
        outside = self.root / "outside.png"   # a valid image, so only O_NOFOLLOW stops the read
        outside.write_bytes(png())
        os.symlink(str(outside), real)
        original = os.path.realpath
        imagefile.os.path.realpath = lambda p: p if p == real else original(p)
        try:
            self.refused("x.png", "can't be opened")
        finally:
            imagefile.os.path.realpath = original


class TypeTests(Base):
    def test_t1_png_and_jpeg_sizes_read_from_headers(self):
        self.put("a.png", png(1200, 800))
        self.put("b.jpg", jpeg(640, 480))
        a, b = self.send("a.png", key="a"), self.send("b.jpg", key="b")
        self.assertEqual((a["image"]["type"], a["image"]["width"], a["image"]["height"]), ("png", 1200, 800))
        self.assertEqual((b["image"]["type"], b["image"]["width"], b["image"]["height"]), ("jpeg", 640, 480))

    def test_t2_content_not_name(self):
        self.put("fake.png", b"GIF89a" + b"\x00" * 40)
        self.refused("fake.png", "Only PNG and JPEG")
        self.put("text.jpg", b"hello world, not a picture")
        self.refused("text.jpg", "Only PNG and JPEG")
        self.put("real.txt", png())
        self.assertEqual(self.send("real.txt")["image"]["type"], "png")

    def test_t3_empty_and_over_10mb(self):
        self.put("empty.png", b"")
        self.refused("empty.png", "is empty")
        limit = imagefile.MAX_BYTES
        base = png()
        self.put("max.png", png(pad=b"\x00" * (limit - len(base))))
        self.assertEqual(self.send("max.png", key="max")["image"]["size"], limit)
        self.put("big.png", png(pad=b"\x00" * (limit - len(base) + 1)))
        self.refused_keep("big.png", "larger than 10485760")

    def refused_keep(self, image, pattern):
        before = len(self.store.outbox_list())
        with self.assertRaisesRegex(ValueError, pattern):
            self.send(image, key="other")
        self.assertEqual(len(self.store.outbox_list()), before)

    def test_t4_dimension_limits(self):
        self.put("sum.png", png(5000, 5000))
        self.assertEqual(self.send("sum.png", key="ok")["image"]["width"], 5000)
        self.put("over.png", png(5000, 5001))
        self.refused_keep("over.png", "width \\+ height must be at most 10000")
        self.put("ratio.png", png(2000, 100))
        self.assertEqual(self.send("ratio.png", key="r20")["image"]["width"], 2000)
        self.put("thin.png", png(2001, 100))
        self.refused_keep("thin.png", "at most 20 times")
        self.put("zero.png", png(0, 10))
        self.refused_keep("zero.png", "at least 1 pixel")

    def test_t5_malformed_headers(self):
        self.put("noihdr.png", imagefile.PNG_MAGIC + b"\x00\x00\x00\x0dXXXX" + b"\x00" * 13)
        self.refused("noihdr.png", "no IHDR")
        self.put("noframe.jpg", b"\xff\xd8\xff\xe0\x00\x04ab\xff\xd9")
        self.refused("noframe.jpg", "no frame header")
        self.put("garbage.jpg", b"\xff\xd8\xff\xe0\x00\x04ab\x00\x00\x00\x00")
        self.refused("garbage.jpg", "malformed")
        self.put("shortlen.jpg", b"\xff\xd8\xff\xe0\x00\x01")
        self.refused("shortlen.jpg", "segment length")

    def test_t6_jpeg_fill_bytes_and_progressive_frame(self):
        data = jpeg(300, 200).replace(b"\xff\xc0", b"\xff\xff\xc2", 1)   # fill byte, then SOF2
        self.put("prog.jpg", data)
        self.assertEqual(self.send("prog.jpg")["image"]["width"], 300)


class RecipientTests(Base):
    def test_r1_only_default_human(self):
        self.put("a.png", png())
        self.refused("a.png", "only to this home's default human \\(david\\), not to quill", to="quill")
        self.refused("a.png", "default human", to="employee-" + "b" * 32)

    def test_r2_no_default_human(self):
        capture.write_humans(self.home, {"default_human": None, "senders": ["david"]})
        self.put("a.png", png())
        self.refused("a.png", "humans.json names none")
        (self.home / "humans.json").unlink()
        self.refused("a.png", "humans.json names none")

    def test_r3_question_cannot_carry_an_image(self):
        self.put("a.png", png())
        with self.assertRaisesRegex(ValueError, "messages only"):
            self.store._send("david", "q?", None, "q1", True, image="a.png")
        self.assertEqual(self.store.outbox_list(), [])

    def test_r4_plain_message_unchanged(self):
        sent = self.store.message_send("quill", "no picture", key="plain")
        self.assertEqual(sent["kind"], "message")
        self.assertNotIn("image", sent)
        self.assertFalse((self.home / "attachments").exists())


class SnapshotTests(Base):
    def test_s1_modes_and_content(self):
        data = png()
        self.put("a.png", data)
        sent = self.send("a.png")
        snap = self.home / "attachments" / (hashlib.sha256(data).hexdigest() + ".png")
        self.assertEqual(snap.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(snap.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(snap.parent.stat().st_mode), 0o700)
        self.assertEqual(sent["image"], dict(sha256=hashlib.sha256(data).hexdigest(), size=len(data), type="png",
                                             width=320, height=200, name="a.png"))
        self.assertEqual([p.name for p in snap.parent.iterdir()], [snap.name])   # no temp file left

    def test_s2_source_edited_or_deleted_after_queueing(self):
        data = png()
        self.put("a.png", data)
        sent = self.send("a.png")
        self.put("a.png", png(10, 10))
        self.assertEqual(imagefile.load(self.home, sent["image"]), data)
        (self.ws / "a.png").unlink()
        self.assertEqual(imagefile.load(self.home, sent["image"]), data)

    def test_s3_tampered_snapshot_refused(self):
        self.put("a.png", png())
        sent = self.send("a.png")
        snap = imagefile.snapshot_path(self.home, sent["image"])
        snap.write_bytes(png(11, 11))
        with self.assertRaisesRegex(imagefile.ImageError, "image changed after queueing"):
            imagefile.load(self.home, sent["image"])
        snap.unlink()
        with self.assertRaisesRegex(imagefile.ImageError, "can't be opened"):
            imagefile.load(self.home, sent["image"])

    def test_s4_existing_tampered_snapshot_is_rewritten(self):
        data = png()
        self.put("a.png", data)
        info = imagefile.check(self.ws, "a.png")[1]
        target = imagefile.snapshot_path(self.home, info)
        target.parent.mkdir(mode=0o700)
        target.write_bytes(b"junk")
        self.send("a.png")
        self.assertEqual(target.read_bytes(), data)

    def test_s6_snapshot_swapped_for_a_symlink_refused(self):
        # Same bytes behind a link out of the home: the adapter never follows it.
        self.put("a.png", png())
        sent = self.send("a.png")
        snap = imagefile.snapshot_path(self.home, sent["image"])
        outside = self.root / "outside.png"
        outside.write_bytes(png())
        snap.unlink()
        os.symlink(str(outside), str(snap))
        with self.assertRaisesRegex(imagefile.ImageError, "can't be opened"):
            imagefile.load(self.home, sent["image"])

    def test_s5_load_path_checks_name_and_home(self):
        self.put("a.png", png())
        sent = self.send("a.png")
        path = str(imagefile.snapshot_path(self.home, sent["image"]))
        self.assertEqual(imagefile.load_path(path, sent["image"], home=self.home), png())
        other = self.root / "other" / "attachments"
        other.mkdir(parents=True)
        (other / Path(path).name).write_bytes(png())
        with self.assertRaisesRegex(imagefile.ImageError, "not in this home's attachments"):
            imagefile.load_path(str(other / Path(path).name), sent["image"], home=self.home)
        with self.assertRaisesRegex(imagefile.ImageError, "does not name"):
            imagefile.load_path(str(self.ws / "a.png"), sent["image"])
        with self.assertRaisesRegex(imagefile.ImageError, "not sendable"):
            imagefile.load(self.home, dict(sent["image"], type="gif"))


class IdempotencyTests(Base):
    def test_k1_same_key_same_image_replays(self):
        self.put("a.png", png())
        first = self.send("a.png")
        again = self.send("a.png")
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(len(self.store.outbox_list()), 1)

    def test_k2_same_key_different_image_refused(self):
        self.put("a.png", png())
        self.send("a.png")
        self.put("a.png", png(10, 10))
        with self.assertRaisesRegex(ValueError, "different content"):
            self.send("a.png")
        with self.assertRaisesRegex(ValueError, "different content"):
            self.store.message_send("david", "Calculator shows 42", key="k1")   # same key, no image
        self.assertEqual(len(self.store.outbox_list()), 1)


class ContractTests(Base):
    def test_c1_feature_listed(self):
        self.assertIn("image", channel.FEATURES)

    def test_c2_pending_view_carries_the_snapshot(self):
        self.store.channel_register("telegram", Store.credential_hash(KEY), ["telegram:"], "test", routes=["david"])
        self.put("a.png", png())
        sent = self.send("a.png")
        rows = self.store.channel_pending(KEY)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["kind"], "image")
        path = row["image"].pop("path")
        self.assertEqual(row["image"], sent["image"])
        self.assertEqual(os.path.realpath(path), os.path.realpath(str(imagefile.snapshot_path(self.home, sent["image"]))))
        row["image"]["path"] = path
        self.assertEqual(imagefile.load_path(row["image"]["path"], row["image"], home=self.home), png())
        plain = self.store.message_send("david", "text", key="t")
        view = next(r for r in self.store.channel_pending(KEY) if r["message_id"] == plain["id"])
        self.assertNotIn("image", view)


class SingleHomeDeliveryTests(Base):
    def setUp(self):
        super().setUp()
        self.store.channel_register("telegram", Store.credential_hash(KEY), ["telegram:"], "test", routes=["david"])
        self.state = _paired_state(self.tmp.name)
        self.sleep = tg.time.sleep
        tg.time.sleep = lambda s: None

    def tearDown(self):
        tg.time.sleep = self.sleep
        super().tearDown()

    def run_outbox(self, client):
        return OutboxDelivery(self.state, "david", client, credential=KEY, instance="tg-1").process_outbox(self.store)

    def channel_state(self, message_id):
        message = self.store._find("messages", message_id)
        return next(iter(message["channel_states"].values()))

    def test_d1_photo_with_caption_delivered(self):
        data = png()
        self.put("a.png", data)
        sent = self.send("a.png")
        client = FakeClient()
        self.assertEqual(self.run_outbox(client), [sent["id"]])
        self.assertEqual(client.calls, [("photo", 42, (data, "a.png", "Calculator shows 42"), {"reply_markup": None})])
        st = self.channel_state(sent["id"])
        self.assertEqual((st["state"], st["receipt"]), ("delivered", "telegram:42:1001"))
        record = self.state.get_delivery(sent["id"])
        self.assertEqual((record["parts_total"], record["image"]), (1, sent["image"]["sha256"]))
        self.assertEqual(self.run_outbox(client), [])
        self.assertEqual(len(client.calls), 1)

    def test_d2_long_text_follows_the_photo(self):
        self.put("a.png", png())
        body = "x" * (MAX_CAPTION_LENGTH + 1)
        sent = self.send("a.png", body=body)
        client = FakeClient()
        self.run_outbox(client)
        self.assertEqual([c[0] for c in client.calls], ["photo", "text"])
        self.assertIsNone(client.calls[0][2][2])
        self.assertEqual(client.calls[1][2], body)
        self.assertEqual(self.channel_state(sent["id"])["receipt"], "telegram:42:1001,1002")
        # Exactly at the limit: caption only.
        sent2 = self.send("a.png", body="y" * MAX_CAPTION_LENGTH, key="k2")
        client2 = FakeClient()
        self.run_outbox(client2)
        self.assertEqual([(c[0], c[2][2]) for c in client2.calls], [("photo", "y" * MAX_CAPTION_LENGTH)])
        self.assertEqual(self.channel_state(sent2["id"])["state"], "delivered")

    def test_d3_footer_in_caption_or_last_text(self):
        self.put("a.png", png())
        sent = self.send("a.png", body="short")
        original = tg._footer
        tg._footer = lambda store: "— Codex (synthetic)"
        try:
            client = FakeClient()
            self.run_outbox(client)
            self.assertEqual(client.calls[0][2][2], "short" + tg.FOOTER_SEPARATOR + "— Codex (synthetic)")
            self.send("a.png", body="z" * MAX_CAPTION_LENGTH, key="k2")
            client = FakeClient()
            self.run_outbox(client)
            self.assertEqual([c[0] for c in client.calls], ["photo", "text"])
            self.assertTrue(client.calls[1][2].endswith("— Codex (synthetic)"))
        finally:
            tg._footer = original
        self.assertEqual(self.channel_state(sent["id"])["state"], "delivered")

    def test_d4_rejection_is_failed_without_fallback(self):
        self.put("a.png", png())
        sent = self.send("a.png")
        client = FakeClient([TelegramAPIError("Bad Request: PHOTO_INVALID_DIMENSIONS", error_code=400)])
        self.run_outbox(client)
        self.assertEqual(client.calls, [])   # no sendDocument, no text-only resend
        self.assertEqual(self.channel_state(sent["id"])["state"], "failed")
        self.assertEqual(self.store.outbox_list()[0]["delivery"], "failed")

    def test_d5_network_error_uncertain_and_429_retried(self):
        self.put("a.png", png())
        lost = self.send("a.png", key="lost")
        client = FakeClient([TelegramNetworkError("timeout")])
        self.run_outbox(client)
        self.assertEqual(self.channel_state(lost["id"])["state"], "uncertain")
        self.put("b.png", png(20, 20))
        slow = self.send("b.png", key="slow")
        client = FakeClient([TelegramAPIError("Too Many Requests", error_code=429, retry_after=1)])
        self.run_outbox(client)
        self.assertEqual([c[0] for c in client.calls], ["photo"])
        self.assertEqual(self.channel_state(slow["id"])["state"], "delivered")

    def test_d6_tampered_snapshot_failed_without_network(self):
        self.put("a.png", png())
        sent = self.send("a.png")
        imagefile.snapshot_path(self.home, sent["image"]).write_bytes(png(9, 9))
        client = FakeClient()
        self.assertEqual(self.run_outbox(client), [sent["id"]])
        self.assertEqual(client.calls, [])
        st = self.channel_state(sent["id"])
        self.assertEqual(st["state"], "failed")
        self.assertIn("image changed after queueing", self.state.get_delivery(sent["id"])["error"])

    def test_d7_unknown_kind_failed_never_sent_as_text(self):
        sent = self.store.message_send("david", "body of something else", key="odd")
        row = self.store._find("messages", sent["id"])
        row["kind"] = "voice"
        with self.store._tx():
            self.store._save("messages", row, "test.kind")
        client = FakeClient()
        self.run_outbox(client)
        self.assertEqual(client.calls, [])
        st = self.channel_state(sent["id"])
        self.assertEqual(st["state"], "failed")
        self.assertIn("kind voice not supported", self.state.get_delivery(sent["id"])["error"])

    def test_d8_without_credential_local_journal_only(self):
        self.put("a.png", png())
        sent = self.send("a.png")
        client = FakeClient()
        OutboxDelivery(self.state, "david", client).process_outbox(self.store)
        self.assertEqual(client.calls[0][0], "photo")
        self.assertEqual(self.state.get_delivery(sent["id"])["status"], "accepted")


class WireTests(unittest.TestCase):
    def setUp(self):
        self.srv = FakeTelegramServer()
        self.srv.start()
        self.client = TelegramClient("SECRET123:token", api_base=self.srv.api_base)

    def tearDown(self):
        self.srv.stop()

    def test_m1_multipart_body(self):
        data = png() + b"\r\n--synthetics-not-the-boundary\r\n"
        self.srv.enqueue("sendPhoto", {"ok": True, "result": {"message_id": 7}})
        result = self.client.send_photo(42, data, 'calc "1".png', caption="Calculator: 42 ✓",
                                        reply_markup={"keyboard": [[{"text": "A"}]]})
        self.assertEqual(result["message_id"], 7)
        body = self.srv.get_requests("sendPhoto")[0]["body"]
        self.assertIn(b'name="chat_id"\r\n\r\n42\r\n', body)
        self.assertIn('name="caption"\r\n\r\nCalculator: 42 ✓\r\n'.encode("utf-8"), body)
        self.assertIn(b'name="reply_markup"\r\n\r\n{"keyboard": [[{"text": "A"}]]}\r\n', body)
        self.assertIn(b'name="photo"; filename="calc1.png"\r\nContent-Type: image/png\r\n\r\n' + data + b"\r\n", body)
        boundary = body.split(b"\r\n", 1)[0]
        self.assertTrue(body.endswith(boundary + b"--\r\n"))
        self.assertEqual(body.count(boundary), 5)

    def test_m2_jpeg_type_and_no_caption(self):
        self.srv.enqueue("sendPhoto", {"ok": True, "result": {"message_id": 8}})
        self.client.send_photo(42, jpeg(), "a.jpg")
        body = self.srv.get_requests("sendPhoto")[0]["body"]
        self.assertIn(b"Content-Type: image/jpeg", body)
        self.assertNotIn(b'name="caption"', body)

    def test_m3_errors_keep_the_token_out(self):
        self.srv.enqueue("sendPhoto", {"ok": False, "error_code": 400,
                                       "description": "Bad Request: wrong file SECRET123:token"})
        with self.assertRaises(TelegramAPIError) as ctx:
            self.client.send_photo(42, png(), "a.png")
        self.assertNotIn("SECRET123", str(ctx.exception))
        self.assertEqual(ctx.exception.error_code, 400)
        dead = TelegramClient("SECRET123:token", api_base="http://127.0.0.1:1")
        with self.assertRaises(TelegramNetworkError) as ctx:
            dead.send_photo(42, png(), "a.png")
        self.assertNotIn("SECRET123", str(ctx.exception))

    def test_m4_text_calls_stay_urlencoded(self):
        self.srv.enqueue("sendMessage", {"ok": True, "result": {"message_id": 9}})
        self.client.send_message(42, "hi there")
        self.assertEqual(self.srv.get_requests("sendMessage")[0]["body"], b"chat_id=42&text=hi+there")


class HomesAdapterImageTests(unittest.TestCase):
    """Through the real channel contract (subprocess), as tests/test_i100_p2_adapter.py does."""

    def setUp(self):
        self.old_umask = os.umask(0o022)
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        self.store = Store(root / "synthetics")
        self.store.initialize("Codex", "manager")
        self.store.channel_register("telegram", Store.credential_hash(KEY), ["telegram:"], "test", routes=["david"])
        capture.write_humans(root / "synthetics", {"default_human": "david", "senders": ["david"]})
        self.store.workspace.mkdir(parents=True, exist_ok=True)
        keyfile = root / "telegram.key"
        keyfile.write_bytes(KEY)
        os.chmod(keyfile, 0o600)
        (root / "token").write_text("t")
        config = dict(version=2, token_file="token", credential_file="telegram.key", state_file="state.json",
                      lock_file="tg.lock", homes=[
                          dict(key="synthetics", home="synthetics", employee_id=self.store.identity()["id"],
                               colleague_id="david", label="🟦 Codex · Synthetics", button="Synthetics · Codex",
                               thread=None, primary=True)])
        (root / "telegram.json").write_text(json.dumps(config))
        self.sleep = th.time.sleep
        th.time.sleep = lambda s: None

    def tearDown(self):
        th.time.sleep = self.sleep
        self.store.close()
        self.tmp.cleanup()
        os.umask(self.old_umask)

    def adapter(self, client):
        a = th.HomesAdapter(str(self.root / "telegram.json"), client=client)
        a.state.bot_id, a.state.bot_username = 99, "testbot"
        a.state.paired, a.state.bound_user_id, a.state.bound_chat_id = True, 42, 42
        a.state.save()
        a.start()
        a.markup = lambda: {"keyboard": "K"}   # stand-in for the chooser keyboard: checks which part carries it
        return a

    def send(self, data, body="Calculator shows 42", key="k1"):
        (self.store.workspace / "calc.png").write_bytes(data)
        return self.store.message_send("david", body, key=key, image="calc.png")

    def channel_state(self, message_id):
        return next(iter(self.store._find("messages", message_id)["channel_states"].values()))

    def test_h1_photo_captioned_with_header_and_keyboard(self):
        data = png()
        client = FakeClient()
        a = self.adapter(client)
        sent = self.send(data)
        self.assertEqual(a.process_outbox(), [sent["id"]])
        self.assertEqual(len(client.calls), 1)
        kind, chat, (got, name, caption), kw = client.calls[0]
        self.assertEqual((kind, chat, got, name), ("photo", 42, data, "calc.png"))
        self.assertEqual(caption, "🟦 Codex · Synthetics\nCalculator shows 42")
        self.assertEqual(kw["reply_markup"], {"keyboard": "K"})
        st = self.channel_state(sent["id"])
        self.assertEqual(st["state"], "delivered")
        self.assertRegex(st["receipt"], r"^telegram:42:1001;header:[0-9a-f]{8}$")
        entry = a.route_map["1001"]
        self.assertEqual((entry["message"], entry["part"], entry["parts"]), (sent["id"], 0, 1))

    def test_h2_long_text_header_caption_then_parts(self):
        client = FakeClient()
        a = self.adapter(client)
        sent = self.send(png(), body="w " * 600)
        a.process_outbox()
        self.assertEqual([c[0] for c in client.calls], ["photo", "text"])
        self.assertEqual(client.calls[0][2][2], "🟦 Codex · Synthetics")
        self.assertIsNone(client.calls[0][3]["reply_markup"])
        self.assertEqual(client.calls[1][3].get("reply_markup"), {"keyboard": "K"})
        self.assertTrue(client.calls[1][2].startswith("🟦 Codex · Synthetics\n"))
        self.assertEqual(len([v for v in a.route_map.values() if v.get("message") == sent["id"]]), 2)

    def test_h3_tampered_or_rejected_is_failed(self):
        client = FakeClient()
        a = self.adapter(client)
        sent = self.send(png())
        imagefile.snapshot_path(self.root / "synthetics", sent["image"]).write_bytes(png(5, 5))
        a.process_outbox()
        self.assertEqual(client.calls, [])
        self.assertEqual(self.channel_state(sent["id"])["state"], "failed")
        other = self.send(png(30, 30), key="k2")
        client.outcomes.append(TelegramAPIError("Bad Request", error_code=400))
        a.process_outbox()
        self.assertEqual(client.calls, [])
        self.assertEqual(self.channel_state(other["id"])["state"], "failed")

    def test_h4_unknown_kind_still_failed(self):
        client = FakeClient()
        a = self.adapter(client)
        sent = self.store.message_send("david", "x", key="odd")
        row = self.store._find("messages", sent["id"])
        row["kind"] = "voice"
        with self.store._tx():
            self.store._save("messages", row, "test.kind")
        a.process_outbox()
        self.assertEqual(client.calls, [])
        self.assertEqual(self.channel_state(sent["id"])["state"], "failed")


class ToolSchemaTests(unittest.TestCase):
    def test_x1_message_send_offers_image_and_question_ask_does_not(self):
        from synthetics import mcp
        tools = {t["name"]: t for t in mcp.TOOLS}
        self.assertIn("image", tools["message_send"]["inputSchema"]["properties"])
        self.assertNotIn("image", tools["question_ask"]["inputSchema"]["properties"])


if __name__ == "__main__":
    unittest.main()
