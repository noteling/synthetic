import json
import unittest
from unittest.mock import patch

from synthetics import group_paging as paging
from tests.test_group_gate import GateFixture


class Lease(GateFixture, unittest.TestCase):
    def test_only_private_original_lease_and_matching_token(self):
        home = self.root / "1"
        run = "run-" + "a" * 32
        path = home / "runs" / (".group-" + run)
        with patch.object(paging.group_turns, "window", return_value={"rows": []}) as window:
            with paging.serving(home, run):
                data = path.read_text()
                address, token = json.loads(data)
                path.write_text(json.dumps([address, token + "x"]))
                with self.assertRaises(ValueError):
                    paging.read(home, run, 2)
                path.write_text(data)
                path.chmod(0o644)
                with self.assertRaises(ValueError):
                    paging.read(home, run, 2)
                path.chmod(0o600)
                other = path.with_suffix(".moved")
                path.rename(other)
                path.symlink_to(other)
                with self.assertRaises(ValueError):
                    paging.read(home, run, 2)
                path.unlink()
                other.rename(path)
                window.assert_not_called()
                self.assertEqual(paging.read(home, run, 2), {"rows": []})
                window.assert_called_once()
            self.assertFalse(path.exists())
