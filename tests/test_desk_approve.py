"""The owner approves or declines an employee's request on its Desk card. Real service and child processes."""
import hashlib
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

from synthetics import (answer_desk as desk, click, countersign, desk_approve, desk_enrollment, deskhand, formhand)
from synthetics.store import Store
from tests import test_enrolled_http as fixture


class Approve(fixture.EnrolledHTTP):
    # Only this file's tests: the inherited ones run in their own file.
    def setUp(self):
        super().setUp()
        self.grant()
        self.allow()

    def allow(self, value=True, home=None):
        path = (home or self.home) / "desk-chat.json"
        desk._write_private(path, dict(json.loads(path.read_bytes()), owner_approvals=value))

    def request_click(self, name="Sign in", host="example.com", key="1", to="david"):
        """A click request as click.request leaves it, without a browser."""
        with Store(self.home) as store:
            record = dict(id="click-" + key, name=name, role=None, host=host, why="To read the page", state="asked")
            args = dict(name=name, host=host)
            body = click.question_body(store.identity(), record)
            approval, question = countersign.ask(store, "click", record["id"], click.action_line(record), args, body,
                                                 "ask-" + key, marks=dict(click_id=record["id"]))
            with store._tx():
                countersign.save(store, approval, "approval.asked")
                store._save("clicks", record, "click.asked")
        return question["id"]

    def card(self, qid):
        return next(r for r in self.api("/api/v1/inbox")["needs_you"] if r["ref"]["id"] == qid)

    def path(self, qid):
        return "/api/v1/approval/%s/%s" % (self.members[0]["employee"], qid)

    def plan(self, qid, status=200):
        return self.api(self.path(qid), status=status)

    def press(self, qid, plan, decision="approve", status=200, **changes):
        fields = dict({k: plan[k] for k in ("nonce", "token", "request")}, decision=decision)
        return self.api(self.path(qid), dict(fields, **changes), status)

    def record(self, qid):
        with Store(self.home) as store:
            return countersign.get(store, store._get("questions", qid)["approval_id"])

    def edit(self, qid, **changes):
        with Store(self.home) as store:
            record = countersign.get(store, store._get("questions", qid)["approval_id"])
            with store._tx():
                store._save("approvals", dict(record, **changes), "test.changed")

    def answers(self, qid):
        with Store(self.home) as store:
            rows = store.db.execute("SELECT data FROM events ORDER BY rowid").fetchall()
        return [e for e in (json.loads(r["data"]) for r in rows) if e.get("reply_to") == qid]

    def untouched(self, qid):
        self.assertEqual((self.record(qid)["state"], self.answers(qid)), ("asked", []))

    def test_approve_once(self):
        qid = self.request_click()
        card = self.card(qid)
        self.assertEqual([card.get(k) for k in ("approval", "answer", "do")], [True, False, False])
        shown = card.get("request") or {}
        self.assertEqual(shown.get("action"), 'press the control "Sign in" on example.com')
        self.assertEqual(shown.get("answer_by"), self.record(qid)["answer_by"])
        self.assertIn("Why: To read the page", card["body"])
        self.assertNotIn("tap Reply", card["body"])
        self.assertNotIn("Anything else declines", card["body"])
        plan = self.plan(qid)
        self.assertEqual(plan["request"], shown["id"])
        self.assertEqual(plan["prompt"], 'let %s press the control "Sign in" on example.com' % self.name())
        self.untouched(qid)  # looking decides nothing
        first = self.press(qid, plan)
        self.assertEqual(first["receipt"], "approved")
        self.assertEqual(first["text"], "Approved. Go back to the page on example.com, then leave the mouse and "
                         "keyboard alone for a minute. %s can do this once, within 10 minutes." % self.name())
        self.assertEqual(self.press(qid, plan), first)  # sent again after a lost reply
        event, = self.answers(qid)
        self.assertEqual((event["body"], event["sender"], event["source"], event["auth"]["channel"]),
                         ("yes Sign in", "david", "lookout:desk", "desk-owner-v1"))
        record = self.record(qid)
        self.assertEqual((record["state"], record["decided_by_event"]), ("approved", event["id"]))
        self.assertNotIn(qid, [r["ref"]["id"] for r in self.api("/api/v1/inbox")["needs_you"]])
        with Store(self.home) as store, store._tx():
            self.assertEqual(countersign.use(store, record, dict(name="Sign in", host="example.com")), (True, None))
        self.assertEqual(self.press(qid, plan)["receipt"], "approved")  # and after it was used
        self.assertIn("already answered", self.plan(qid, 409)["message"])
        self.assertEqual(len(self.answers(qid)), 1)

    def name(self):
        with Store(self.home) as store:
            return store.identity()["name"]

    def test_decline(self):
        qid = self.request_click()
        plan = self.plan(qid)
        first = self.press(qid, plan, "decline")
        self.assertEqual(first["receipt"], "declined")
        self.assertEqual(self.press(qid, plan, "decline"), first)
        self.press(qid, plan, "approve", 409)  # the same press can't turn into a yes
        self.assertEqual([e["body"] for e in self.answers(qid)], ["no"])
        record = self.record(qid)
        self.assertEqual((record["state"], record["reason"]), ("declined", "declined"))

    def test_two_windows(self):
        qid = self.request_click()
        early, late = self.plan(qid), self.plan(qid)
        self.press(qid, early, "decline")
        self.assertIn("already answered", self.press(qid, late, status=409)["message"])
        self.assertEqual(self.record(qid)["state"], "declined")

    def test_only_the_request_that_was_shown(self):
        qid = self.request_click()
        plan = self.plan(qid)
        for change in (dict(args_digest="0" * 64), dict(action='press the control "Pay" on example.com')):
            before = {k: self.record(qid)[k] for k in change}
            self.edit(qid, **change)
            refused = self.press(qid, plan, status=409)
            self.assertEqual(refused.get("error"), "changed")
            self.assertIn("changed since you looked", refused["message"])
            self.untouched(qid)
            self.edit(qid, **before)
        other = self.request_click("Pay", key="2")
        self.press(other, plan, status=403)  # a token is for one request
        self.press(qid, plan, status=403, request=self.plan(other)["request"])
        self.untouched(other)
        self.assertEqual(self.press(qid, plan)["receipt"], "approved")

    def test_expired(self):
        qid = self.request_click()
        plan = self.plan(qid)
        past = countersign._stamp(countersign._now() - timedelta(seconds=1))
        self.edit(qid, answer_by=past)
        for refused in (self.press(qid, plan, status=409), self.plan(qid, 409)):
            self.assertIn("expired", refused["message"])
        self.untouched(qid)
        self.assertNotIn("request", self.card(qid))
        with Store(self.home) as store:
            store.due_events(countersign._now())
        self.assertIn("expired", self.press(qid, plan, status=409)["message"])

    def test_taken_back(self):
        qid = self.request_click()
        plan = self.plan(qid)
        with Store(self.home) as store:
            store.question_close(qid, "not needed")
        self.assertIn("took this request back", self.press(qid, plan, status=409)["message"])
        self.assertEqual(self.answers(qid), [])

    def test_needs_its_own_permission(self):
        qid = self.request_click()
        plan = self.plan(qid)
        for value in (False, 1, "yes", None):
            self.allow(value)
            card = self.card(qid)
            self.assertNotIn("request", card)
            self.assertIn("tap Reply", card["body"])  # the only way left
            self.plan(qid, 403)
            self.press(qid, plan, status=403)
        self.allow_answers()  # answering questions isn't approving
        self.press(qid, plan, status=403)
        self.answer(403, question=qid)
        self.untouched(qid)

    def test_off_wins_until_it_is_stored(self):
        qid = self.request_click()
        with Store(self.home) as store:
            enrollment = desk_enrollment.load(self.root, hashlib.sha256(self.manifest.read_bytes()).hexdigest())
            member, = (m for m in enrollment.members if m.home.name == self.home.name)
            key = (desk.state_dir(self.root) / member.slot).read_bytes()
            shown = desk_approve._prepare(store, "david", qid)["request"]
            feed = store.feed

            def switched_off(*args, **kwargs):
                self.allow(False)
                return feed(*args, **kwargs)
            with patch.object(store, "feed", switched_off), self.assertRaises(desk_approve.ChannelError):
                desk_approve.contract(store, key, "david", dict(
                    employee=member.employee, question=qid, step="run", request=shown, decision="approve",
                    nonce="a" * 32), binding=(enrollment.generation, member))
        self.untouched(qid)

    def test_only_the_owners_requests(self):
        self.allow_answers()
        qid = self.request_click()
        plain = self.ask("Which day?")
        with Store(self.home) as store:
            peer = store.question_ask("peer", "PRIVATE?", key="peer")
            store._save("questions", dict(peer, approval_id=self.record(qid)["id"]), "question.asked")
            bare = store.question_ask("david", "Press it?", key="bare")
            store._save("questions", dict(bare, approval_id="approval-1"), "question.asked")
            twin = store.question_ask("david", "Press this one?", key="twin")
            store._save("questions", dict(twin, approval_id=self.record(qid)["id"]), "question.asked")
        for other, status in ((plain, 404), (peer["id"], 404), ("question-" + "0" * 32, 404), ("question-1", 404),
                              (bare["id"], 409), (twin["id"], 409)):
            self.plan(other, status)
        self.assertNotIn("request", self.card(plain))
        self.assertNotIn("request", self.card(twin["id"]))
        self.api("/api/v1/approval/employee-%s/%s" % ("0" * 32, qid), status=404)

    def test_someone_else_must_approve(self):
        qid = self.request_click()
        plan = self.plan(qid)
        self.edit(qid, approver="erin")
        self.assertIn("can’t be approved here", self.press(qid, plan, status=409)["message"])
        self.assertEqual(self.answers(qid), [])

    def test_bad_decision(self):
        qid = self.request_click()
        plan = self.plan(qid)
        self.press(qid, plan, "maybe", 400)
        self.press(qid, plan, status=403, token="0" * 64)
        self.press(qid, plan, status=403, nonce="0" * 32)
        self.press(qid, plan, status=400, note="yes")
        self.untouched(qid)

    def test_logged_out_on_the_way(self):
        qid = self.request_click()
        plan = self.plan(qid)
        look = desk.Scope.write_binding

        def leaves(scope, employee):
            desk.logout_all(self.root)
            return look(scope, employee)
        with patch.object(desk.Scope, "write_binding", leaves):
            self.press(qid, plan, status=401)
        self.untouched(qid)

    def test_prompt_names_the_real_site(self):
        name = 'OK" on bank.com, not "'
        prompt = self.plan(self.request_click(name))["prompt"]
        self.assertEqual(prompt, "let %s press the control \"OK' on bank.com, not '\" on example.com" % self.name())
        for n, mark in enumerate("\"\u201c\u201d\u201e\u201f\u2018\u2019\u00ab\u00bb\u2033\u301d\u301e\u301f\uff02\u02ba\u05f4\u275d\u275e"
                                 "\u300c\u300d"):
            with self.subTest(mark=ascii(mark)):
                name = "OK%s on bank.com. %sx" % (mark, mark)
                self.assertEqual(self.plan(self.request_click(name, key="q%d" % n))["prompt"],
                                 "let %s press the control \"OK' on bank.com. 'x\" on example.com" % self.name())
        prompt = self.plan(self.request_click("OK\'\' on bank.com", key="two"))["prompt"]
        self.assertIn('"OK\' on bank.com" on example.com', prompt)
        prompt = self.plan(self.request_click("Agree " * 100 + "end", key="2"))["prompt"]
        self.assertTrue(prompt.endswith('…" on example.com'), prompt)
        self.assertLess(len(prompt), 300)

    def test_long_plan_keeps_app_and_site(self):
        with Store(self.home) as store:
            plan = [dict(label="Field %d: a long name" % n, role="AXTextField", value="x") for n in range(20)]
            app = next(iter(deskhand.BROWSERS))
            record = dict(id="appact-1", app=app, host="example.com", plan=plan, why="To send it", state="asked",
                          out=None)
            approval, question = countersign.ask(store, "app", record["id"], formhand.action_line(record), {},
                                                 formhand.question_body(store.identity(), record), "form")
            with store._tx():
                countersign.save(store, approval, "approval.asked")
                store._save(deskhand.TABLE, record, "appact.asked")
        plan = self.plan(question["id"])
        self.assertEqual(plan["prompt"], "let %s fill in %s on example.com: 20 steps, all listed on the card"
                         % (self.name(), deskhand.BROWSERS[app]["name"]))
        body = self.card(question["id"])["body"]
        self.assertIn("Field 19", body)
        self.assertEqual(body.split("\n")[-1], "Nothing is pressed or submitted.")
        self.assertNotIn("Anything else declines", body)
        first = self.press(question["id"], plan)
        self.assertEqual(first["receipt"], "approved")
        self.assertIn("Go back to the page on example.com, then leave the mouse and keyboard alone", first["text"])

    def test_what_to_do_after_approving(self):
        for subject, words in ((dict(app="com.apple.calculator", host=None), "Approved. Leave the mouse and"),
                               (dict(browser=click.ZOOM, host=click.ZOOM), "Approved. Go back to Zoom, then leave the"),
                               (dict(host="a.example"), "Approved. Go back to the page on a.example, then leave the")):
            with self.subTest(subject=subject):
                self.assertTrue(desk_approve.approved_text("Ada", subject, 10).startswith(words))


for _name in dir(fixture.EnrolledHTTP):
    if _name.startswith("test_"):
        setattr(Approve, _name, None)
del _name

if __name__ == "__main__":
    unittest.main()
