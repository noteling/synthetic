"""#181 s2 Countersign desk: Approve/Decline on the answer desk, and Lookout shows approval asks as such.

Design reviews/i181/P0.md §4 (Codex GO event-8a7925e6, ruling f: s2 after s1; F3: the desk is local, so the
buttons help only at the Mac). Temp homes only. The click request is made through tests/test_click.py's fake
Noteling reader; the desk runs on a loopback port with a temp key, as in tests/test_i25_answer_desk.py."""

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from synthetics import answer_desk, click, countersign, docket, lookout, sharedstatus
from synthetics.capture import write_humans
from synthetics.mcp import Server
from synthetics.store import Store
from tests.test_click import Fake
from tests.test_i25_answer_desk import DeskBase

ACTION = 'press the control "Add to cart" on www.example-shop.test'


class ApprovalDeskBase(DeskBase):
    """DeskBase's home and desk, plus one click request (an approval question) from a session."""

    def setUp(self):
        super().setUp()
        write_humans(self.home, {"default_human": "david", "senders": ["david"], "channel_prefixes": ["lookout:"]})
        (self.home / click.OPT_IN).write_text(json.dumps({"enabled": True}), encoding="utf-8")
        (self.home / "act-policy.json").write_text(json.dumps({"mode": "ask"}), encoding="utf-8")  # the ask flow
        click.reader = Fake()
        self.addCleanup(setattr, click, "reader", None)
        with Store(self.home) as store:
            run = store.run_begin()["id"]
        with Store(self.home, run_id=run) as bound:
            server = Server(bound, run_id=run)
            self.cwork = server.call("work_put", {"title": "buy the lamp", "status": "ready", "key": "w-lamp"})
            self.asked = server.call("screen_click_request", {"name": "Add to cart",
                                                              "why": "David asked me to add the lamp."})
        with Store(self.home) as store:
            store.work_put(id=self.cwork["id"], status="waiting", waiting_for=self.asked["question_id"], key="wait")
            sharedstatus.write(store)
        self.qid = self.asked["question_id"]

    def approval(self):
        with Store(self.home) as store:
            record = store._get("clicks", self.asked["request"])
            return store._get("approvals", record["approval_id"])

    def contract_question(self, qid):
        out = subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.home), "channel", "question",
                              "--key-file", str(self.key), "--id", qid], capture_output=True, text=True, timeout=60)
        return json.loads(out.stdout.splitlines()[0])

    def approval_form(self, cookie, qid=None):
        status, _, text = self.request("GET", "/q/rowan/%s" % (qid or self.qid), cookie=cookie)
        self.assertEqual(status, 200, text)
        nonce = re.search(r"name='nonce' value='([0-9a-f]{32})'", text).group(1)
        token = re.search(r"name='csrf' value='([0-9a-f]{64})'", text).group(1)
        return text, nonce, token

    def press(self, cookie, kind, nonce, token, qid=None, **extra):
        return self.request("POST", "/a/rowan/%s" % (qid or self.qid),
                            dict(dict(nonce=nonce, csrf=token, kind=kind), **extra), cookie=cookie)

    def desk_events(self):
        with Store(self.home) as store:
            rows = store.db.execute("SELECT data FROM events ORDER BY rowid").fetchall()
        return [e for e in (json.loads(r["data"]) for r in rows) if str(e.get("source", "")).startswith("lookout:")]


class ContractTests(ApprovalDeskBase):
    def test_d1_channel_question_carries_the_approval_only_for_an_approval_question(self):
        row = self.contract_question(self.qid)
        approval = self.approval()
        self.assertEqual(row["approval"], dict(id=approval["id"], kind="click", action=ACTION,
                                               answer_by=approval["answer_by"], approve_text="yes Add to cart"))
        plain = self.contract_question(self.question["id"])
        self.assertIsNone(plain["approval"])

    def test_d1b_a_decided_approval_is_not_offered(self):
        with Store(self.home) as store:
            record = store._get("approvals", self.approval()["id"])
            record["state"] = "approved"     # e.g. decided while the page was open
            store.db.execute("UPDATE approvals SET data=? WHERE id=?", (json.dumps(record), record["id"]))
            self.assertIsNone(countersign.desk_view(store, store._get("questions", self.qid)))


