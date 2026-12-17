"""Claim C2 ("who's on it" across hosts), engine side: the coordinator home (claims_via) keeps the one ledger for a
company's human requests; a follow-up on another host waits in its outbox (awaiting_claim) until the coordinator
answers granted or held_by. The relay client carries the steps (synthetics-relay kind `claim`); here the client is
played by direct calls, plus one contract round trip on the CLI.

P0 §5 and §7 (cross-host), Codex c5, and his C2 items from the C1 GO (event-3a06a8fd): (2) a same-key retry never
holds or hops twice; (3) two managers both addressed -> the client's setup must name claims_via (relay side).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from synthetics import channel
from synthetics import requestclaims as rc
from synthetics.store import ChannelError, Store
from tests.humans_fixture import write_host_humans

KEY = b"t" * 64
DESK = b"d" * 64
ROOT = Path(__file__).resolve().parents[1]


class RemoteBase(unittest.TestCase):
    """Host A holds home a (the coordinator) and a2 (its colleague); host B holds home b."""

    HOSTS = {"a": "hostA", "a2": "hostA", "b": "hostB"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.homes = {}
        for name, host in self.HOSTS.items():
            store = Store(self.root / host / name)
            store.initialize(name.capitalize(), "maintainer")
            write_host_humans(store.home)
            store.channel_register("telegram", Store.credential_hash(KEY), ["telegram:"], "test", routes=["david"])
            store.channel_register("codex-desktop", Store.credential_hash(DESK), ["codex-desktop:"], "test")
            store.channel_register("relay", Store.credential_hash(b"r" * 64), ["relay:"], "test")
            self.homes[name] = store
        self.ids = {n: s.identity()["id"] for n, s in self.homes.items()}
        from synthetics import sharedstatus
        for name in ("a", "a2"):
            self.assertTrue(sharedstatus.write(self.homes[name]))
        self.coord = self.ids["a"]

    def tearDown(self):
        for s in self.homes.values():
            s.close()
        self.tmp.cleanup()

    def via(self, homes=("a", "a2", "b"), employee="coord"):
        for h in homes:
            rc.set_via(self.homes[h], self.coord if employee == "coord" else employee)

    def feed(self, home, body="Please check the nightly build", ext="m1", source="telegram:1", at=None,
             sender="david"):
        cred = DESK if source.startswith("codex-desktop:") else KEY
        return self.homes[home].feed(sender, body, source=source, external_id=ext, credential=cred,
                                     occurred_at=at)

    def session(self, home, events):
        store = self.homes[home]
        run = store.run_begin(event_ids=[e["id"] for e in events])["id"]
        return Store(store.home, run_id=run), run

    def send(self, home, events, to="david", reply=None, body="On it.", key=None):
        bound, run = self.session(home, events)
        try:
            return bound.message_send(to, body, key=key or uuid.uuid4().hex, in_reply_to=reply)
        finally:
            bound.close()
            self.homes[home].run_finish(run, "t")

    def pending_ids(self, home):
        return [m["message_id"] for m in self.homes[home].channel_pending(KEY)]

    def message(self, home, mid):
        return self.homes[home]._get("messages", mid)

    def hop(self, member, coordinator="a"):
        """What the relay client does for one held row: claims-out on the member, claim-in on the coordinator,
        claim-result back on the member. Returns (claim line, coordinator answer, member result)."""
        lines = rc.claims_out(self.homes[member])
        self.assertEqual(len(lines), 1, lines)
        line = lines[0]
        answer = rc.claim_in(self.homes[coordinator], dict(
            {k: line[k] for k in ("k1", "k2", "at") if line.get(k)}, v=1, claimant=self.ids[member],
            ref=line["message_id"]))
        result = dict(v=1, message_id=line["message_id"], result=answer["result"])
        if answer.get("held_by"):
            result["held_by"] = answer["held_by"]
        return line, answer, rc.claim_result(self.homes[member], result)


class ViaTest(RemoteBase):
    def test_via_is_kept_and_says_whether_the_coordinator_is_here(self):
        self.assertIsNone(rc.via(self.homes["b"]))
        self.assertEqual(rc.set_via(self.homes["b"], self.coord), {"claims_via": self.coord, "here": False})
        self.assertEqual(rc.set_via(self.homes["a2"], self.coord), {"claims_via": self.coord, "here": True})
        self.assertEqual(rc.set_via(self.homes["a"], self.coord), {"claims_via": self.coord, "here": True})
        self.assertEqual(rc.via(self.homes["b"]), self.coord)
        self.assertEqual(rc.set_via(self.homes["b"], None), {"claims_via": None, "here": False})
        self.assertIsNone(rc.via(self.homes["b"]))

    def test_via_must_be_an_employee_id(self):
        for bad in ("codex-manager", "employee-1", self.coord + "\n", ""):
            with self.assertRaises(ValueError):
                rc.set_via(self.homes["b"], bad)


class HoldTest(RemoteBase):
    def test_without_claims_via_nothing_is_held(self):
        ev = self.feed("b")
        sent = self.send("b", [ev], reply=ev["id"])
        self.assertNotIn("awaiting_claim", sent)
        self.assertEqual(self.pending_ids("b"), [sent["id"]])
        self.assertEqual(rc.claims_out(self.homes["b"]), [])

    def test_remote_coordinator_holds_any_follow_up_to_a_human_request(self):
        # e1: only the coordinator knows whether another host got it, so even an unshared request hops.
        self.via()
        ev = self.feed("b")
        sent = self.send("b", [ev], reply=ev["id"])
        self.assertEqual(self.pending_ids("b"), [])
        with self.assertRaises(ChannelError) as cm:
            self.homes["b"].channel_claim(KEY, sent["id"])
        self.assertEqual(cm.exception.code, "invalid_state")
        [line] = rc.claims_out(self.homes["b"])
        self.assertEqual(line["message_id"], sent["id"])
        k1, k2 = rc.keys(ev)
        self.assertEqual((line["k1"], line["k2"]), (k1, k2))
        self.assertNotIn("body", line)
        self.assertNotIn("On it", json.dumps(line))

    def test_route_b_to_the_sender_is_held_too(self):
        self.via()
        ev = self.feed("b")
        self.send("b", [ev])
        self.assertEqual(len(rc.claims_out(self.homes["b"])), 1)

    def test_news_to_a_colleague_is_never_held(self):
        self.via()
        ev = self.feed("b")
        self.send("b", [ev], to=self.ids["a"], reply=ev["id"])
        self.assertEqual(rc.claims_out(self.homes["b"]), [])

    def test_a_message_with_no_request_is_never_held(self):
        self.via()
        ev = self.feed("b")
        self.send("b", [], to="david")
        self.assertEqual(rc.claims_out(self.homes["b"]), [])
        self.assertTrue(ev)

    def test_same_key_retry_holds_once(self):
        # Codex C2 item 2: the gate runs before _once; a keyed retry returns the queued row, never a second hold.
        self.via()
        ev = self.feed("b")
        first = self.send("b", [ev], reply=ev["id"], key="k-retry")
        again = self.send("b", [ev], reply=ev["id"], key="k-retry")
        self.assertEqual(first["id"], again["id"])
        self.assertEqual([l["message_id"] for l in rc.claims_out(self.homes["b"])], [first["id"]])

    def test_coordinator_host_never_holds(self):
        self.via()
        ev = self.feed("a2")
        sent = self.send("a2", [ev], reply=ev["id"])
        self.assertEqual(self.pending_ids("a2"), [sent["id"]])
        self.assertEqual(rc.claims_out(self.homes["a2"]), [])


class CoordinatorTest(RemoteBase):
    def test_remote_claim_first_is_granted_then_the_local_send_is_refused(self):
        self.via()
        ea, eb = self.feed("a"), self.feed("b")
        sent = self.send("b", [eb], reply=eb["id"])
        _line, answer, result = self.hop("b")
        self.assertEqual(answer["result"], "granted")
        self.assertEqual(result["result"], "granted")
        self.assertEqual(self.pending_ids("b"), [sent["id"]])
        self.assertNotIn("awaiting_claim", self.message("b", sent["id"]) or {})
        with self.assertRaises(rc.ClaimHeld) as cm:
            self.send("a", [ea], reply=ea["id"])
        self.assertEqual(cm.exception.held_by["employee"], self.ids["b"])
        self.assertEqual(self.pending_ids("a"), [])

    def test_local_follow_up_first_holds_the_remote_one(self):
        # e2: the coordinator's own unshared follow-up is recorded, so B's later claim is held, not granted.
        self.via()
        ea, eb = self.feed("a"), self.feed("b")
        mine = self.send("a", [ea], reply=ea["id"])
        self.assertEqual(self.pending_ids("a"), [mine["id"]])
        theirs = self.send("b", [eb], reply=eb["id"])
        _line, answer, result = self.hop("b")
        self.assertEqual(answer["result"], "held_by")
        self.assertEqual(answer["held_by"]["employee"], self.ids["a"])
        self.assertEqual(answer["held_by"]["state"], "followed_up")
        self.assertEqual(result["result"], "cancelled")
        row = self.message("b", theirs["id"])
        self.assertEqual(row["cancelled"]["reason"], "held_by")
        self.assertEqual(row["cancelled"]["holder"], self.ids["a"])
        self.assertEqual(self.pending_ids("b"), [])
        self.assertEqual(rc.claims_out(self.homes["b"]), [])
        notices = [e for e in self.homes["b"].event_pending() if e.get("kind") == "claim_held"]
        self.assertEqual(len(notices), 1)
        # B's host has no roster entry for A, so the notice names A by ID (the coordinator's answer has no names).
        self.assertIn(self.ids["a"] + " is on it", notices[0]["body"])
        self.assertIn(theirs["id"], notices[0]["body"])

    def test_held_by_records_the_stand_down_and_the_holder_on_the_member_host(self):
        self.via()
        ea, eb = self.feed("a"), self.feed("b")
        self.send("a", [ea], reply=ea["id"])
        self.send("b", [eb], reply=eb["id"])
        self.hop("b")
        conn = rc.connect(self.homes["b"].home)
        try:
            req = rc.request_of(conn, self.ids["b"], eb["id"])[0]
            st = rc.state(conn, req)
        finally:
            conn.close()
        self.assertEqual(st["holder"], self.ids["a"])
        self.assertIn(self.ids["b"], st["stood_down"])

    def test_remote_seen_makes_the_request_shared_at_the_coordinator(self):
        self.via()
        ea, eb = self.feed("a"), self.feed("b")
        self.send("b", [eb], reply=eb["id"])
        self.hop("b")
        conn = rc.connect(self.homes["a"].home)
        try:
            st = rc.state(conn, rc.request_of(conn, self.ids["a"], ea["id"])[0])
        finally:
            conn.close()
        self.assertTrue(st["shared"])
        self.assertEqual((st["holder"], st["state"]), (self.ids["b"], "followed_up"))

    def test_k2_matches_across_hosts_within_the_window(self):
        self.via()
        # Keep both events in the past but inside the seven-day retention period.
        t = datetime.now(timezone.utc) - timedelta(hours=1)
        ea = self.feed("a", ext="tg-1", at=t.isoformat())
        eb = self.feed("b", ext="desk-9", source="codex-desktop:x", at=(t + timedelta(minutes=4)).isoformat())
        self.send("a", [ea], reply=ea["id"])
        self.send("b", [eb], reply=eb["id"])
        _line, answer, _result = self.hop("b")
        self.assertEqual(answer["result"], "held_by")

    def test_outside_the_window_is_another_request(self):
        self.via()
        t = datetime.now(timezone.utc) - timedelta(hours=1)
        ea = self.feed("a", ext="tg-1", at=t.isoformat())
        eb = self.feed("b", ext="desk-9", source="codex-desktop:x", at=(t + timedelta(minutes=11)).isoformat())
        self.send("a", [ea], reply=ea["id"])
        self.send("b", [eb], reply=eb["id"])
        _line, answer, _result = self.hop("b")
        self.assertEqual(answer["result"], "granted")

    def test_crossing_claims_one_winner(self):
        # Two remote claims for the same message reach the coordinator: the first is granted, the second held.
        self.via()
        eb = self.feed("b")
        self.send("b", [eb], reply=eb["id"])
        [line] = rc.claims_out(self.homes["b"])
        other = "employee-" + "c" * 32
        base = {k: line[k] for k in ("k1", "k2", "at")}
        first = rc.claim_in(self.homes["a"], dict(base, v=1, claimant=other, ref="message-" + "1" * 32))
        second = rc.claim_in(self.homes["a"], dict(base, v=1, claimant=self.ids["b"], ref=line["message_id"]))
        self.assertEqual(first["result"], "granted")
        self.assertEqual((second["result"], second["held_by"]["employee"]), ("held_by", other))

    def test_a_repeated_claim_is_answered_the_same(self):
        self.via()
        eb = self.feed("b")
        self.send("b", [eb], reply=eb["id"])
        [line] = rc.claims_out(self.homes["b"])
        item = dict({k: line[k] for k in ("k1", "k2", "at")}, v=1, claimant=self.ids["b"], ref=line["message_id"])
        self.assertEqual(rc.claim_in(self.homes["a"], item)["result"], "granted")
        self.assertEqual(rc.claim_in(self.homes["a"], item)["result"], "granted")

    def test_claim_in_refuses_bad_lines(self):
        self.via()
        good = {"v": 1, "claimant": self.ids["b"], "ref": "message-" + "2" * 32, "k1": "1" * 64,
                "at": "2026-12-10T08:00:00.000000Z"}
        for bad in (dict(good, claimant="vesper"), dict(good, k1="x"), {k: v for k, v in good.items() if k != "k1"},
                    dict(good, at="yesterday"), dict(good, ref="m-1"), dict(good, claimant=self.ids["a"])):
            with self.assertRaises(ValueError):
                rc.claim_in(self.homes["a"], bad)

    def test_only_the_coordinator_takes_claim_in(self):
        self.via()
        good = {"v": 1, "claimant": self.ids["a"], "ref": "message-" + "2" * 32, "k1": "1" * 64,
                "at": "2026-12-10T08:00:00.000000Z"}
        with self.assertRaises(ValueError):
            rc.claim_in(self.homes["b"], good)


class CrossHostHandOffTest(RemoteBase):
    """e4 (Codex 12-10): hand-off between hosts is out of C2; it is refused clearly, never recorded locally only."""

    def ledger(self, home, event):
        conn = rc.connect(self.homes[home].home)
        try:
            req = rc.request_of(conn, self.ids[home], event["id"])[0]
            st = rc.state(conn, req)
            st["handed_off"] = conn.execute("SELECT COUNT(*) FROM log WHERE req=? AND what='hand_off'",
                                            (req,)).fetchone()[0]
            return st
        finally:
            conn.close()

    def refused(self, home, event, to):
        before = self.ledger(home, event)
        with self.assertRaises(ValueError) as cm:
            rc.tool_hand_off(self.homes[home], event["id"], to)
        self.assertIn("hand-off across hosts isn't supported yet", str(cm.exception))
        after = self.ledger(home, event)
        self.assertEqual((after["holder"], after["handed_off"]), (before["holder"], before["handed_off"]))
        return str(cm.exception)

    def test_remote_holder_seen_from_the_member_host(self):
        self.via()
        ea, eb = self.feed("a"), self.feed("b")
        self.send("a", [ea], reply=ea["id"])
        self.send("b", [eb], reply=eb["id"])
        self.hop("b")                                   # held_by a: b's ledger now names a, on another host
        self.assertIn("The holder is on another host", self.refused("b", eb, self.ids["a"]))

    def test_remote_holder_seen_from_the_coordinator_host(self):
        self.via()
        ea, eb = self.feed("a"), self.feed("b")
        self.send("b", [eb], reply=eb["id"])
        self.hop("b")                                   # b holds, in a's ledger
        self.assertIn("The holder is on another host", self.refused("a", ea, self.ids["a2"]))

    def test_holder_on_a_member_host_cannot_hand_off_even_to_its_neighbour(self):
        self.via()
        eb = self.feed("b")
        self.send("b", [eb], reply=eb["id"])
        self.hop("b")                                   # granted: b holds here, but the ledger is a's
        self.assertIn("kept on another host", self.refused("b", eb, self.ids["a2"]))

    def test_coordinator_holder_cannot_hand_off_to_a_remote_employee(self):
        self.via()
        ea, _eb = self.feed("a"), self.feed("b")
        self.send("a", [ea], reply=ea["id"])
        self.assertIn(self.ids["b"] + " is on another host", self.refused("a", ea, self.ids["b"]))

    def test_hand_off_on_the_coordinator_host_still_works(self):
        self.via()
        ea, ea2 = self.feed("a"), self.feed("a2")
        self.send("a", [ea], reply=ea["id"])
        out = rc.tool_hand_off(self.homes["a"], ea["id"], self.ids["a2"])
        self.assertEqual(out["holder"], self.ids["a2"])
        self.assertTrue(ea2)

    def test_without_claims_via_hand_off_is_c1(self):
        ea, ea2 = self.feed("a"), self.feed("a2")
        self.send("a", [ea], reply=ea["id"])
        self.assertEqual(rc.tool_hand_off(self.homes["a"], ea["id"], self.ids["a2"])["holder"], self.ids["a2"])


class PruneTest(RemoteBase):
    def test_remote_rows_fall_under_the_seven_day_prune(self):
        # e2 (Codex): the extra rows (a remote claimant's seen row, its claim, the coordinator's unshared claim) are
        # pruned like C1's, 7 days after their `at`.
        self.via()
        ea, eb = self.feed("a"), self.feed("b")
        self.send("b", [eb], reply=eb["id"])
        self.hop("b")
        conn = rc.connect(self.homes["a"].home)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM seen WHERE employee=?",
                                          (self.ids["b"],)).fetchone()[0], 1)
        finally:
            conn.close()
        later = datetime.now(timezone.utc) + timedelta(days=8)
        conn = rc.connect(self.homes["a"].home, later)
        try:
            counts = [conn.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0] for t in ("seen", "claims", "log")]
        finally:
            conn.close()
        self.assertEqual(counts, [0, 0, 0])
        self.assertTrue(ea)


class TwoManagersTest(RemoteBase):
    """Codex C2 item 3: two managers both addressed (Codex on host A, Quill on host B). The company names one
    coordinator; whichever of them follows up first holds the request and the other is stood down."""

    def deliverable(self):
        return {h: self.pending_ids(h) for h in ("a", "b")}

    def test_quill_first_then_codex_is_refused(self):
        self.via()
        ea, eb = self.feed("a"), self.feed("b")
        quill = self.send("b", [eb], reply=eb["id"])
        self.hop("b")
        with self.assertRaises(rc.ClaimHeld):
            self.send("a", [ea], reply=ea["id"])
        self.assertEqual(self.deliverable(), {"a": [], "b": [quill["id"]]})

    def test_codex_first_then_quill_is_cancelled(self):
        self.via()
        ea, eb = self.feed("a"), self.feed("b")
        codex = self.send("a", [ea], reply=ea["id"])
        self.send("b", [eb], reply=eb["id"])
        self.hop("b")
        self.assertEqual(self.deliverable(), {"a": [codex["id"]], "b": []})


class ResultTest(RemoteBase):
    def held(self):
        self.via()
        ev = self.feed("b")
        return ev, self.send("b", [ev], reply=ev["id"])

    def test_unconfirmed_releases_the_row_with_a_note(self):
        _ev, sent = self.held()
        out = rc.claim_result(self.homes["b"], {"v": 1, "message_id": sent["id"], "result": "unconfirmed"})
        self.assertEqual(out["result"], "released")
        self.assertEqual(self.pending_ids("b"), [sent["id"]])
        self.assertEqual(self.message("b", sent["id"])["claim_unconfirmed"]["reason"], "coordinator_silent")

    def test_granted_marks_the_local_request_followed_up(self):
        ev, sent = self.held()
        self.hop("b")
        conn = rc.connect(self.homes["b"].home)
        try:
            st = rc.state(conn, rc.request_of(conn, self.ids["b"], ev["id"])[0])
        finally:
            conn.close()
        self.assertEqual((st["holder"], st["state"]), (self.ids["b"], "followed_up"))
        self.assertTrue(sent)

    def test_result_for_a_row_not_held_is_refused(self):
        ev = self.feed("b")
        sent = self.send("b", [ev], reply=ev["id"])  # no claims_via: never held
        with self.assertRaises(ChannelError) as cm:
            rc.claim_result(self.homes["b"], {"v": 1, "message_id": sent["id"], "result": "granted"})
        self.assertEqual(cm.exception.code, "invalid_state")
        with self.assertRaises(ChannelError) as cm:
            rc.claim_result(self.homes["b"], {"v": 1, "message_id": "message-" + "9" * 32, "result": "granted"})
        self.assertEqual(cm.exception.code, "unknown_message")

    def test_result_shapes_are_closed(self):
        _ev, sent = self.held()
        for bad in ({"v": 1, "message_id": sent["id"], "result": "maybe"},
                    {"v": 1, "message_id": sent["id"], "result": "held_by"},
                    {"v": 1, "message_id": sent["id"], "result": "held_by",
                     "held_by": {"employee": "vesper", "until": "2026-12-10T08:00:00.000000Z", "state": "claimed"}}):
            with self.assertRaises(ChannelError) as cm:
                rc.claim_result(self.homes["b"], bad)
            self.assertEqual(cm.exception.code, "bad_line")
        self.assertEqual(len(rc.claims_out(self.homes["b"])), 1)

    def test_a_second_result_is_a_duplicate(self):
        _ev, sent = self.held()
        self.hop("b")
        out = rc.claim_result(self.homes["b"], {"v": 1, "message_id": sent["id"], "result": "granted"})
        self.assertEqual(out["result"], "duplicate")


class ContractTest(RemoteBase):
    """One round trip on the CLI: claims-via, claims-out (member), claim-in (coordinator), claim-result (member)."""

    def setUp(self):
        super().setUp()
        self.key = self.root / "relay.key"
        self.key.write_text("r" * 40 + "\n")
        self.key.chmod(0o600)
        self.env = {k: v for k, v in os.environ.items() if k != "SYNTHETICS_SESSION_RUN"}
        self.env["PYTHONPATH"] = str(ROOT)
        for h in ("a", "b"):
            out = self.cli(h, "channel", "register", "relayc", "--source-prefix", "relayc:", "--key-file",
                           str(self.key))
            self.assertEqual(out.returncode, 0, out.stderr)

    def cli(self, home, *args, stdin=None):
        return subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.homes[home].home)] + list(args),
                              input=stdin, capture_output=True, text=True, env=self.env, timeout=60)

    def contract(self, home, command, *args, lines=None):
        stdin = "".join(json.dumps(item) + "\n" for item in lines) if lines is not None else None
        out = self.cli(home, "channel", command, "--key-file", str(self.key), *args, stdin=stdin)
        return out.returncode, [json.loads(t) for t in out.stdout.splitlines() if t.strip()]

    def test_feature_listed(self):
        self.assertIn("request_claim", channel.FEATURES)

    def test_round_trip(self):
        for h in ("a", "b"):
            code, rows = self.contract(h, "claims-via", "--employee", self.coord)
            self.assertEqual((code, rows[0]["claims_via"]), (0, self.coord))
        code, rows = self.contract("b", "claims-via", "--employee", "codex-manager")
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "bad_line"))
        ea, eb = self.feed("a"), self.feed("b")
        self.send("a", [ea], reply=ea["id"])
        theirs = self.send("b", [eb], reply=eb["id"])
        code, out = self.contract("b", "claims-out")
        self.assertEqual((code, [r["message_id"] for r in out]), (0, [theirs["id"]]))
        line = out[0]
        code, answer = self.contract("a", "claim-in", lines=[dict(
            v=1, claimant=self.ids["b"], ref=line["message_id"], k1=line["k1"], k2=line["k2"], at=line["at"])])
        self.assertEqual((code, answer[0]["result"], answer[0]["ref"]), (0, "held_by", theirs["id"]))
        code, res = self.contract("b", "claim-result", lines=[dict(
            v=1, message_id=theirs["id"], result="held_by", held_by=answer[0]["held_by"])])
        self.assertEqual((code, res[0]["result"]), (0, "cancelled"))
        code, rows = self.contract("b", "claims-via", "--none")
        self.assertEqual((code, rows[0]["claims_via"]), (0, None))


if __name__ == "__main__":
    unittest.main()
