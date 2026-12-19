import json
import subprocess
import sys
import unittest
from pathlib import Path

from tests import test_desk_contract as fixture


class Media(unittest.TestCase):
    setUp = fixture.EnrolledContract.setUp
    invoke = fixture.EnrolledContract.invoke
    session = "c"*64
    uid = "de4728a9-7937-4518-8015-be2350338255"

    def pipe(self, body=b"hello\r\n", **changes):
        request = dict(upload=self.uid, name="x", mime="text/plain")
        data = dict(self.args, action="stage", request=request, scope=self.session)
        data.update(changes)
        out = subprocess.run([sys.executable, "-m", "synthetics.desk_contract", "--media"],
                             env={"PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                             input=json.dumps(data).encode()+b"\n"+body, timeout=30, capture_output=True)
        self.assertEqual((out.returncode, out.stderr), (0, b""))
        header, _, payload = out.stdout.partition(b"\n")
        return json.loads(header), payload

    def test_flow(self):
        first, tail = self.pipe()
        self.assertIn("handle", first)
        self.assertEqual(tail, b"")
        request = dict(employee=self.employee, text="", thread=None,
                       request_id=self.uid, attachment_handle=first["handle"])
        self.assertEqual(self.invoke(action="send", scope=self.session, request=request)["receipt"], "accepted")
        rows, = self.invoke(scope=self.session)["messages"].values()
        info, = rows[0]["attachments"]
        self.assertEqual(self.pipe(b"", action="download", request=dict(handle=info["handle"])),
                         (dict(mime="text/plain"), b"hello\r\n"))

    def test_retry(self):
        self.assertIn("handle", self.pipe()[0])
        self.assertEqual(self.pipe(b"changed")[0]["error"]["code"], "upload_conflict")

    def test_type(self):
        self.assertEqual(self.pipe(b"\xff")[0]["error"]["code"], "unsupported")

    def test_denied(self):
        for change in [dict(scope=None), dict(pin="0"*64), dict(action="send"),
                       dict(request=dict(name="x", mime="text/plain", upload="bad"))]:
            with self.subTest(change=change):
                self.assertIn("error", self.pipe(**change)[0])
        self.assertTrue(self.invoke(action="stage", scope=self.session)["error"])
        self.assertTrue(self.invoke(action="send", request=dict(
            employee=self.employee, text="", thread=None, request_id=self.uid,
            attachment_handle="1"*64, attachment_session=self.session))["error"])

    def test_revocation(self):
        self.assertIn("handle", self.pipe()[0])
        path = self.home / "desk-chat.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), compose=False)))
        self.assertEqual(self.pipe()[0]["error"]["code"], "not_routed")

    def test_no_session_override(self):
        meta, _ = self.pipe()
        self.assertIn("handle", meta)
        request = dict(employee=self.employee, text="", thread=None,
                       request_id=self.uid, attachment_handle=meta["handle"], attachment_session=self.session)
        self.assertTrue(self.invoke(action="send", request=request)["error"])
        self.assertTrue(self.invoke(action="send", scope="d"*64, request=request)["error"])
        self.assertTrue(self.invoke(action="send", scope=self.session, request=request)["error"])
