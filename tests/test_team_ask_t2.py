"""Team ask T2, engine side (Codex t1 R-a, 12-10): the asker's relay client sends each remote member it routes one
leg, records it (ask_leg), and brings back that member's answer or structured pass (channel feature team_ask).
The asker's ledger stays the one truth; a text-only reply is an answer (condition a); only routed members ever get
a leg or the body (condition b)."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from synthetics import asks, channel, projects, sharedstatus
from synthetics.projects import ProjectError

from tests import test_team_ask as t1
from tests.test_team_ask import TeamAskBase
from tests import test_team_ask_offhost as offhost

ROOT = Path(__file__).resolve().parents[1]
OUTSIDER = "employee-" + "e" * 32


class LegTest(TeamAskBase):
    call_pass = t1.EngineFlowTest.call_pass
    at = offhost.OffHostTest.at

    def setUp(self):
        super().setUp()
        for h in ("asker", "b"):  # b has a home on this host; c is remote
            self.assertTrue(sharedstatus.write(self.homes[h]))
        self.asker = self.homes["asker"]

    def out(self, *members):
        return asks.legs_out(self.asker, list(members))

    def leg(self, ask_id, member="c", envelope="env-1", home="asker"):
        return asks.leg_record(self.homes[home], {"project": "synthetics", "ask": ask_id, "member": self.ids[member],
                                                  "envelope_id": envelope})

    def reply(self, ask_id, kind, member="c", **fields):
        return asks.leg_in(self.asker, dict({"project": "synthetics", "ask": ask_id, "member": self.ids[member],
                                             "kind": kind}, **fields))

    # ---- asks-out (condition b) ------------------------------------------------------------------------------
    def test_out_lists_only_routed_remote_members(self):
        out, _ = self.ask(body="Where is the relay key?")
        self.assertEqual(self.out(), [])
        self.assertEqual(self.out(OUTSIDER), [])  # a non-member alias never receives the body
        self.assertEqual(self.out(self.ids["b"]), [])  # b has a home here: the local engine asks it
        rows = self.out(self.ids["c"], OUTSIDER)
        self.assertEqual([(r["ask"], r["member"]) for r in rows], [(out["ask"], self.ids["c"])])
        self.assertIn("Where is the relay key?", rows[0]["body"])
        self.assertEqual(rows[0]["level"], "normal")

    def test_out_skips_other_askers(self):
        with self.ps() as ps:
            ps.grant(self.ids["b"], "post", by="operator")
        self.call("b", "team_ask", {"project": "synthetics", "body": "b asks", "key": "kb"})
        self.assertEqual(self.out(self.ids["c"]), [])

    def test_out_skips_passed_and_legged(self):
        out, _ = self.ask()
        self.assertEqual(self.leg(out["ask"]), "recorded")
        self.assertEqual(self.out(self.ids["c"]), [])
        self.ask(body="second question here")
        p, a = self.at(projects.ASK_ROUTED_CAP_SECONDS + 5)
        with p, a:
            asks.scan(self.asker)  # routed c got no leg on the second ask within the cap: passed leg_failed
        self.assertEqual([r["ask"] for r in self.out(self.ids["c"])], [])

    # ---- ask-leg ---------------------------------------------------------------------------------------------
    def test_leg_recorded_once_and_shields_offhost_pass(self):
        out, _ = self.ask()
        self.assertEqual(self.leg(out["ask"]), "recorded")
        self.assertEqual(self.leg(out["ask"]), "duplicate")
        with self.assertRaises(ProjectError) as cm:
            self.leg(out["ask"], envelope="env-2")
        self.assertEqual(cm.exception.code, "already_legged")
        p, a = self.at(projects.ASK_LEASE_SECONDS * 3)
        with p, a:
            asks.scan(self.asker)
        state = self.state(out["ask"])
        self.assertEqual([x for x in state["passes"] if x["reason"] == asks.NOT_ON_THIS_HOST], [])
        self.assertEqual(state["legs"][self.ids["c"]]["envelope"], "env-1")

    def test_ledger_refuses_offhost_pass_for_legged_member(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        p, a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p, a, self.ps() as ps, self.assertRaises(ProjectError) as cm:
            ps.append([{"kind": "ask_pass", "body": {"ask": out["ask"], "member": self.ids["c"],
                                                     "reason": asks.NOT_ON_THIS_HOST}}], author=self.ids["asker"])
        self.assertEqual(cm.exception.code, "has_leg")

    # ---- r-1 (Codex 12-10): a routed member waits for its leg, up to the cap -----------------------------------
    def offhost_passes(self, ask_id):
        return [(x["by"], x["reason"]) for x in self.state(ask_id)["passes"]]

    def test_routed_member_exempt_before_its_leg(self):
        out, _ = self.ask()
        self.assertEqual(len(self.out(self.ids["c"])), 1)  # the client routes c but has not recorded the leg yet
        p, a = self.at(projects.ASK_LEASE_SECONDS * 3)
        with p, a:
            asks.scan(self.asker)
        self.assertEqual(self.offhost_passes(out["ask"]), [])
        self.assertEqual([r["member"] for r in self.out(self.ids["c"])], [self.ids["c"]])  # still sent later
        self.assertEqual(self.leg(out["ask"]), "recorded")

    def test_unrouted_member_keeps_offhost_pass(self):
        out, _ = self.ask()
        self.assertEqual(self.out(OUTSIDER), [])  # the client routes someone else: c was never on the list
        self.assertEqual(asks.routed_members(self.asker), {OUTSIDER})
        p, a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p, a:
            asks.scan(self.asker)
        self.assertEqual(self.offhost_passes(out["ask"]), [(self.ids["c"], asks.NOT_ON_THIS_HOST)])

    def test_routed_member_without_leg_fails_at_cap(self):
        out, _ = self.ask()
        self.out(self.ids["c"])
        p, a = self.at(projects.ASK_ROUTED_CAP_SECONDS - 60)
        with p, a:
            asks.scan(self.asker)
        self.assertEqual(self.offhost_passes(out["ask"]), [])
        p, a = self.at(projects.ASK_ROUTED_CAP_SECONDS + 5)
        with p, a:
            asks.scan(self.asker)
        self.assertEqual(self.offhost_passes(out["ask"]), [(self.ids["c"], asks.LEG_FAILED)])
        asks.scan(self.homes["b"])
        asks.claim(self.homes["b"])
        self.call_pass("b", out["ask"], "no idea (b)")
        ask = self.state(out["ask"])
        self.assertEqual((ask["state"], ask["closed"]["reason"]), ("closed", "nobody_could_answer"))

    def test_ledger_refuses_early_leg_failed_without_leg(self):
        out, _ = self.ask()
        entry = [{"kind": "ask_pass", "body": {"ask": out["ask"], "member": self.ids["c"],
                                               "reason": asks.LEG_FAILED}}]
        p, a = self.at(projects.ASK_LEASE_SECONDS + 5)
        with p, a, self.ps() as ps, self.assertRaises(ProjectError) as cm:
            ps.append(entry, author=self.ids["asker"])
        self.assertEqual(cm.exception.code, "too_soon")
        p, a = self.at(projects.ASK_ROUTED_CAP_SECONDS + 5)
        with p, a, self.ps() as ps:
            ps.append(entry, author=self.ids["asker"])
        self.assertEqual(self.offhost_passes(out["ask"]), [(self.ids["c"], asks.LEG_FAILED)])

    def test_routed_list_rewritten_only_on_change(self):
        self.out(self.ids["c"])
        row = lambda: json.loads(self.asker.db.execute("SELECT v FROM capture_meta WHERE k=?",
                                                       (asks.ROUTED_KEY,)).fetchone()[0])
        first = row()
        self.assertEqual(first["members"], [self.ids["c"]])
        self.out(self.ids["c"])
        self.assertEqual(row(), first)
        self.out(self.ids["c"], OUTSIDER)
        self.assertEqual(set(row()["members"]), {self.ids["c"], OUTSIDER})

    def test_only_asker_records_legs(self):
        out, _ = self.ask()
        with self.assertRaises(ProjectError) as cm:
            self.leg(out["ask"], home="b")
        self.assertEqual(cm.exception.code, "not_asker")

    def test_leg_needs_member_and_envelope(self):
        out, _ = self.ask()
        with self.assertRaises(ProjectError) as cm:
            asks.leg_record(self.asker, {"project": "synthetics", "ask": out["ask"], "member": OUTSIDER,
                                         "envelope_id": "e"})
        self.assertEqual(cm.exception.code, "not_member")
        with self.assertRaises(ProjectError) as cm:
            self.leg(out["ask"], envelope=None)
        self.assertEqual(cm.exception.code, "bad_ask")

    def test_leg_on_ended_ask_is_final(self):
        out, _ = self.ask()
        self.call("asker", "team_close", {"project": "synthetics", "ask": out["ask"], "reason": "found it",
                                         "key": "close-1"})
        self.assertEqual(self.leg(out["ask"]), "final")
        self.assertEqual(self.state(out["ask"])["legs"], {})

    # ---- ask-in ----------------------------------------------------------------------------------------------
    def test_remote_answer_answers_asker(self):
        out, work_id = self.ask()
        self.leg(out["ask"])
        self.assertEqual(self.reply(out["ask"], "answer", body="In the keychain."), "recorded")
        self.assertEqual(self.reply(out["ask"], "answer", body="In the keychain."), "duplicate")
        ask = self.state(out["ask"])
        self.assertEqual((ask["state"], ask["answer"]["by"], ask["answer"]["noted_by"]),
                         ("answered", self.ids["c"], self.ids["asker"]))
        asks.scan(self.asker)
        q = self.asker._get("questions", out["question_id"])
        self.assertEqual((q["status"], q["team_outcome"]), ("answered", "answered"))
        event = self.asker._get("events", q["answer_event_id"])
        self.assertEqual(event["sender"], self.ids["c"])
        self.assertIn("In the keychain.", event["body"])
        self.assertEqual(self.asker._get("works", work_id)["status"], "ready")

    def test_second_answer_is_late(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        self.reply(out["ask"], "answer", body="first")
        self.assertEqual(self.reply(out["ask"], "answer", body="second"), "late")
        self.assertEqual(self.state(out["ask"])["answer"]["body"], "first")

    def test_remote_answer_taken_over_local_claim(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        asks.scan(self.homes["b"])
        self.assertEqual(asks.claim(self.homes["b"]), [("synthetics", out["ask"])])
        self.assertEqual(self.reply(out["ask"], "answer", body="remote first"), "recorded")
        with self.assertRaises(Exception) as cm:
            self.call("b", "team_answer", {"project": "synthetics", "ask": out["ask"], "body": "local late",
                                           "key": "ans-late"})
        self.assertIn("already_answered", str(cm.exception))
        self.assertEqual(self.state(out["ask"])["answer"]["by"], self.ids["c"])

    def test_remote_pass_counts_toward_nobody(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        self.assertEqual(self.reply(out["ask"], "pass", reason="not my area"), "recorded")
        self.assertEqual(self.reply(out["ask"], "pass", reason="not my area"), "duplicate")
        asks.scan(self.homes["b"])
        asks.claim(self.homes["b"])
        self.call_pass("b", out["ask"], "no idea (b)")
        ask = self.state(out["ask"])
        self.assertEqual((ask["state"], ask["closed"]["reason"]), ("closed", "nobody_could_answer"))
        asks.scan(self.asker)
        q = self.asker._get("questions", out["question_id"])
        self.assertIn("%s: not my area" % self.ids["c"], self.asker._get("events", q["answer_event_id"])["body"])

    def test_failed_leg_passes_with_leg_failed(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        self.assertEqual(self.reply(out["ask"], "failed"), "recorded")
        self.assertEqual([(p["by"], p["reason"]) for p in self.state(out["ask"])["passes"]],
                         [(self.ids["c"], asks.LEG_FAILED)])
        self.assertEqual(self.reply(out["ask"], "answer", body="too late"), "late")

    def test_reply_needs_a_leg_and_text(self):
        out, _ = self.ask()
        with self.assertRaises(ProjectError) as cm:
            self.reply(out["ask"], "answer", body="unasked")
        self.assertEqual(cm.exception.code, "no_leg")
        self.leg(out["ask"])
        for kind, fields in (("answer", {}), ("pass", {"reason": "  "})):
            with self.assertRaises(ProjectError) as cm:
                self.reply(out["ask"], kind, **fields)
            self.assertEqual(cm.exception.code, "bad_ask")
        with self.assertRaises(ValueError):
            self.reply(out["ask"], "claim")
        self.assertEqual(self.state(out["ask"])["state"], "open")

    def test_only_asker_notes_replies(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        with self.ps() as ps, self.assertRaises(ProjectError) as cm:
            ps.append([{"kind": "ask_answer", "body": {"ask": out["ask"], "member": self.ids["c"], "body": "x"}}],
                      author=self.ids["b"])
        self.assertEqual(cm.exception.code, "not_asker")

    # ---- stand-down (ended lines) ----------------------------------------------------------------------------
    def test_ended_legs_listed_until_handled(self):
        out, _ = self.ask()
        self.leg(out["ask"])
        with self.assertRaises(ProjectError) as cm:
            asks.leg_record(self.asker, {"project": "synthetics", "ask": out["ask"], "member": self.ids["c"],
                                         "handled": True})
        self.assertEqual(cm.exception.code, "bad_ask")  # still open: nothing to stand down
        asks.scan(self.homes["b"])
        asks.claim(self.homes["b"])
        self.call("b", "team_answer", {"project": "synthetics", "ask": out["ask"], "body": "local answer",
                                       "key": "ans-b"})
        rows = self.out(self.ids["c"])
        self.assertEqual([(r["member"], r["ended"], r["envelope"]) for r in rows],
                         [(self.ids["c"], "answered", "env-1")])
        handled = {"project": "synthetics", "ask": out["ask"], "member": self.ids["c"], "handled": True}
        self.assertEqual(asks.leg_record(self.asker, handled), "recorded")
        self.assertEqual(asks.leg_record(self.asker, handled), "duplicate")
        self.assertEqual(self.out(self.ids["c"]), [])


class LegCLITest(TeamAskBase):
    """The three commands through the real CLI with a keyed channel on the asker's home."""

    def setUp(self):
        super().setUp()
        self.assertTrue(sharedstatus.write(self.homes["asker"]))
        self.key = self.root / "relay.key"
        self.key.write_text("r" * 40 + "\n")
        self.key.chmod(0o600)
        self.env = {k: v for k, v in os.environ.items() if k != "SYNTHETICS_SESSION_RUN"}
        self.env["PYTHONPATH"] = str(ROOT)
        out = self.cli("channel", "register", "relay", "--source-prefix", "relay:", "--key-file", str(self.key))
        self.assertEqual(out.returncode, 0, out.stderr)

    def cli(self, *args, stdin=None):
        return subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.root / "asker")] + list(args),
                              input=stdin, capture_output=True, text=True, env=self.env, timeout=60)

    def contract(self, command, *args, lines=None):
        stdin = "".join(json.dumps(item) + "\n" for item in lines) if lines is not None else None
        out = self.cli("channel", command, "--key-file", str(self.key), *args, stdin=stdin)
        return out.returncode, [json.loads(t) for t in out.stdout.splitlines() if t.strip()]

    def test_feature_listed(self):
        self.assertIn("team_ask", channel.FEATURES)
        out = self.cli("channel", "version")
        self.assertIn("team_ask", json.loads(out.stdout)["features"])

    def test_asks_out_needs_members(self):
        self.ask()
        for args in ((), ("--member", "david")):
            rc, rows = self.contract("asks-out", *args)
            self.assertEqual((rc, rows[0]["result"], rows[0]["error"]["code"]), (0, "rejected", "bad_line"))

    def test_round_trip(self):
        out, _ = self.ask(body="Which tenant is ours?")
        rc, rows = self.contract("asks-out", "--member", self.ids["c"], "--member", self.ids["b"])
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(r["member"] for r in rows), sorted([self.ids["b"], self.ids["c"]]))  # b: no status
        self.assertTrue(all(r["v"] == 1 and "Which tenant is ours?" in r["body"] for r in rows))
        base = {"v": 1, "project": "synthetics", "ask": out["ask"], "member": self.ids["c"]}
        rc, rows = self.contract("ask-leg", lines=[dict(base, envelope_id="env-9"), dict(base, envelope_id="env-9"),
                                                   {"v": 1, "project": "nope", "ask": "x", "member": self.ids["c"],
                                                    "envelope_id": "e"}, "junk"])
        self.assertEqual([r["result"] for r in rows], ["recorded", "duplicate", "rejected", "rejected"])
        self.assertEqual(rows[2]["error"]["code"], "unknown_message")
        self.assertEqual(rows[3]["error"]["code"], "bad_line")
        rc, rows = self.contract("ask-in", lines=[dict(base, kind="answer", body="tenant acme"),
                                                  dict(base, kind="answer", body="tenant other"),
                                                  dict(base, member=self.ids["b"], kind="answer", body="b")])
        self.assertEqual([r["result"] for r in rows], ["recorded", "late", "rejected"])
        self.assertEqual((rows[2]["error"]["code"], rows[2]["error"]["reason"]), ("invalid_state", "no_leg"))
        rc, rows = self.contract("asks-out", "--member", self.ids["c"])
        self.assertEqual([(r["member"], r["ended"]) for r in rows], [(self.ids["c"], "answered")])

    def test_refused_in_session(self):
        env = dict(self.env, SYNTHETICS_SESSION_RUN="run-x")
        out = subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.root / "asker"), "channel",
                              "asks-out", "--key-file", str(self.key), "--member", self.ids["c"]],
                             capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(out.returncode, 2)
        self.assertEqual(json.loads(out.stdout)["error"]["code"], "in_session")


