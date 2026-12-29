"""#181 s1 Countersign: guarded actions wait for human approval, decided once; every outcome wakes the work.

T1-T8 follow reviews/i181/P0.md §6 (Codex GO event-8a7925e6, rulings a-f, fold-ins F1-F5). Temp homes only; the
click is driven through tests/test_click.py's fake Noteling reader."""

import json
import threading
import unittest
from datetime import timedelta
from unittest import mock

from synthetics import click
from synthetics.capture import write_humans
from synthetics.store import Store, timestamp
from tests.test_click import DESKTOP_KEY, ClickBase


class CountersignBase(ClickBase):
    def approval(self, request):
        record = self.record(request)
        return self.store._get("approvals", record["approval_id"])

    def events(self, kind="countersign"):
        rows = self.store.db.execute("SELECT data FROM events ORDER BY rowid").fetchall()
        return [e for e in (json.loads(r["data"]) for r in rows) if e.get("kind") == kind]

    def work(self, title="buy the lamp"):
        return self.server.call("work_put", {"title": title, "status": "ready", "key": "w-" + title})

    def wait_on(self, work_id, *question_ids):
        return self.store.work_put(id=work_id, status="waiting", waiting_for=" ".join(question_ids) or "x",
                                   key="wait-%s-%d" % (work_id, len(self.events("message"))))

    def age(self, request, minutes, fields=("asked_at", "answer_by")):
        approval = self.approval(request)
        for key in fields:
            approval[key] = (click._parse(approval[key]) - timedelta(minutes=minutes)).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ")
        self.store.db.execute("UPDATE approvals SET data=? WHERE id=?", (json.dumps(approval), approval["id"]))

    def tick(self, minutes=0):
        return self.store.due_events(click._now() + timedelta(minutes=minutes))


