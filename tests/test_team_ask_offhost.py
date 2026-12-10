"""Team ask T1 gap (Codex ruling t3, 12-10): a member with no home on this host never claims or passes, so the ask
could never reach "every member passed". After the lease, the asker's home counts such a member as passed with
reason not_on_this_host, and the asker gets "nobody could answer"."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from synthetics import asks, projects, sharedstatus
from synthetics.projects import ProjectError

from tests import test_team_ask as t1
from tests.test_team_ask import TeamAskBase


def _stamp(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class OffHostTest(TeamAskBase):
    call_pass = t1.EngineFlowTest.call_pass

    def setUp(self):
        super().setUp()
        # The asker and b run an engine on this host (they publish shared/status.json); c has no home here.
        for h in ("asker", "b"):
            self.assertTrue(sharedstatus.write(self.homes[h]))

    def at(self, seconds):
        t = _stamp(datetime.now(timezone.utc) + timedelta(seconds=seconds))
        return mock.patch.object(projects, "_now", return_value=t), mock.patch.object(asks, "_now", return_value=t)

    def claim_late(self, home, ask_id, seconds=projects.ASK_LEASE_SECONDS - 60):
        """Claim as if `seconds` from now: the projects clock (_now and the lease stamp) is shifted."""
        shift = timedelta(seconds=seconds)

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(tz) + shift

        with mock.patch.object(projects, "datetime", Later):
            with self.ps() as ps:
                ps.append([{"kind": "ask_claim", "body": {"ask": ask_id}}], author=self.ids[home])
        self.assertGreater(self.state(ask_id)["lease_until"],
                           _stamp(datetime.now(timezone.utc) + timedelta(seconds=projects.ASK_LEASE_SECONDS + 60)))

    def b_passes(self, ask_id):
        asks.scan(self.homes["b"])
        asks.claim(self.homes["b"])
        self.call_pass("b", ask_id, "no idea (b)")

    def offhost_passes(self, ask_id):
        return [p for p in self.state(ask_id)["passes"] if p["reason"] == asks.NOT_ON_THIS_HOST]

    def test_hosted_members_reads_status_exports(self):
        here = asks.hosted_members(self.homes["asker"])
        self.assertIn(self.ids["asker"], here)
        self.assertIn(self.ids["b"], here)
        self.assertNotIn(self.ids["c"], here)

    def test_offhost_member_passed_after_lease_and_asker_gets_nobody(self):
        out, work_id = self.ask()
        self.b_passes(out["ask"])
        asks.scan(self.homes["asker"])  # before the lease: c may still be reached (a routed leg can claim)
        self.assertEqual(self.offhost_passes(out["ask"]), [])
        self.assertEqual(self.state(out["ask"])["state"], "open")
        p, a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p, a:
            asks.scan(self.homes["asker"])
        ask = self.state(out["ask"])
        self.assertEqual([x["by"] for x in self.offhost_passes(out["ask"])], [self.ids["c"]])
        self.assertEqual((ask["state"], ask["closed"]["reason"]), ("closed", "nobody_could_answer"))
        asks.scan(self.homes["asker"])
        q = self.homes["asker"]._get("questions", out["question_id"])
        self.assertEqual((q["status"], q["team_outcome"]), ("answered", "nobody"))
        body = self.homes["asker"]._get("events", q["answer_event_id"])["body"]
        self.assertIn("Nobody could answer", body)
        self.assertIn("%s: %s" % (self.ids["c"], asks.NOT_ON_THIS_HOST), body)
        self.assertEqual(self.homes["asker"]._get("works", work_id)["status"], "ready")

    def test_offhost_noted_once(self):
        out, _ = self.ask()
        p, a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p, a:
            asks.scan(self.homes["asker"])
            asks.scan(self.homes["asker"])
        self.assertEqual(len(self.offhost_passes(out["ask"])), 1)
        self.assertEqual(self.state(out["ask"])["state"], "open")  # b has not passed yet

    def test_hosted_member_never_noted(self):
        self.assertTrue(sharedstatus.write(self.homes["c"]))
        out, _ = self.ask()
        p, a = self.at(projects.ASK_LEASE_SECONDS * 4)
        with p, a:
            asks.scan(self.homes["asker"])
        self.assertEqual(self.offhost_passes(out["ask"]), [])

    def test_only_the_askers_home_notes(self):
        out, _ = self.ask()
        p, a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p, a:
            asks.scan(self.homes["b"])
        self.assertEqual(self.offhost_passes(out["ask"]), [])

    def test_live_claim_by_offhost_member_is_not_overridden(self):
        out, _ = self.ask()
        self.claim_late("c", out["ask"])  # a routed leg claims for c just before the ask's lease ends
        p, a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p, a:
            asks.scan(self.homes["asker"])
        self.assertEqual(self.offhost_passes(out["ask"]), [])
        self.assertEqual(self.state(out["ask"])["holder"], self.ids["c"])

    def test_expired_claim_by_offhost_member_is_cleared(self):
        out, _ = self.ask()
        with self.ps() as ps:  # c's leg claimed once and went silent; its lease ends with the ask's
            ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"]}}], author=self.ids["c"])
        p, a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p, a:
            asks.scan(self.homes["asker"])
        ask = self.state(out["ask"])
        self.assertEqual([x["by"] for x in self.offhost_passes(out["ask"])], [self.ids["c"]])
        self.assertEqual((ask["state"], ask["holder"], ask["lease_until"]), ("open", None, None))

    def member_pass(self, ask_id, member, author=None, reason=None):
        with self.ps() as ps:
            ps.append([{"kind": "ask_pass", "body": {"ask": ask_id, "member": member,
                                                     "reason": reason or asks.NOT_ON_THIS_HOST}}],
                      author=author or self.ids["asker"])

    def refused(self, code, *args, **kw):
        with self.assertRaises(ProjectError) as cm:
            self.member_pass(*args, **kw)
        self.assertEqual(cm.exception.code, code)

    def test_ledger_rules(self):
        out, _ = self.ask()
        ask_id = out["ask"]
        self.refused("too_soon", ask_id, self.ids["c"])  # before the lease, never
        p, _a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p:
            self.refused("not_asker", ask_id, self.ids["c"], author=self.ids["b"])
            self.refused("not_member", ask_id, self.ids["asker"])
            self.refused("not_member", ask_id, "employee-nobody")
            self.refused("bad_ask", ask_id, self.ids["c"], reason="gone fishing")
            self.member_pass(ask_id, self.ids["c"])
            self.refused("already_passed", ask_id, self.ids["c"])
        self.assertEqual(self.state(ask_id)["passes"][-1],
                         dict(self.state(ask_id)["passes"][-1], by=self.ids["c"], reason=asks.NOT_ON_THIS_HOST,
                              noted_by=self.ids["asker"]))

    def test_ledger_refuses_final_asks(self):
        answered, _ = self.ask(body="first question")
        closed, _ = self.ask(body="second question")
        with self.ps() as ps:
            ps.append([{"kind": "ask_answer", "body": {"ask": answered["ask"], "body": "here"}}], author=self.ids["b"])
            ps.append([{"kind": "ask_close", "body": {"ask": closed["ask"], "reason": "found it"}}],
                      author=self.ids["asker"])
        p, _a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p:
            self.refused("already_answered", answered["ask"], self.ids["c"])
            self.refused("ask_final", closed["ask"], self.ids["c"])

    def test_ledger_refuses_live_holder(self):
        out, _ = self.ask()
        self.claim_late("c", out["ask"])
        p, _a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p:
            self.refused("held", out["ask"], self.ids["c"])


if __name__ == "__main__":
    unittest.main()
