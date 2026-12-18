import json
from unittest import mock

from synthetics import answer_desk, sharedstatus
from synthetics.capture import write_humans
from tests.test_i25_answer_desk import DeskBase


class ChatHTTP(DeskBase):
    index = "/api/v1/chat/employees"

    def setUp(self):
        super().setUp()
        self.employee = sharedstatus.read(self.home)["employee"]
        self.path = "/api/v1/chat/" + self.employee + "/threads"
        self.policy = self.home / "desk-chat.json"
        self.policy.write_text(json.dumps(dict(reader="lookout-desk", human="david",
                                               employee=self.employee, connectors={})))
        _, self.cookie = self.paired()

    def get(self, path, status=200):
        code, headers, raw = self.request("GET", path, cookie=self.cookie)
        self.assertEqual(code, status, raw)
        self.assertEqual(headers["Cache-Control"], "no-store")
        return json.loads(raw)

    def test_empty_enabled_then_revoked(self):
        self.assertEqual(self.request("GET", self.index)[0], 401)
        row, = self.get(self.index)["rows"]
        self.assertEqual(row, dict(id=self.employee, name="Rowan", route="unavailable"))
        self.assertEqual(self.get(self.path), dict(rows=[], path=self.path, older=None, cursor=None))
        self.policy.unlink()
        self.assertEqual(self.get(self.index)["rows"], [])
        self.get(self.path, 404)

    def test_recheck_channel_and_owner(self):
        with mock.patch.object(answer_desk, "contract") as call:
            call.return_value = dict(error=dict(code="no_response", message="PRIVATE"))
            self.assertNotIn("PRIVATE", str(self.get(self.path, 503)))
            call.return_value = dict(error=dict(code="not_routed"))
            self.assertEqual(self.get(self.index)["rows"], [])
            call.return_value = dict(employee=self.employee, human="other", threads=[])
            self.get(self.path, 404)
            call.return_value = dict(employee="other", human="david", threads=[])
            self.get(self.path, 404)
            write_humans(self.home, dict(default_human="other", senders=["other"]))
            call.reset_mock()
            self.assertEqual(self.get(self.index)["rows"], [])
            call.assert_not_called()

    def test_pages(self):
        rows = [dict(id=str(n)) for n in range(101)]
        path = self.path + "/abc"
        result = dict(employee=self.employee, human="david", messages={"abc": rows},
                      threads=[dict(id="abc")])
        with mock.patch.object(answer_desk, "contract", return_value=result) as call:
            first = self.get(path)
            call.assert_called_once_with(self.home, self.key, "chat-history", "--human", "david")
            self.assertEqual(first["rows"], rows[:100])
            query = "?older=" + first["older"]
            self.get(self.path + query, 404)
            self.get(path + "?older=", 404)
            self.get(path + "?older=a&older=b", 404)
            self.assertEqual(self.get(path + query)["rows"], rows[100:])
            rows.pop()
            self.get(path + query, 409)
            _, self.cookie = self.paired()
            self.get(path + query, 404)
            self.get(self.path + "/wrong", 404)

    def test_json_lines_are_delimited_only_by_lf(self):
        from synthetics.store import Store

        text = "one\u2028two\u0085three\u2029four"
        with Store(self.home) as store:
            store.message_send("david", text, key="unicode")
        thread, = self.get(self.path)["rows"]
        row, = self.get(self.path + "/" + thread["id"])["rows"]
        self.assertEqual(row["text"], text)