class DecideTests(CountersignBase):
    def test_t1_correlated_yes_approves_at_answer_and_wakes_work(self):
        work = self.work()
        asked = self.ask(work_id=work["id"])
        approval = self.approval(asked["request"])
        self.assertEqual((approval["kind"], approval["state"], approval["approver"]), ("click", "asked", "david"))
        self.assertEqual(approval["action"], 'press the control "Add to cart" on www.example-shop.test')
        self.assertEqual(self.store._get("questions", asked["question_id"])["approval_id"], approval["id"])
        self.assertEqual(self.store._get("works", work["id"])["status"], "waiting")
        event = self.answer(asked["question_id"])
        approval = self.approval(asked["request"])           # decided at answer time, before any screen_click
        self.assertEqual((approval["state"], approval["decided_by_event"]), ("approved", event["id"]))
        self.assertIsNotNone(approval["use_by"])
        [signed] = self.events()
        self.assertEqual((signed["sender"], signed["work_id"]), ("runtime", work["id"]))
        self.assertEqual(signed["body"], "%s for %s: approved" % (approval["id"], asked["request"]))
        woke = self.store._get("works", work["id"])
        self.assertEqual(woke["status"], "ready")
        self.assertEqual(woke["woken_by_answer"]["question"], asked["question_id"])   # the answer woke it first
        self.assertNotIn("woken_by_countersign", woke)                             # and only once
        self.assertEqual(self.fire(asked["request"])["state"], "done")
        self.assertEqual(self.approval(asked["request"])["state"], "used")
        self.assertEqual(len(self.events()), 1)               # used is recorded, not announced

    def test_t2_timeout_expires_withdraws_cancels_outbox_and_wakes_while_waiting_on_another(self):
        work = self.work()
        asked = self.ask(work_id=work["id"])
        other = self.server.call("question_ask", {"to": "rowan", "body": "Which colour?", "key": "q-other",
                                                  "work_id": work["id"]})
        self.wait_on(work["id"], asked["question_id"], other["id"])
        waiting = self.store._get("works", work["id"])
        self.assertEqual(set(waiting["waiting_question_ids"]), {asked["question_id"], other["id"]})
        message = self.store._get("questions", asked["question_id"])["message_id"]
        self.assertEqual(self.tick(), 0)                      # inside the window nothing happens
        self.age(asked["request"], 241)
        self.assertGreaterEqual(self.tick(), 1)
        approval = self.approval(asked["request"])
        self.assertEqual((approval["state"], approval["reason"], approval["decided_by_event"]),
                         ("expired", "expired", "clock"))
        self.assertEqual(self.store._get("questions", asked["question_id"])["status"], "withdrawn")
        self.assertTrue(self.store._get("messages", message).get("cancelled"))            # #182
        self.assertEqual(self.store._get("questions", asked["question_id"])["outbox"]["outcome"], "cancelled")
        woke = self.store._get("works", work["id"])
        self.assertEqual(woke["status"], "ready")
        self.assertEqual(woke["woken_by_countersign"]["state"], "expired")
        self.assertIn(other["id"], woke["woken_by_countersign"]["prior_waiting_question_ids"])
        self.assertEqual(self.store._get("questions", other["id"])["status"], "open")
        [signed] = self.events()
        self.assertTrue(signed["body"].endswith(": expired"))
        self.assertEqual(self.tick(), 0)                      # settled once
        self.assertEqual(self.fire(asked["request"])["state"], "expired")
        self.assertEqual(self.fake.fires(), [])

    def test_t3_unused_approval_lapses_with_event(self):
        work = self.work()
        asked = self.ask(work_id=work["id"])
        self.answer(asked["question_id"])
        self.wait_on(work["id"])
        self.assertEqual(self.tick(5), 0)
        self.assertGreaterEqual(self.tick(11), 1)
        approval = self.approval(asked["request"])
        self.assertEqual((approval["state"], approval["decided_by_event"]), ("lapsed", "clock"))
        self.assertEqual([e["body"].rsplit(": ", 1)[1] for e in self.events()], ["approved", "lapsed"])
        self.assertEqual(self.store._get("works", work["id"])["status"], "ready")
        self.assertEqual(self.fire(asked["request"])["state"], "expired")
        self.assertEqual(self.fake.fires(), [])

    def test_t5_digest_mismatch_at_the_act_refuses(self):
        asked = self.ask()
        self.answer(asked["question_id"])
        record = self.record(asked["request"])
        record["hit_token"] = "c" * 64                        # the args that would run are not the approved ones
        self.store.db.execute("UPDATE clicks SET data=? WHERE id=?", (json.dumps(record), record["id"]))
        out = self.fire(asked["request"])
        self.assertEqual((out["state"], out["reason"]), ("refused", "args_changed"))
        self.assertEqual(self.approval(asked["request"])["state"], "approved")   # never marked used
        self.assertEqual(self.fake.fires(), [])

    def test_t6_clear_no_is_declined_anything_else_not_an_answer(self):
        cases = (("no", "declined"), ("  No ", "declined"), ("DECLINE", "declined"), ("deny", "declined"),
                 ("Can you do it yourself? I am afk", "not_an_answer"), ("yes", "not_an_answer"),
                 ("no thanks", "not_an_answer"), ("yes Add to basket", "not_an_answer"))
        for body, reason in cases:
            with self.subTest(body=body):
                work = self.work("w " + body)
                asked = self.ask(work_id=work["id"])
                self.answer(asked["question_id"], body=body)
                approval = self.approval(asked["request"])
                self.assertEqual((approval["state"], approval["reason"]), ("declined", reason))
                self.assertTrue(self.events()[-1]["body"].endswith(": declined" if reason == "declined"
                                                                   else ": declined (not_an_answer)"))
                out = self.fire(asked["request"])
                self.assertEqual((out["state"], out["reason"]), ("declined", "declined"))   # final either way
                self.assertEqual(self.approval(asked["request"])["state"], "declined")
        self.assertEqual(self.fake.fires(), [])

    def test_t8_two_racing_answers_decide_once(self):
        asked = self.ask()
        results, start = [], threading.Barrier(2)

        def go(body, n):
            with Store(self.home) as s:
                start.wait(10)
                try:
                    results.append(s.feed("david", body, source="telegram:r%d" % n, external_id="r%d" % n,
                                          reply_to=asked["question_id"], credential=b"t" * 32)["id"])
                except ValueError:
                    results.append(None)
        threads = [threading.Thread(target=go, args=(b, i)) for i, b in enumerate(("yes Add to cart", "no"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(len([r for r in results if r]), 1)    # only one reply answers the open question
        approval = self.approval(asked["request"])
        self.assertIn(approval["decided_by_event"], results)
        self.assertEqual(len(self.events()), 1)
        # Deciding again (a tick, a second check) never changes it.
        self.tick(1)
        click.expire_stale(self.store)
        self.assertEqual(self.approval(asked["request"])["decided_by_event"], approval["decided_by_event"])
        self.assertEqual(len(self.events()), 1)

    def test_t8_decide_is_idempotent_on_the_record(self):
        from synthetics import countersign
        asked = self.ask()
        event = self.answer(asked["question_id"])
        with self.store._tx():
            record = self.approval(asked["request"])
            question = self.store._get("questions", asked["question_id"])
            countersign.on_answer(self.store, question, event)
            countersign.decide(self.store, record)
        self.assertEqual(len(self.events()), 1)

    def test_t8_the_one_write_point_never_redecides(self):
        # Defence in depth at the only place a decision is written: a decided record keeps its first decision.
        from synthetics import countersign
        asked = self.ask()
        event = self.answer(asked["question_id"])
        for state in ("approved", "declined", "expired"):
            with self.subTest(state=state):
                with self.store._tx():
                    countersign._decide(self.store, self.approval(asked["request"]), state, "x", "late", timestamp())
                approval = self.approval(asked["request"])
                self.assertEqual((approval["state"], approval["decided_by_event"]), ("approved", event["id"]))
        self.assertEqual(len(self.events()), 1)

    def test_withdrawn_question_declines_withdrawn_and_frees_the_slot(self):
        asked = self.ask()
        self.server.call("question_close", {"question_id": asked["question_id"], "reason": "not needed"})
        self.tick()
        approval = self.approval(asked["request"])
        self.assertEqual((approval["state"], approval["reason"]), ("declined", "withdrawn"))
        again = self.ask("Save for later")
        self.assertEqual(again["state"], "asked")              # a decided request no longer blocks

    def test_legacy_click_record_without_approval_keeps_old_rules(self):
        asked = self.ask()
        record = self.record(asked["request"])
        self.store.db.execute("DELETE FROM approvals WHERE id=?", (record.pop("approval_id"),))
        self.store.db.execute("UPDATE clicks SET data=? WHERE id=?", (json.dumps(record), record["id"]))
        question = self.store._get("questions", asked["question_id"])
        question.pop("approval_id")
        self.store.db.execute("UPDATE questions SET data=? WHERE id=?", (json.dumps(question), question["id"]))
        self.answer(asked["question_id"])
        self.assertEqual(self.fire(asked["request"])["state"], "done")


class AuthorityTests(CountersignBase):
    def assertNotApproved(self, asked, reason="not_approved"):
        self.assertNotEqual(self.approval(asked["request"])["state"], "approved")
        self.assertEqual(self.fake.fires(), [])

    def test_t4_resolve_and_proxy_close_refused(self):
        loose = self.answer(None, reply=False)   # before the ask, so kit-r2 A's plain-yes rule binds nothing
        asked = self.ask()
        for name, args in (("question_resolve", {"question_id": asked["question_id"], "event_id": loose["id"]}),
                           ("question_close", {"question_id": asked["question_id"], "reason": "x",
                                               "event_id": loose["id"]})):
            with self.subTest(tool=name):
                with self.assertRaisesRegex(ValueError, "approval question"):
                    self.server.call(name, args)
        self.assertEqual(self.approval(asked["request"])["state"], "asked")
        self.assertNotApproved(asked)

    def test_t4_approval_mark_alone_refuses_resolve(self):
        # The widened refusal covers any approval question, not only one that also carries click_id.
        loose = self.answer(None, reply=False)   # before the ask, so kit-r2 A's plain-yes rule binds nothing
        asked = self.ask()
        question = self.store._get("questions", asked["question_id"])
        question.pop("click_id")
        self.store.db.execute("UPDATE questions SET data=? WHERE id=?", (json.dumps(question), question["id"]))
        with self.assertRaisesRegex(ValueError, "approval question"):
            self.server.call("question_resolve", {"question_id": asked["question_id"], "event_id": loose["id"]})
        with self.assertRaisesRegex(ValueError, "approval question"):
            self.server.call("question_close", {"question_id": asked["question_id"], "reason": "x",
                                                "event_id": loose["id"]})

    def test_t4_employee_message_with_yes_never_approves(self):
        asked = self.ask()
        for to in ("david", self.store.identity()["id"]):
            with self.subTest(to=to):
                self.server.call("message_send", {"to": to, "body": "yes Add to cart", "key": "self-yes-" + to,
                                                  "in_reply_to": asked["question_id"]})
        self.assertEqual(self.store._get("questions", asked["question_id"])["status"], "open")
        self.assertEqual(self.approval(asked["request"])["state"], "asked")
        self.assertNotApproved(asked)

    def test_t4_secretary_relay_unauthenticated_and_manager_never_approve(self):
        write_humans(self.home, {"default_human": "david", "senders": ["david", "erin"],
                                 "channel_prefixes": ["telegram:", "lookout:"], "secretary_prefixes": ["secretary:"],
                                 "operators": {"senders": ["codex-desktop"], "source_prefixes": ["codex-desktop:"]}})
        self.store.channel_register("sec", "f" * 64, ["secretary:"], "test")
        relay = self.ask()
        self.answer(relay["question_id"], source="codex-desktop:", credential=DESKTOP_KEY)
        self.assertEqual(self.approval(relay["request"])["reason"], "not_approved")
        self.tick()
        unauth = self.ask()
        self.store.feed("david", "yes Add to cart", source="telegram:u", external_id="u1",
                        reply_to=unauth["question_id"])
        self.assertEqual(self.approval(unauth["request"])["reason"], "not_approved")
        self.tick()
        manager = self.ask()
        with self.assertRaises(ValueError):                   # a manager isn't the question's recipient
            self.store.feed("codex-manager", "yes Add to cart", source="fieldpost:m", external_id="m1",
                            reply_to=manager["question_id"], credential=b"t" * 32)
        self.assertEqual(self.approval(manager["request"])["state"], "asked")
        self.assertEqual(self.fake.fires(), [])

    def test_f1_no_human_or_non_human_default_refuses_with_no_record(self):
        for humans in ({"default_human": None, "senders": ["david"]},
                       {"default_human": "codex-desktop", "senders": ["david"],
                        "operators": {"senders": ["codex-desktop"]}},
                       {"default_human": "robot", "senders": ["david"]}):
            with self.subTest(humans=humans):
                write_humans(self.home, humans)
                out = self.ask()
                self.assertEqual((out["state"], out["reason"]), ("refused", "no_human"))
                self.assertIn("human sender", out["explanation"])
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 0)
        self.assertEqual(self.fake.calls, [])

    def test_f1_countersign_ask_raises_no_approver(self):
        from synthetics import countersign
        write_humans(self.home, {"default_human": "robot", "senders": ["david"]})
        with self.assertRaisesRegex(countersign.NoApprover, "human sender"):
            countersign.ask(self.bound, "click", "click-x", "press x", ["--click", "x"], "body", "k-f1")
        self.assertEqual(self.questions(), [])


class SnapshotTests(CountersignBase):
    def test_f4_snapshot_line_has_kind_action_state_answer_by_only(self):
        self.assertNotIn("approvals", self.bound.context(run_id=self.run))
        asked = self.ask()
        line = self.bound.context(run_id=self.run)["approvals"]
        self.assertEqual(len(line), 1)
        self.assertEqual(set(line[0]), {"id", "kind", "action", "state", "answer_by"})
        self.assertEqual((line[0]["kind"], line[0]["state"]), ("click", "asked"))
        text = json.dumps(line)
        for secret in ("a" * 64, "b" * 64, self.approval(asked["request"])["args_digest"], "--token"):
            self.assertNotIn(secret, text)
        self.answer(asked["question_id"], body="no")
        self.assertNotIn("approvals", self.bound.context(run_id=self.run))

    def test_question_body_names_the_4h_window(self):
        asked = self.ask()
        body = self.store._get("questions", asked["question_id"])["body"]
        self.assertIn("tap Reply on this message and send: yes Add to cart", body)
        self.assertIn("expires 4 hours after it was sent", body)
        self.assertIn("good for 10 minutes after your answer", body)

    def test_countersign_is_a_system_event_kind(self):
        self.assertIn("countersign", Store.SYSTEM_EVENT_KINDS)


if __name__ == "__main__":
    unittest.main()
