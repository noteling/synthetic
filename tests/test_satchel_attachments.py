"""Satchel and <home>/attachments/ (image-send S1; Codex review F1, 12-07): the first image an employee sends creates
attachments/<sha256>.<ext>, so Satchel must know the folder or every later extract of that home refuses
(unknown_home_file). It is excluded with its reason, not archived: the snapshots are workspace-derived and may be
private, the sent bytes are already with the recipient, and a moved home must not resend them. An image still
queued when the home moves fails visibly at send (load refuses a missing snapshot). Synthetic fixtures only."""

import hashlib
from pathlib import Path
import tarfile
import unittest

from synthetics import imagefile
from tests.test_satchel_p1 import Fixture, satchel, tag

REASON = ("outbound image snapshots; the sent bytes are with the recipient; an image still queued at move fails "
          "visibly (load_path)")


class AttachmentsExcluded(Fixture):
    def setUp(self):
        super().setUp()
        # A PNG signature plus a unique marker; Satchel never opens it, so it needn't be a whole image.
        self.marker = ("attach-" + tag(8)).encode("utf-8")
        self.data = b"\x89PNG\r\n\x1a\n" + self.marker
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.info = {"sha256": self.sha, "type": "png", "size": len(self.data)}
        folder = self.home / imagefile.ATTACHMENTS_DIR
        folder.mkdir(mode=0o700)
        self.path = folder / ("%s.png" % self.sha)
        self.path.write_bytes(self.data)
        self.path.chmod(0o600)

    def recreate(self, archive):
        into = Path(self.temporary.name) / "new"
        satchel.recreate(archive, into, source_lost=True, attest="test: source lost", temp_base=self.tmpbase)
        return into

    def test_folder_name_is_the_one_imagefile_writes(self):
        self.assertEqual(imagefile.ATTACHMENTS_DIR, "attachments")
        self.assertEqual(imagefile.snapshot_path(self.home, self.info), self.path)

    def test_reason_text(self):
        self.assertEqual(satchel.EXCLUDED_DIRS.get("attachments"), REASON)

    def test_inventory_lists_it_excluded(self):
        included, excluded = satchel.inventory(self.home)
        self.assertNotIn("attachments/", included)
        self.assertEqual(excluded.get("attachments/"), REASON)

    def test_home_with_an_image_exports_and_lists_it_excluded(self):
        result = self.extract()
        self.assertIn("attachments/", result["excluded"])
        with tarfile.open(result["archive"]) as tar:
            names = tar.getnames()
            blobs = b"".join(tar.extractfile(m).read() for m in tar.getmembers() if m.isfile())
        self.assertFalse([n for n in names if "attachments" in n or self.sha in n], names)
        self.assertNotIn(self.marker, blobs)
        report = satchel.verify(result["archive"], temp_base=self.tmpbase)
        self.assertTrue(report["ok"], report["problems"])

    def test_restore_does_not_bring_it_back_and_a_queued_image_fails_visibly(self):
        result = self.extract()
        into = self.recreate(result["archive"])
        self.assertTrue((into / "state.sqlite3").exists())
        self.assertFalse((into / "attachments").exists())
        self.assertTrue(self.path.exists(), "extract must leave the source home's snapshot alone")
        with self.assertRaises(imagefile.ImageError):
            imagefile.load(into, self.info)
        self.assertEqual(imagefile.load(self.home, self.info), self.data)


if __name__ == "__main__":
    unittest.main()
