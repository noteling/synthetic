import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from synthetics.pennantrelay import Relay, RelayError


class RelayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "token"
        self.path.write_text("rly_pennant-hub_dummy\n")
        self.path.chmod(0o600)
        self.server = "https://relay.example:8443"
        fake = patch("synthetics.pennantrelay.HTTPSConnection")
        self.open = fake.start()
        self.addCleanup(fake.stop)
        self.conn = self.open.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.length = 0
        self.response.read.return_value = b'{"items":[]}'
        self.relay = Relay(self.server, self.path, "hub")

    def test_roles(self):
        for role in ("hub", "employee"):
            if role == "employee":
                self.path.write_text("rly_pennant_dummy")
            relay = Relay(self.server, self.path, role)
            self.assertEqual(relay({"op":"poll"}), {"items":[]})
            self.open.assert_called_with("relay.example", 8443, timeout=15)
            method, path, data, headers = self.conn.request.call_args.args
            self.assertEqual((method, path), ("POST", "/v1/pennant/" + role))
            self.assertEqual(json.loads(data), {"op":"poll"})
            self.assertEqual(headers["Authorization"], "Bearer " + self.path.read_text().strip())
            self.assertNotIn("dummy", repr(relay))

    def test_config(self):
        for server in ("http://localhost", "https://a/b", "https://a?x", "https://user@a", "https://a:0"):
            with self.assertRaises(RelayError):
                Relay(server, self.path, "hub")
        with self.assertRaises(RelayError):
            Relay(self.server, self.path, "employee")
        self.path.chmod(0o640)
        with self.assertRaises(RelayError):
            Relay(self.server, self.path, "hub")

    def test_no_redirect_or_retry(self):
        for code in (307, 401, 409, 429, 503):
            self.response.status = code
            self.response.getheader.return_value = "30"
            with self.assertRaises(RelayError) as err:
                self.relay({"op":"claim"})
            self.assertEqual(err.exception.status, code)
            if code in (429, 503):
                self.assertEqual(err.exception.delay, 30)
        self.assertEqual(self.conn.request.call_count, 5)
        self.assertEqual(self.conn.close.call_count, 5)

    def test_bounds(self):
        with self.assertRaises(RelayError) as err:
            self.relay({"op":"put", "body":"é"*33000})
        self.assertEqual(err.exception.status, 413)
        self.open.assert_not_called()
        for raw in (b'{"permit":false,"permit":true}', b'[]', b'{"items":[{}]}',
                    b'{"items":[]}' + b' '*2000000):
            self.response.read.return_value = raw
            with self.assertRaises(RelayError):
                self.relay({"op":"poll"})
            self.assertTrue(self.response.read.call_args.args)

    def test_timeout_redacted(self):
        self.conn.request.side_effect = TimeoutError("dummy")
        with self.assertRaises(RelayError) as err:
            self.relay({"op":"poll"})
        self.assertNotIn("dummy", str(err.exception))
        self.conn.close.assert_called_once()

    def test_only_complete_unique_boolean_permit(self):
        for raw in (b'{"permit":false,"permit":true}', b'{"permit":1}', b'{"permit":false}'):
            self.response.read.return_value = raw
            with self.assertRaises(RelayError):
                self.relay({"op":"claim"})
        self.response.read.return_value = b'{"permit":true}'
        self.response.length = 1
        with self.assertRaises(RelayError):
            self.relay({"op":"claim"})
        self.response.length = 0
        self.assertIs(self.relay({"op":"claim"})["permit"], True)
