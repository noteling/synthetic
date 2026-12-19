"""Only an exact, currently authorized chat home can anchor an open pin."""
import json
import shutil
from unittest import mock

from synthetics import answer_desk, sharedstatus
from synthetics.store import Store
from tests.test_i25_answer_desk import DeskBase


class OpenPins(DeskBase):
    def setUp(self):
        super().setUp()
        self.employee = sharedstatus.read(self.home)["employee"]
        self.policy = self.home / "desk-chat.json"
        self.policy.write_text(json.dumps(dict(reader="lookout-desk", human="david",
                                               employee=self.employee, connectors={})))
        _, self.cookie = self.paired()

    def inbox(self):
        code, _, raw = self.request("GET", "/api/v1/inbox", cookie=self.cookie)
        self.assertEqual(code, 200)
        return json.loads(raw)

    def test_empty_history_read_only_then_revoked(self):
        with Store(self.home) as store:
            store.question_ask("david", "[suggest] Maybe?", key="opt")
            sharedstatus.write(store)
        data = self.inbox()
        card, = data["needs_you"]
        self.assertEqual(card["ref"]["id"], self.question["id"])
        self.assertEqual(card["employee"], "Rowan")
        suggestion, = data["you_could"]
        self.assertNotIn("employee_id", suggestion)
        self.assertEqual(card.get("employee_id"), self.employee)
        self.policy.unlink()
        unlinked, = self.inbox()["needs_you"]
        self.assertEqual(unlinked, {k: v for k, v in card.items() if k != "employee_id"})

    def test_duplicate_then_only_exact_home(self):
        # Same employee, display name and question ID. Never take the first match.
        other = self.root / "second"
        shutil.copytree(self.home, other)
        def links():
            return {r["home"]: r.get("employee_id") for r in self.inbox()["needs_you"]}
        self.assertEqual(links(), {"rowan": None, "second": None})
        (other / self.policy.name).unlink()
        self.assertEqual(links(), {"rowan": self.employee, "second": None})

    def test_history_failure_or_mismatch_keeps_question_unlinked(self):
        real = answer_desk.contract
        def contract(home, key, verb, *args):
            if verb == "chat-history":
                return result
            return real(home, key, verb, *args)
        with mock.patch.object(answer_desk, "contract", side_effect=contract):
            for result in (dict(error=dict(code="no_response")), dict(error=dict(code="not_routed")),
                           dict(employee=self.employee, human="other"), dict(employee="other", human="david")):
                with self.subTest(result=result):
                    card, = self.inbox()["needs_you"]
                    self.assertNotIn("employee_id", card)
            result = dict(employee=self.employee, human="david", threads=[], messages={})
            card, = self.inbox()["needs_you"]
            self.assertEqual(card.get("employee_id"), self.employee)

    def test_pairing_expires_during_history_check(self):
        with mock.patch.object(answer_desk, "_principal", side_effect=["david", None]):
            code, _, raw = self.request("GET", "/api/v1/inbox", cookie=self.cookie)
        self.assertEqual(code, 401)
        self.assertNotIn(self.employee.encode(), raw)

    def test_history_scan_only_once_and_only_with_pins(self):
        with Store(self.home) as store:
            store.question_ask("david", "Another?", key="more")
            sharedstatus.write(store)
        with mock.patch.object(answer_desk.Scope, "histories", return_value=[]) as scan:
            self.assertEqual(len(self.inbox()["needs_you"]), 2)
            scan.assert_called_once_with()
            scan.reset_mock()
            status = sharedstatus.read(self.home)
            status["docket"]["items"] = []
            sharedstatus.path(self.home).write_text(json.dumps(status))
            self.assertFalse(self.inbox()["needs_you"])
            scan.assert_not_called()
