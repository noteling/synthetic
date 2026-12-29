import json
import shutil
from unittest import mock

from synthetics import answer_desk, sharedstatus
from synthetics.capture import write_humans
from tests.test_i25_answer_desk import DeskBase


class ChatHTTP(DeskBase):
    def test_timeline_older_engine(self):
        result = dict(employee=self.employee, human="david", messages={}, threads=[])
        with mock.patch.object(answer_desk, "contract", return_value=result):
            self.get(self.path[:-7] + "timeline", 503)

    def test_timeline_receipt_and_scope(self):
        path = self.path[:-7] + "timeline"
        data = self.enable()
        result = self.post(dict(data, **self.get(self.send)))
        row, = self.get(path)["rows"]
        self.assertEqual((row["id"], row["request_id"]), (result["id"], data["request_id"]))
        self.assertEqual(self.get(self.path + "/" + result["thread"])["rows"], [row])
        self.get(path + "/extra", 404)
        self.policy.unlink()
        self.get(path, 404)

    def test_timeline_pages(self):
        from synthetics.store import Store
        path = self.path[:-7] + "timeline"
        with Store(self.home) as store:
            for n in range(101):
                store.message_send("david", str(n), key=str(n), thread=str(n % 2))
            store.message_send("other", "private", key="hidden")
        page = self.get(path)
        self.assertEqual([r["text"] for r in page["rows"]], list(map(str, range(100, 0, -1))))
        query = "?older=" + page["older"]
        self.get(self.path + query, 404)
        with Store(self.home) as store:
            store.message_send("david", "later", key="later")
        self.assertEqual([r["text"] for r in self.get(path + query)["rows"]], ["0"])
        self.policy.unlink()
        self.get(path + query, 404)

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
        self.assertEqual(code, status)
        self.assertEqual(headers["Cache-Control"], "no-store")
        return json.loads(raw)

    def test_empty_enabled_then_revoked(self):
        self.assertEqual(self.request("GET", self.index)[0], 401)
        row, = self.get(self.index)["rows"]
        self.assertEqual(row, dict(id=self.employee, name="Rowan", route="unavailable", processing=None, latest_reply_id=None))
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

    def test_two_homes_of_one_employee(self):
        """A moved home beside its new copy is fine. Two that may both be in use are refused, readable or not."""
        copy = self.root / "copy"
        shutil.copytree(self.home, copy)
        history = dict(employee=self.employee, human="david", name="Rowan", route="unavailable")
        for code, status in ((None, 503), ("no_response", 503), ("sealed", 200), ("not_routed", 200)):
            for broken in (self.home, copy):
                def call(home, *args, **more):
                    return dict(error=dict(code=code)) if code and home == broken else history
                with self.subTest(code=code, broken=broken.name), \
                        mock.patch.object(answer_desk, "contract", side_effect=call):
                    rows = self.get(self.index, status).get("rows")
                    self.assertEqual(rows and [(row["id"], row.get("unavailable")) for row in rows],
                                     rows and [(self.employee, None)])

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

    def enable(self):
        self.send = self.path[:-7] + "send"
        policy = json.loads(self.policy.read_text())
        self.policy.write_text(json.dumps(dict(policy, compose=True, connectors={"lookout-desk": "Desk"})))
        return dict(thread=None, text=" hi\n", request_id="d5467782-925c-4fd0-80c4-b8d1d36a7ba9")

    def post(self, fields, status=200, **headers):
        code, _, raw = self.request("POST", self.send, raw=json.dumps(fields).encode(), cookie=self.cookie,
                                    headers={"Content-Type": "application/json", **headers})
        self.assertEqual(code, status)
        return json.loads(raw)

    def test_latest_visible_employee_reply(self):
        from synthetics.store import Store
        data = self.enable()
        with Store(self.home) as store:
            store.message_send("david", "older", key="older", thread="a")
            store.message_send("david", "newer", key="newer", thread="b")
            store.message_send("other", "private", key="hidden", thread="b")
        self.post(dict(data, **self.get(self.send)))
        _, latest, older = self.get(self.path[:-7] + "timeline")["rows"]
        self.assertEqual(latest["text"], "newer")
        row, = self.get(self.index)["rows"]
        self.assertEqual(row.get("latest_reply_id"), latest["id"])

    def test_processing_receipt(self):
        data = self.enable()
        result = self.post(dict(data, **self.get(self.send)))
        row, = self.get(self.index)["rows"]
        self.assertEqual(row.get("processing"), dict(state="queued", started_at=None, message_id=result["id"]))

    def test_send_real(self):
        data = self.enable()
        result = self.post(dict(data, **self.get(self.send)))
        self.assertEqual(set(result), {"thread", "receipt", "id"})
        self.assertEqual(result["receipt"], "accepted")
        row, = self.get(self.path + "/" + result["thread"])["rows"]
        self.assertEqual((row["text"], row["request_id"], row["id"]),
                         (data["text"], data["request_id"], result["id"]))
        self.assertEqual(self.post(dict(data, **self.get(self.send))), result)
        self.post(dict(data, text="changed", **self.get(self.send)), 409)
        self.post(dict(data, text="", **self.get(self.send)), 400)
        self.post(dict(data, thread="wrong", **self.get(self.send)), 404)

    def test_send_scope(self):
        policy = self.policy.read_text()
        data = self.enable()
        auth = self.get(self.send)
        fields = dict(data, **auth)
        self.get(self.send + "?older=x", 404)
        self.post(fields, 403, Origin=None)
        self.post(dict(fields, extra=True), 400)
        self.post(dict(fields, token="bad"), 403)
        self.post(dict(fields, thread=[]), 400)
        _, self.cookie = self.paired()
        self.post(fields, 403)
        fields.update(self.get(self.send))
        self.policy.write_text(policy)
        self.get(self.send, 403)
        self.post(fields, 403)
        self.policy.unlink()
        self.get(self.send, 404)
        self.post(fields, 404)

    def test_send_contract(self):
        data = self.enable()
        scope = dict(employee=self.employee, human="david", compose=True)
        with mock.patch.object(answer_desk, "contract", return_value=dict(scope, compose="true")) as call:
            self.get(self.send, 403)
            call.return_value = scope
            fields = dict(data, **self.get(self.send))
            other = self.send.replace(self.employee, "other")
            self.post(dict(fields, token=answer_desk.csrf(self.cookie, other, fields["nonce"])), 403)
            call.reset_mock()
            self.post(dict(fields, extra="bad"), 400)
            self.post(dict(fields, thread=[]), 400)
            self.post(dict(fields, text=True), 400)
            call.assert_not_called()
            accepted = dict(thread="a"*64, id="b"*64, receipt="accepted")
            for invalid in (dict(accepted, thread=["private"]), dict(accepted, id="private"),
                            dict(accepted, receipt="queued"), dict(error=dict(code="timeout"))):
                with self.subTest(invalid=invalid):
                    call.side_effect = [scope, invalid]
                    self.assertNotIn("private", str(self.post(fields, 503)))

    def test_duplicate_employee(self):
        result = dict(employee=self.employee, human="david", compose=True, threads=[])
        self.enable()
        with mock.patch.object(answer_desk.Scope, "homes", return_value=[self.home]*2), \
                mock.patch.object(answer_desk, "contract", return_value=result):
            self.get(self.send, 503)
            self.get(self.path, 503)

    def test_logout_during_history_check(self):
        data = self.enable()
        for action in ("threads", "authorize", "send"):
            with self.subTest(action=action):
                _, self.cookie = self.paired()
                fields = dict(data, **self.get(self.send))
                real = answer_desk.contract

                def revoke(*args, **kwargs):
                    history = real(*args, **kwargs)
                    answer_desk.logout_all(self.root)
                    return history

                with mock.patch.object(answer_desk, "contract", side_effect=revoke) as call:
                    if action == "send":
                        self.post(fields, 401)
                    else:
                        self.get(self.path if action == "threads" else self.send, 401)
                    self.assertEqual(call.call_count, 1)  # no write after logout

    def test_display_real(self):
        from synthetics.store import Store

        data = self.enable()
        send_auth = self.get(self.send)
        result = self.post(dict(data, **send_auth))
        with Store(self.home) as store:
            root, = [e for e in store.event_pending() if e.get("desk_request")]
            store.message_send("david", "reply", key="r", thread=root["thread"])
        path = self.path + "/" + result["thread"]
        row = self.get(path)["rows"][0]
        self.send = self.path[:-7] + "display"
        auth = self.get(self.send)
        fields = dict(auth, id=row["id"])
        self.post(dict(fields, **send_auth), 403)
        self.post(dict(fields, extra=True), 400)
        self.post(dict(fields, id=result["id"]), 404)
        self.assertTrue(self.get(path)["rows"][0].get("display_ack"))
        for _ in range(2):
            self.assertEqual(self.post(fields), dict(id=row["id"], receipt="delivered"))
        self.assertEqual(self.get(path)["rows"][0]["receipt"], "delivered")

    def test_no_legacy_typing(self):
        self.enable()
        self.get(self.index + "/" + self.employee + "/typing", 404)