class MemberLegTest(TeamAskBase):
    """A remote member's home (c): the leg arrives on its relay channel, c passes it structurally or replies."""

    def setUp(self):
        super().setUp()
        self.key = self.root / "relay-c.key"
        self.key.write_text("m" * 40 + "\n")
        self.key.chmod(0o600)
        self.env = {k: v for k, v in os.environ.items() if k != "SYNTHETICS_SESSION_RUN"}
        self.env["PYTHONPATH"] = str(ROOT)
        self.c = self.homes["c"]
        out = self.cli("channel", "register", "relay", "--source-prefix", "relay:", "--key-file", str(self.key),
                       "--route", self.ids["asker"])
        self.assertEqual(out.returncode, 0, out.stderr)

    def cli(self, *args, stdin=None):  # noqa: F811 - c's home, not the asker's
        return subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.root / "c")] + list(args),
                              input=stdin, capture_output=True, text=True, env=self.env, timeout=60)

    contract = LegCLITest.contract

    def leg_line(self, **over):
        item = {"v": 1, "kind": "message", "external_id": "env-1", "sender": self.ids["asker"], "source": "relay:acme",
                "body": "Team ask pm-1 ... Which tenant?",
                "team_ask": {"project": "synthetics", "ask": "pm-1", "asker": self.ids["asker"]}}
        item.update(over)
        return item

    def feed_leg(self):
        rc, rows = self.contract("inbound", lines=[self.leg_line()])
        self.assertEqual(rows[0]["result"], "accepted", rows)
        return rows[0]["event_id"]

    def test_inbound_leg_carries_team_leg(self):
        event_id = self.feed_leg()
        self.assertEqual(self.c._get("events", event_id)["team_leg"],
                         {"project": "synthetics", "ask": "pm-1", "asker": self.ids["asker"]})
        rc, rows = self.contract("inbound", lines=[self.leg_line()])
        self.assertEqual((rows[0]["result"], rows[0]["event_id"]), ("duplicate", event_id))

    def test_inbound_leg_shape_refused(self):
        bad = [self.leg_line(external_id="e2", team_ask={"project": "synthetics", "ask": "pm-1",
                                                         "asker": self.ids["b"]}),
               self.leg_line(external_id="e3", team_ask={"project": "synthetics", "ask": "pm-1"}),
               self.leg_line(external_id="e4", team_ask="pm-1"),
               self.leg_line(external_id="e5", question_id="question-" + "0" * 32)]
        rc, rows = self.contract("inbound", lines=bad)
        self.assertEqual([(r["result"], r["error"]["code"]) for r in rows], [("rejected", "bad_line")] * 4)
        # A leg is never an answer, even to a real open question c asked the asker.
        q = self.c.question_ask(self.ids["asker"], "c asks the asker", key="q1")
        rc, rows = self.contract("inbound", lines=[self.leg_line(external_id="e6", question_id=q["id"])])
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "bad_line"))
        self.assertEqual(self.c._get("questions", q["id"])["status"], "open")

    def test_structured_pass_reaches_pending_view(self):
        event_id = self.feed_leg()
        out = self.call("c", "team_pass", {"event": event_id, "reason": "not my area", "key": "p1"})
        self.assertEqual(out["team_pass"], {"project": "synthetics", "ask": "pm-1"})
        rc, rows = self.contract("pending")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["kind"], row["to"], row["body"], row["in_reply_to"], row["team_pass"]),
                         ("team_pass", self.ids["asker"], "not my area", event_id,
                          {"project": "synthetics", "ask": "pm-1"}))

    def test_text_reply_stays_a_message(self):
        event_id = self.feed_leg()
        self.c.message_send(self.ids["asker"], "pass: I don't know", key="r1", in_reply_to=event_id)
        rc, rows = self.contract("pending")
        self.assertEqual([(r["kind"], "team_pass" in r) for r in rows], [("message", False)])  # condition a

    def test_team_pass_arguments(self):
        event_id = self.feed_leg()
        plain = self.c.feed("david", "hello", source="manual", external_id="x1")["id"]
        for args, word in (({"event": plain, "reason": "r", "key": "k1"}, "not a team ask leg"),
                           ({"event": event_id, "project": "synthetics", "reason": "r", "key": "k2"}, "not both"),
                           ({"reason": "r", "key": "k3"}, "project is required"),
                           ({"event": event_id, "reason": "x" * 301, "key": "k4"}, "over 300")):
            with self.assertRaises(Exception) as cm:
                self.call("c", "team_pass", args)
            self.assertIn(word, str(cm.exception))

    def test_leg_handled_consumes_unstarted_leg(self):
        event_id = self.feed_leg()
        args = ("--source", "relay:acme", "--external-id", "env-1")
        rc, rows = self.contract("leg-handled", *args)
        self.assertEqual((rc, rows[0]["event_id"], rows[0]["result"]), (0, event_id, "settled"))
        self.assertEqual(self.c.event_pending(limit=10), [])
        rc, rows = self.contract("leg-handled", *args)
        self.assertEqual(rows[0]["result"], "late")
        rc, rows = self.contract("leg-handled", "--source", "relay:acme", "--external-id", "nope")
        self.assertEqual(rows[0]["error"]["code"], "unknown_message")
        rc, rows = self.contract("inbound", lines=[self.leg_line(external_id="plain", team_ask=None)])
        rc, rows = self.contract("leg-handled", "--source", "relay:acme", "--external-id", "plain")
        self.assertEqual(rows[0]["error"]["code"], "invalid_state")
        rc, rows = self.contract("leg-handled", "--source", "desk:x", "--external-id", "env-1")
        self.assertEqual(rows[0]["error"]["code"], "source_not_allowed")


if __name__ == "__main__":
    unittest.main()
