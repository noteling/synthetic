"""Synthetic fixtures per https://core.telegram.org/bots/api (Message, PhotoSize,
Document, File, getFile); never use a real token or contact Telegram."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics import imagefile
from synthetics.telegram import TelegramClient, UpdateProcessor
from tests.test_telegram import MockStore, _paired_state, _msg_update

PNG = imagefile.PNG_MAGIC + b'\0\0\0\rIHDR' + b'\0\0\0\x01' * 2
JPEG = bytes.fromhex("ffd8 ffc0 000b 08 0001 0001 01011100 ffd9")
PHOTO = [dict(file_id="big", file_unique_id="a", width=1280, height=960),
         dict(file_id="small", file_unique_id="b", width=90, height=67)]
DOC = dict(file_id="big", file_unique_id="a", mime_type="image/png", file_name="../../secret")
TOKEN = "123:secret"


class Receive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = MockStore()
        self.store.workspace = Path(tmp.name)
        self.folder = self.store.workspace / "inbox-media"
        state = _paired_state(tmp.name, user_id=42, chat_id=42, bot_id=99)
        self.processor = UpdateProcessor(state, "david", client=TelegramClient(TOKEN))
        p = patch("urllib.request.build_opener")
        self.opener = p.start()
        self.addCleanup(p.stop)
        self.request = self.opener.return_value.open

    def serve(self, data=PNG, **fields):
        result = dict(file_id="big", file_unique_id="a", file_path="photos/file_12.jpg")
        result.update(fields)
        self.request.side_effect = [io.BytesIO(json.dumps(dict(ok=True, result=result)).encode()),
                                    io.BytesIO(data)]

    def send(self, kind="photo", item=PHOTO, user=42):
        update = _msg_update(12, None, user_id=user, attachment=(kind, item))
        update["message"]["caption"] = "for q: inspect"
        self.processor.process(update, self.store)
        if self.store.fed:
            return self.store.fed[-1]["body"]

    def test_photo(self):
        self.serve(JPEG)
        body = self.send()
        path, = self.folder.iterdir()
        self.assertIn(str(path), body)
        self.assertIn("for q: inspect", body)
        self.assertEqual(path.read_bytes(), JPEG)
        self.assertEqual(path.suffix, ".jpg")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        meta, download = self.request.call_args_list
        self.assertEqual(meta.args[0], f"https://api.telegram.org/bot{TOKEN}/getFile?file_id=big")
        self.assertEqual(download.args[0], f"https://api.telegram.org/file/bot{TOKEN}/photos/file_12.jpg")
        self.assertTrue(all(c.kwargs["timeout"] for c in (meta, download)))
        self.assertIsNone(self.opener.call_args.args[0].redirect_request(None, None, 302, "", {}, ""))
        self.serve(JPEG)
        self.assertEqual(self.send(), body)
        self.assertEqual(list(self.folder.iterdir()), [path])

    def test_document_at_limit_and_header_suffix(self):
        self.serve(PNG.ljust(imagefile.MAX_BYTES, b"x"), file_path="documents/file_3.jpg")
        body = self.send("document", DOC)
        path, = self.folder.iterdir()
        self.assertEqual(path.suffix, ".png")
        self.assertIn(str(path), body)
        self.assertNotIn("secret", body)

    def test_no_fetch(self):
        self.send(user=43)
        self.assertFalse(self.store.fed)
        for mime in ("application/pdf", None):
            self.assertIn("Unsupported", self.send("document", dict(DOC, mime_type=mime)))
        self.failed(self.send("document", dict(DOC, file_size=imagefile.MAX_BYTES + 1)))
        self.request.assert_not_called()

    def failed(self, body):
        self.assertIn("unavailable", body)
        self.assertIn("for q: inspect", body)
        self.assertNotIn(TOKEN, body)

    def test_refusals(self):
        for fields in (dict(file_size=imagefile.MAX_BYTES+1), dict(file_path=None),
                       dict(file_path="../a"), dict(file_path="//example.org/path"),
                       dict(file_path="photos/%2e%2e/foo"), dict(file_path="photos/a?b")):
            self.request.reset_mock()
            self.serve(**fields)
            self.failed(self.send())
            self.assertEqual(self.request.call_count, 1)
        for data in (b"broken", PNG.ljust(imagefile.MAX_BYTES+1, b"x")):
            self.serve(data, file_size=1)
            self.failed(self.send())
        self.request.side_effect = [io.BytesIO(b'{"ok":false,"error_code":400}'), TimeoutError(TOKEN)]
        with patch("logging.Logger._log") as log:
            self.failed(self.send())
            self.failed(self.send())
        self.assertFalse(self.folder.exists())

        log.assert_not_called()

    def test_download_timeout_and_truncated_response(self):
        for bad in (TimeoutError(TOKEN), io.BytesIO(PNG)):
            if isinstance(bad, io.BytesIO):
                bad.headers = {"Content-Length": "1000"}
            self.request.side_effect = [io.BytesIO(b'{"ok":true,"result":{"file_path":"photos/a.jpg"}}'), bad]
            self.assertIsNone(self.processor.client.fetch_image("big"))

    def test_private_directory_required(self):
        self.folder.mkdir()
        self.folder.chmod(0o755)
        self.serve()
        self.failed(self.send())
        self.assertFalse(list(self.folder.iterdir()))

    def test_symlink(self):
        self.folder.symlink_to(self.store.workspace)
        self.serve()
        self.failed(self.send())
        self.assertFalse(list(self.store.workspace.glob("*.png")))
