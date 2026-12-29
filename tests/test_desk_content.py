import base64
import sys
import unittest

from synthetics import desk_stage
from tests import test_desk_stage as fixture

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC")
JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAASABIAAD/4QBMRXhpZgAATU0AKgAAAAgAAYdpAAQAAAABAAAAGgAAAAAAA6ABAAMAAAABAAEAAKAC"
    "AAQAAAABAAAAAaADAAQAAAABAAAAAQAAAAD/7QA4UGhvdG9zaG9wIDMuMAA4QklNBAQAAAAAAAA4QklNBCUAAAAAABDUHYzZ"
    "jwCyBOmACZjs+EJ+/8AAEQgAAQABAwEiAAIRAQMRAf/EAB8AAAEFAQEBAQEBAAAAAAAAAAABAgMEBQYHCAkKC//EALUQAAIB"
    "AwMCBAMFBQQEAAABfQECAwAEEQUSITFBBhNRYQcicRQygZGhCCNCscEVUtHwJDNicoIJChYXGBkaJSYnKCkqNDU2Nzg5OkNE"
    "RUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6g4SFhoeIiYqSk5SVlpeYmZqio6Slpqeoqaqys7S1tre4ubrCw8TFxsfI"
    "ycrS09TV1tfY2drh4uPk5ebn6Onq8fLz9PX29/j5+v/EAB8BAAMBAQEBAQEBAQEAAAAAAAABAgMEBQYHCAkKC//EALURAAIB"
    "AgQEAwQHBQQEAAECdwABAgMRBAUhMQYSQVEHYXETIjKBCBRCkaGxwQkjM1LwFWJy0QoWJDThJfEXGBkaJicoKSo1Njc4OTpD"
    "REVGR0hJSlNUVVZXWFlaY2RlZmdoaWpzdHV2d3h5eoKDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXG"
    "x8jJytLT1NXW19jZ2uLj5OXm5+jp6vLz9PX29/j5+v/bAEMAAgICAgICAwICAwUDAwMFBgUFBQUGCAYGBgYGCAoICAgICAgK"
    "CgoKCgoKCgwMDAwMDA4ODg4ODw8PDw8PDw8PD//bAEMBAgICBAQEBwQEBxALCQsQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQ"
    "EBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEP/dAAQAAf/aAAwDAQACEQMRAD8A/n/ooooA/9k="
)


class Content(unittest.TestCase):
    setUp = fixture.Staging.setUp
    save = fixture.Staging.save
    check = fixture.Staging.check

    def reject(self, **changes):
        with self.assertRaises(ValueError):
            self.save(uid=str(changes), **changes)
        self.assertEqual(desk_stage.used(self.s), 0)
        self.assertFalse(self.folder.exists())

    def test_names(self):
        for name in ("", " ", ".", "..", "x/y", "x\\y", "x:y", "x\n", "x\u202e", "é"*81):
            with self.subTest(name=name):
                self.reject(name=name)

    def test_text(self):
        for bad in (b"\xff", b"a\0", b"\x7f", b"\x1b", b"\xc2\x80", "a\u202e".encode()):
            with self.subTest(data=bad):
                self.reject(data=bad)
        for mime in ("text/plain", "text/markdown", "text/csv"):
            self.save(data="é\t\r\n".encode(), name="é"*80, mime=mime, uid=mime)

    def test_types(self):
        for mime in ("text/html", "image/svg+xml", "application/octet-stream; charset=utf-8"):
            with self.subTest(mime=mime):
                self.reject(mime=mime)

        mime = "application/octet-stream"
        self.reject(name="../escape", mime=mime)
        self.assertTrue(self.save(name="unknown.xyz", mime=mime, data=b"\xff\0"))

    def test_pdf(self):
        for bad in (b"%%EOF", b"%PDF-1.4", b"%PDF-1.4\n%%EOF!"):
            with self.subTest(data=bad):
                self.reject(data=bad, mime="application/pdf")
        self.save(data=b"%PDF-1.4\nopaque\n%%EOF\n", mime="application/pdf")

    def test_images(self):
        for mime, data in (("image/jpeg", PNG), ("image/png", JPEG),
                           ("image/png", PNG[:33]+PNG[-12:]), ("image/jpeg", JPEG[:16]),
                           ("image/png", PNG[:16]+bytes.fromhex("00000015")+PNG[20:])):
            with self.subTest(mime=mime, size=len(data)):
                self.reject(mime=mime, data=data)

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS ImageIO")
    def test_decode(self):
        self.save(mime="image/png", data=PNG)
        self.save(mime="image/jpeg", data=JPEG, uid="second")
