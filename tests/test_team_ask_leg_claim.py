"""Claim C2b, engine side (Codex e3, 12-10): a remote member's relay client claims its leg from the asker BEFORE
feeding it. The asker's home notes that claim in the project log for the member (ask_claim with body member), so a
local member waits while it is live, and a remote member waits while a local one holds the ask. Channel command
`ask-claim-in` (feature ask_leg_claim) answers granted | held_by | final."""
import json

from synthetics import asks, channel, projects, sharedstatus
from synthetics.projects import ProjectError

from tests import test_team_ask_offhost as offhost
from tests.test_team_ask import TeamAskBase
from tests.test_team_ask_t2 import LegCLITest


class LegClaimTest(TeamAskBase):
    at = offhost.OffHostTest.at

    def setUp(self):
        super().setUp()
        for h in ("asker", "b"):  # b has a home on this host; c is remote
            self.assertTrue(sharedstatus.write(self.homes[h]))
        self.asker = self.homes["asker"]

    def leg(self, ask_id, member="c", envelope="env-1"):
        return asks.leg_record(self.asker, {"project": "synthetics", "ask": ask_id, "member": self.ids[member],
                                            "envelope_id": envelope})

    def claim_in(self, ask_id, member="c"):
        return asks.leg_claim(self.asker, {"project": "synthetics", "ask": ask_id, "member": self.ids[member]})

    def test_granted_claim_holds_the_ask_for_the_remote_member(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        got = self.claim_in(out["ask"])
        self.assertEqual(got["result"], "granted")
        state = self.state(out["ask"])
        self.assertEqual((state["state"], state["holder"], state["lease_until"]),
                         ("claimed", self.ids["c"], got["lease_until"]))
        self.assertEqual(self.claim_in(out["ask"]), got)   # a repeat while it holds: granted again, same lease

    def test_local_member_waits_while_the_remote_member_holds(self):
        # The T2 window closed: b's input stays held, and b's own claim is refused, while c holds.
        out, _ = self.ask()
        self.leg(out["ask"])
        self.claim_in(out["ask"])
        asks.scan(self.homes["b"])
        self.assertEqual(asks.claim(self.homes["b"]), [])
        (event,) = asks._pending_inputs(self.homes["b"])
        self.assertTrue(asks.held(self.homes["b"], event))

    def test_remote_member_waits_while_a_local_member_holds(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        asks.scan(self.homes["b"])
        self.assertEqual(asks.claim(self.homes["b"]), [("synthetics", out["ask"])])
        got = self.claim_in(out["ask"])
        self.assertEqual(got["result"], "held_by")
        self.assertEqual(got["held_by"]["employee"], self.ids["b"])
        self.assertEqual(got["held_by"]["until"], self.state(out["ask"])["lease_until"])
        self.assertEqual(self.state(out["ask"])["holder"], self.ids["b"])

    def test_after_the_local_lease_ends_the_remote_member_is_granted(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        asks.scan(self.homes["b"])
        asks.claim(self.homes["b"])
        p, a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p, a:
            got = self.claim_in(out["ask"])
            self.assertEqual(got["result"], "granted")
            self.assertEqual(self.state(out["ask"])["holder"], self.ids["c"])

    def test_remote_pass_releases_its_claim(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        self.claim_in(out["ask"])
        asks.leg_in(self.asker, {"project": "synthetics", "ask": out["ask"], "member": self.ids["c"],
                                 "kind": "pass", "reason": "no idea"})
        state = self.state(out["ask"])
        self.assertEqual((state["state"], state["holder"]), ("open", None))
        self.assertEqual(self.claim_in(out["ask"]), {"result": "final", "state": "passed"})

    def test_ended_ask_is_final(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        asks.leg_in(self.asker, {"project": "synthetics", "ask": out["ask"], "member": self.ids["c"],
                                 "kind": "answer", "body": "here"})
        self.assertEqual(self.claim_in(out["ask"]), {"result": "final", "state": "answered"})

    def test_claim_needs_a_leg(self):
        out, _ = self.ask()
        with self.assertRaises(ProjectError) as cm:
            self.claim_in(out["ask"])
        self.assertEqual(cm.exception.code, "no_leg")

    def test_only_the_asker_takes_leg_claims(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        self.claim_in(out["ask"])          # c holds: another home must still refuse, not answer "granted" from it
        with self.assertRaises(ValueError) as cm:
            asks.leg_claim(self.homes["b"], {"project": "synthetics", "ask": out["ask"], "member": self.ids["c"]})
        self.assertNotIsInstance(cm.exception, ProjectError)
        self.assertIn("did not ask", str(cm.exception))
        with self.ps() as ps, self.assertRaises(ProjectError) as cm:
            ps.append([{"kind": "ask_claim", "body": {"ask": out["ask"], "member": self.ids["c"]}}],
                      author=self.ids["b"])
        self.assertEqual(cm.exception.code, "not_asker")

    def test_unknown_ask(self):
        with self.assertRaises(LookupError):
            asks.leg_claim(self.asker, {"project": "synthetics", "ask": "ask-nope", "member": self.ids["c"]})


class LegClaimCLITest(LegCLITest):
    def test_feature_listed(self):
        self.assertIn("ask_leg_claim", channel.FEATURES)
        out = self.cli("channel", "version")
        self.assertIn("ask_leg_claim", json.loads(out.stdout)["features"])

    def test_asks_out_needs_members(self):
        pass   # covered by LegCLITest

    def test_round_trip(self):
        out, _ = self.ask(body="Which tenant is ours?")
        base = {"v": 1, "project": "synthetics", "ask": out["ask"], "member": self.ids["c"]}
        rc, rows = self.contract("ask-leg", lines=[dict(base, envelope_id="env-9")])
        self.assertEqual(rows[0]["result"], "recorded")
        rc, rows = self.contract("ask-claim-in", lines=[base, dict(base, ask="ask-nope"),
                                                        dict(base, member=self.ids["b"]), "junk"])
        self.assertEqual(rc, 0)
        self.assertEqual([r["result"] for r in rows], ["granted", "rejected", "rejected", "rejected"])
        self.assertTrue(rows[0]["lease_until"])
        self.assertEqual((rows[0]["member"], rows[0]["error"]), (self.ids["c"], None))
        self.assertEqual(rows[1]["error"]["code"], "unknown_message")
        self.assertEqual((rows[2]["error"]["code"], rows[2]["error"]["reason"]), ("invalid_state", "no_leg"))
        self.assertEqual(rows[3]["error"]["code"], "bad_line")

    def test_refused_in_session(self):
        pass   # covered by LegCLITest