class DeskPageTests(ApprovalDeskBase):
    def test_d2_approval_page_has_approve_and_decline_and_says_it_is_local(self):
        _, cookie = self.paired()
        text, _, _ = self.approval_form(cookie)
        self.assertIn("<button name='kind' value='approve'>Approve</button>", text)
        self.assertIn("<button name='kind' value='decline'>Decline</button>", text)
        self.assertIn("press the control &quot;Add to cart&quot; on www.example-shop.test", text)
        self.assertIn("only on this Mac", text)               # F3: no phone one-tap claimed
        self.assertNotIn("value='answer'", text)              # a typed answer can't decline by accident
        self.assertIn("value='context'", text)                # asking back keeps the question open
        plain, _, _ = self.form(cookie)
        self.assertNotIn("value='approve'", plain)
        self.assertIn("value='answer'", plain)

    def test_d3_approve_sends_the_exact_text_and_approves_at_answer_time(self):
        _, cookie = self.paired()
        _, nonce, token = self.approval_form(cookie)
        status, headers, text = self.press(cookie, "approve", nonce, token, answer="yes Something else")
        self.assertEqual(status, 303, text)
        [event] = self.desk_events()
        self.assertEqual(event["body"], "yes Add to cart")    # from the record, never from the form
        self.assertEqual((event["reply_to"], event["sender"]), (self.qid, "david"))
        self.assertEqual(headers["Location"], "/s/rowan/%s" % event["id"])
        approval = self.approval()
        self.assertEqual((approval["state"], approval["decided_by_event"]), ("approved", event["id"]))
        with Store(self.home) as store:
            self.assertEqual(store._get("works", self.cwork["id"])["status"], "ready")

    def test_d4_decline_sends_no_and_declines(self):
        _, cookie = self.paired()
        _, nonce, token = self.approval_form(cookie)
        status, _, text = self.press(cookie, "decline", nonce, token)
        self.assertEqual(status, 303, text)
        [event] = self.desk_events()
        self.assertEqual(event["body"], "no")
        approval = self.approval()
        self.assertEqual((approval["state"], approval["reason"]), ("declined", "declined"))

    def test_d5_approve_on_a_plain_question_is_refused_and_sends_nothing(self):
        _, cookie = self.paired()
        _, nonce, token = self.form(cookie)
        status, _, _ = self.press(cookie, "approve", nonce, token, qid=self.question["id"])
        self.assertEqual(status, 409)
        self.assertEqual(self.desk_events(), [])
        self.assertEqual(self.stored()[0], "open")

    def test_d6_a_typed_answer_on_an_approval_question_is_refused(self):
        _, cookie = self.paired()
        _, nonce, token = self.approval_form(cookie)
        status, _, _ = self.press(cookie, "answer", nonce, token, answer="yes Add to cart")
        self.assertEqual(status, 409)
        self.assertEqual(self.desk_events(), [])
        self.assertEqual(self.approval()["state"], "asked")

    def test_d7_same_form_again_is_the_same_event_and_cannot_switch(self):
        _, cookie = self.paired()
        _, nonce, token = self.approval_form(cookie)
        _, first, _ = self.press(cookie, "approve", nonce, token)
        status, again, _ = self.press(cookie, "approve", nonce, token)
        self.assertEqual((status, again["Location"]), (303, first["Location"]))
        status, _, text = self.press(cookie, "decline", nonce, token)
        self.assertEqual(status, 409, text)
        self.assertIn("already sent as approve", text)
        self.assertEqual(len(self.desk_events()), 1)
        self.assertEqual(self.approval()["state"], "approved")

    def logout_all_before_the_store(self, kind):
        """The desk rechecks the session after its last own step (the journal claim), right before the store."""
        _, cookie = self.paired()
        _, nonce, token = self.approval_form(cookie)
        before, ran, real = self.approval()["state"], [], answer_desk.journal_claim

        def claim(*args, **kwargs):
            entry = real(*args, **kwargs)
            ran.append(True)
            answer_desk.logout_all(self.root)
            return entry
        with mock.patch.object(answer_desk, "journal_claim", claim):
            status = self.press(cookie, kind, nonce, token)[0]
        self.assertTrue(ran)
        self.assertEqual((status, self.desk_events(), self.approval()["state"]), (401, [], before))

    def test_d7b_logout_all_before_the_store_approves_nothing(self):
        self.logout_all_before_the_store("approve")

    def test_d7c_logout_all_before_the_store_declines_nothing(self):
        self.logout_all_before_the_store("decline")

    def test_d8_context_keeps_the_approval_open(self):
        _, cookie = self.paired()
        _, nonce, token = self.approval_form(cookie)
        status, _, _ = self.press(cookie, "context", nonce, token, answer="Which lamp, the velvet one?")
        self.assertEqual(status, 303)
        self.assertEqual(self.approval()["state"], "asked")

    def test_d9_journal_never_holds_the_action_or_approve_text(self):
        _, cookie = self.paired()
        _, nonce, token = self.approval_form(cookie)
        self.press(cookie, "approve", nonce, token)
        for path in (self.root / "answer-desk").iterdir():
            text = path.read_text()
            self.assertNotIn("Add to cart", text, path)
            self.assertNotIn("example-shop", text, path)


class LookoutTests(ApprovalDeskBase):
    def test_d10_docket_item_names_the_approval(self):
        with Store(self.home) as store:
            items = {i["question_id"]: i for i in docket.build(store)["items"]}
        approval = self.approval()
        self.assertEqual(items[self.qid]["approval"], dict(kind="click", action=ACTION,
                                                           answer_by=approval["answer_by"]))
        self.assertIsNone(items[self.question["id"]]["approval"])
        self.assertNotIn("args_digest", json.dumps(items[self.qid]))

    def test_d11_needs_you_shows_approval_asks_as_such(self):
        page = lookout.overview_page(self.root, agents=[], desk=8766)
        line = next(li for li in page.split("<li>") if self.qid in li)
        self.assertIn("asks you to approve", line)
        self.assertIn("Add to cart", line)
        self.assertIn("Approve or decline here", line)
        plain = next(li for li in page.split("<li>") if self.question["id"] in li)
        self.assertNotIn("approve", plain.lower())

    def test_d12_employee_docket_table_marks_the_approval(self):
        page = lookout.employee_page(self.root, "rowan", agents=[])
        table = page[page.index("<p id='docket'>"):]
        table = table[:table.index("</table>")]
        row = next(tr for tr in table.split("<tr>") if self.qid in tr)
        self.assertIn("<b>approval</b>, answer by", row)
        plain = next(tr for tr in table.split("<tr>") if self.question["id"] in tr)
        self.assertNotIn("approval", plain)


if __name__ == "__main__":
    unittest.main()
