"""Satchel and countersign.json (#181 s3 left it off Satchel's lists; Codex ruling (a), 12-07): the owner-written
standing grants file is excluded with its reason. A home holding it exports and verifies, the manifest names it as
excluded, no archive member carries its content, and recreating the home (restore or move) does not bring it back:
the owner re-issues standing permissions on the new host. Synthetic fixtures only."""

import json
from pathlib import Path
import tarfile
import unittest

from synthetics import countersign
from tests.test_satchel_p1 import Fixture, satchel, tag

REASON = "owner-written standing grants; the owner re-issues them on the new host"


class CountersignExcluded(Fixture):
    def setUp(self):
        super().setUp()
        self.marker = "grant-" + tag(6)
        self.path = self.home / countersign.GRANTS_FILE
        self.path.write_text(json.dumps({"grants": [{"id": self.marker}]}, indent=2) + "\n")
        self.path.chmod(0o600)

    def recreate(self, archive):
        into = Path(self.temporary.name) / "new"
        satchel.recreate(archive, into, source_lost=True, attest="test: source lost", temp_base=self.tmpbase)
        return into

    def test_file_name_is_the_one_countersign_writes(self):
        self.assertEqual(countersign.GRANTS_FILE, "countersign.json")

    def test_reason_text(self):
        self.assertEqual(satchel.EXCLUDED_FILES.get("countersign.json"), REASON)
        self.assertNotIn("countersign.json", satchel.CONFIG_JSON)

    def test_home_with_grants_exports_and_lists_it_excluded(self):
        result = self.extract()
        self.assertIn("countersign.json", result["excluded"])
        with tarfile.open(result["archive"]) as tar:
            names = tar.getnames()
            manifest = json.loads(tar.extractfile("manifest.json").read())
            blobs = b"".join(tar.extractfile(m).read() for m in tar.getmembers() if m.isfile())
        self.assertEqual(manifest["excluded"].get("countersign.json"), REASON)
        self.assertFalse([n for n in names if "countersign" in n], names)
        self.assertNotIn(self.marker.encode("utf-8"), blobs)
        report = satchel.verify(result["archive"], temp_base=self.tmpbase)
        self.assertTrue(report["ok"], report["problems"])

    def test_restore_does_not_recreate_it(self):
        result = self.extract()
        into = self.recreate(result["archive"])
        self.assertTrue((into / "state.sqlite3").exists())
        self.assertFalse((into / "countersign.json").exists())
        self.assertEqual(countersign.read_grants(into), ([], None))
        self.assertTrue(self.path.exists(), "extract must leave the source home's file alone")

    def test_inventory_lists_it_excluded(self):
        included, excluded = satchel.inventory(self.home)
        self.assertNotIn("countersign.json", included)
        self.assertEqual(excluded.get("countersign.json"), REASON)


if __name__ == "__main__":
    unittest.main()
