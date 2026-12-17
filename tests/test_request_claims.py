"""Claim C1 ("who's on it", same host): one outward follow-up per human request that reached several employees.

P0 §7 same-host acceptance plus Codex's GO additions (event-f18e20f4): unshared never gated, two shared requests
from one sender in a run are not gated through the to-route, hand-off moves the holder.
"""
import sqlite3
import tempfile
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import requestclaims as rc
from synthetics.mcp import METHODS, MUTATIONS, Server
from synthetics.store import Store
from tests.humans_fixture import write_host_humans

KEY = b"t" * 64
DESK = b"d" * 64


class ClaimBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.homes = {}
        for name in ("a", "b", "c"):
            store = Store(self.root / name)
            store.initialize(name.capitalize(), "maintainer")
            write_host_humans(store.home)
            store.channel_register("telegram", Store.credential_hash(KEY), ["telegram:"], "test")
            store.channel_register("codex-desktop", Store.credential_hash(DESK), ["codex-desktop:"], "test")
            self.homes[name] = store
        self.ids = {n: s.identity()["id"] for n, s in self.homes.items()}

    def tearDown(self):
        for s in self.homes.values():
            s.close()
        self.tmp.cleanup()

    def feed(self, home, body="Please check the nightly build", ext="m1", source="telegram:1", at=None,
             sender="david"):
        cred = DESK if source.startswith("codex-desktop:") else KEY
        return self.homes[home].feed(sender, body, source=source, external_id=ext, credential=cred,
                                     occurred_at=at)

    def both(self, homes=("a", "b"), **kw):
        return {h: self.feed(h, **kw) for h in homes}

    def session(self, home, events):
        """(bound store, run id) of a session that carries events."""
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

    def tool(self, home, events, name, args):
        bound, run = self.session(home, events)
        try:
            return Server(bound, run_id=run).call(name, args)
        finally:
            bound.close()
            self.homes[home].run_finish(run, "t")

    def ledger(self):
        conn = sqlite3.connect(str(rc.ledger_path(self.homes["a"].home)))
        conn.row_factory = sqlite3.Row
        return conn

    def req(self, home, event):
        conn = rc.connect(self.homes[home].home)
        try:
            return rc.request_of(conn, self.ids[home], event["id"])[0]
        finally:
            conn.close()

    def info(self, home, event):
        conn = rc.connect(self.homes[home].home)
        try:
            return rc.state(conn, self.req(home, event))
        finally:
            conn.close()


class KeysTest(ClaimBase):
    def test_normalise_strips_addressing_and_trailing_punctuation(self):
        self.assertEqual(rc.normalise("@Codex  Please CHECK the build!!"), "please check the build")
        self.assertEqual(rc.normalise("for c: please check the build."), "please check the build")
        self.assertEqual(rc.normalise("please check the build?"), rc.normalise("Please check the build"))

    def test_k1_same_provider_message_is_one_shared_request(self):
        ev = self.both()
        self.assertEqual(self.req("a", ev["a"]), self.req("b", ev["b"]))
        self.assertTrue(self.info("a", ev["a"])["shared"])

    def test_k1_matches_without_k2(self):
        ev = self.both(body="status?", ext="m7")  # too short for K2: only the provider message ID joins them
        self.assertEqual(self.req("a", ev["a"]), self.req("b", ev["b"]))
        self.assertTrue(self.info("a", ev["a"])["shared"])

    def test_k2_needs_the_same_sender(self):
        from synthetics import capture
        from tests.humans_fixture import HOST_HUMANS
        for h in ("a", "b"):
            capture.write_humans(self.homes[h].home, dict(HOST_HUMANS, senders=["david", "dana"]))
        ea = self.feed("a", ext="tg-1")
        eb = self.feed("b", ext="desk-9", source="codex-desktop:x", sender="dana")
        self.assertNotEqual(self.req("a", ea), self.req("b", eb))

    def test_k2_same_words_other_channel_within_window(self):
        # Keep both events in the past but inside the seven-day retention period.
        t = datetime.now(timezone.utc) - timedelta(hours=1)
        ea = self.feed("a", body="@a please check the nightly build!", ext="tg-1", at=t)
        eb = self.feed("b", body="Please check the nightly build", ext="desk-9", source="codex-desktop:x",
                       at=t + timedelta(seconds=120))
        self.assertEqual(self.req("a", ea), self.req("b", eb))
        self.assertTrue(self.info("b", eb)["shared"])

    def test_k1_finds_a_request_first_joined_by_k2(self):
        # A's copy of tg-1 joined desk-9's request by K2; B's copy of tg-1 was edited (other K2), so only
        # the provider message ID (K1) can bring it to that same request.
        t = datetime.now(timezone.utc) - timedelta(hours=1)
        first = self.feed("a", ext="desk-9", source="codex-desktop:x", at=t)
        ea = self.feed("a", ext="tg-1", at=t + timedelta(seconds=60))
        self.assertEqual(self.req("a", ea), self.req("a", first))
        eb = self.feed("b", body="Please check the nightly build and the tests", ext="tg-1",
                       at=t + timedelta(seconds=60))
        self.assertEqual(self.req("b", eb), self.req("a", first))

    def test_k2_outside_ten_minutes_is_another_request(self):
        t = datetime.now(timezone.utc) - timedelta(hours=1)
        ea = self.feed("a", ext="tg-1", at=t)
        eb = self.feed("b", ext="desk-9", source="codex-desktop:x", at=t + timedelta(seconds=660))
        self.assertNotEqual(self.req("a", ea), self.req("b", eb))
        self.assertFalse(self.info("b", eb)["shared"])

    def test_short_body_gets_no_k2(self):
        ea = self.feed("a", body="status?", ext="tg-1")
        eb = self.feed("b", body="Status", ext="desk-9", source="codex-desktop:x")
        self.assertEqual(rc.keys(dict(ea))[1], None)
        self.assertNotEqual(self.req("a", ea), self.req("b", eb))
        self.send("a", [ea], reply=ea["id"])
        self.send("b", [eb], reply=eb["id"])  # not shared: never gated

    def test_non_human_and_unauthenticated_are_not_requests(self):
        colleague = self.homes["a"].feed(self.ids["b"], "Please check the nightly build", source="telegram:1",
                                         external_id="x1", credential=KEY)
        bare = self.homes["a"].feed("david", "Please check the nightly build", source="manual", external_id="x2")
        self.assertIsNone(self.req("a", colleague))
        self.assertIsNone(self.req("a", bare))


class GateTest(ClaimBase):
    def test_tools_registered(self):
        for name in ("request_claim", "request_stand_down", "request_hand_off"):
            self.assertIn(name, METHODS)
            self.assertIn(name, MUTATIONS)

    def test_first_follow_up_wins_second_refused_with_holder(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        with self.assertRaises(rc.ClaimHeld) as cm:
            self.send("b", [ev["b"]], reply=ev["b"]["id"])
        self.assertEqual(cm.exception.held_by["employee"], self.ids["a"])
        self.assertEqual(cm.exception.held_by["state"], rc.FOLLOWED_UP)
        self.assertIn("is on it", str(cm.exception))
        self.assertIn("request_hand_off", str(cm.exception))
        self.assertIn("held_by=", str(cm.exception))
        self.send("a", [ev["a"]], reply=ev["a"]["id"], body="Done, it was the cache.")  # holder keeps sending
        self.assertEqual([m["to"] for m in self.homes["b"].outbox_list()], [])

    def test_refusal_through_mcp_is_a_tool_error_naming_the_holder(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        bound, run = self.session("b", [ev["b"]])
        try:
            reply = Server(bound, run_id=run).respond({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "message_send", "arguments": {"to": "david", "body": "x", "key": "k1", "in_reply_to": ev["b"]["id"]}}})
        finally:
            bound.close()
            self.homes["b"].run_finish(run, "t")
        self.assertTrue(reply["result"]["isError"])
        self.assertIn(self.ids["a"], reply["result"]["content"][0]["text"])

    def test_unshared_request_never_gated(self):
        ea = self.feed("a", ext="only-a")
        self.send("a", [ea], reply=ea["id"])
        conn = self.ledger()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0], 0)
        conn.close()

    def test_message_to_colleague_or_holder_never_gated(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        self.send("b", [ev["b"]], to=self.ids["a"], body="FYI the cache is stale")  # to the holder
        self.send("b", [ev["b"]], to=self.ids["c"], body="Can you look at the cache?")  # a colleague
        self.assertEqual(len(self.homes["b"].outbox_list()), 2)

    def test_reply_to_request_addressed_to_third_party_is_gated(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        with self.assertRaises(rc.ClaimHeld):
            self.send("b", [ev["b"]], to="ops@acme.example", reply=ev["b"]["id"], body="David asks for the build")

    def test_route_b_to_sender_without_reply_is_gated(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        with self.assertRaises(rc.ClaimHeld):
            self.send("b", [ev["b"]])  # to david, no in_reply_to, one shared request in the run

    def test_route_b_two_shared_requests_from_sender_not_gated(self):
        one = self.both(ext="m1", body="Please check the nightly build")
        two = self.both(ext="m2", body="And rotate the relay token today")
        self.send("a", [one["a"], two["a"]], reply=one["a"]["id"])
        self.send("a", [one["a"], two["a"]], reply=two["a"]["id"], body="Rotating.")
        self.send("b", [one["b"], two["b"]], body="Both look done to me")  # c3 (ii): 2 shared -> no gate
        with self.assertRaises(rc.ClaimHeld):
            self.send("b", [one["b"], two["b"]], reply=one["b"]["id"])  # route A still gates

    def test_question_ask_is_gated_too(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        bound, run = self.session("b", [ev["b"]])
        try:
            with self.assertRaises(rc.ClaimHeld):
                bound.question_ask("david", "Which build?", key="q1", in_reply_to=ev["b"]["id"])
        finally:
            bound.close()
            self.homes["b"].run_finish(run, "t")

    def test_forced_race_one_winner(self):
        ev = self.both()
        req = self.req("a", ev["a"])
        barrier, out = threading.Barrier(2), {}

        def go(who):
            conn = rc.connect(self.homes[who].home)
            try:
                barrier.wait()
                rc.claim(conn, req, self.ids[who])
                out[who] = "won"
            except rc.ClaimHeld:
                out[who] = "refused"
            finally:
                conn.close()
        threads = [threading.Thread(target=go, args=(w,)) for w in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(out.values()), ["refused", "won"])

    def test_lease_expiry_with_nothing_sent_is_taken_over(self):
        ev = self.both()
        self.tool("a", [ev["a"]], "request_claim", {"event_id": ev["a"]["id"]})
        later = datetime.now(timezone.utc) + timedelta(seconds=rc.LEASE_SECONDS + 60)
        real = rc._now
        with mock.patch.object(rc, "_now", lambda now=None: real(now) if now is not None else later):
            self.send("b", [ev["b"]], reply=ev["b"]["id"])
        conn = self.ledger()
        row = conn.execute("SELECT employee, other FROM log WHERE what='lease_lost'").fetchone()
        conn.close()
        self.assertEqual((row["employee"], row["other"]), (self.ids["a"], self.ids["b"]))

    def test_followed_up_never_expires(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        later = datetime.now(timezone.utc) + timedelta(seconds=rc.LEASE_SECONDS * 3)
        real = rc._now
        with mock.patch.object(rc, "_now", lambda now=None: real(now) if now is not None else later):
            with self.assertRaises(rc.ClaimHeld):
                self.send("b", [ev["b"]], reply=ev["b"]["id"])

    def test_reply_to_request_addressed_to_colleague_not_gated(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        self.send("b", [ev["b"]], to=self.ids["c"], reply=ev["b"]["id"], body="David asked about the build")
        self.assertEqual(len(self.homes["b"].outbox_list()), 1)


class HandOffTest(ClaimBase):
    def test_hand_off_moves_holder(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        out = self.tool("a", [ev["a"]], "request_hand_off", {"event_id": ev["a"]["id"], "to_employee": self.ids["b"]})
        self.assertEqual(out["holder"], self.ids["b"])
        self.send("b", [ev["b"]], reply=ev["b"]["id"], body="Taking this over from A.")
        with self.assertRaises(rc.ClaimHeld) as cm:
            self.send("a", [ev["a"]], reply=ev["a"]["id"])
        self.assertEqual(cm.exception.held_by["employee"], self.ids["b"])

    def test_only_holder_hands_off(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        with self.assertRaises(ValueError):
            self.tool("b", [ev["b"]], "request_hand_off", {"event_id": ev["b"]["id"], "to_employee": self.ids["b"]})
        with self.assertRaises(ValueError) as cm:  # nor may a non-holder pass it back to the holder
            self.tool("b", [ev["b"]], "request_hand_off", {"event_id": ev["b"]["id"], "to_employee": self.ids["a"]})
        self.assertIn("Only the employee who holds", str(cm.exception))
        self.assertEqual(self.info("a", ev["a"])["holder"], self.ids["a"])

    def test_hand_off_target_must_be_known(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        with self.assertRaises(ValueError):
            self.tool("a", [ev["a"]], "request_hand_off",
                      {"event_id": ev["a"]["id"], "to_employee": "employee-" + "0" * 32})


class EndAndViewTest(ClaimBase):
    def test_session_end_stands_down_non_holder_only(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        bound, run = self.session("b", [ev["b"]])
        bound.close()
        self.homes["b"].run_finish(run, "t")
        conn = self.ledger()
        rows = [(r["employee"], r["reason"]) for r in conn.execute("SELECT * FROM log WHERE what='stood_down'")]
        conn.close()
        self.assertEqual(rows, [(self.ids["b"], rc.SESSION_ENDED)])

    def test_session_end_ignores_unshared_request(self):
        ea = self.feed("a", ext="only-a")
        bound, run = self.session("a", [ea])
        bound.close()
        self.homes["a"].run_finish(run, "t")
        conn = self.ledger()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM log").fetchone()[0], 0)
        conn.close()

    def test_explicit_stand_down_once(self):
        ev = self.both()
        first = self.tool("b", [ev["b"]], "request_stand_down", {"event_id": ev["b"]["id"], "reason": "A has it"})
        self.assertFalse(first["already"])
        again = self.tool("b", [ev["b"]], "request_stand_down", {"event_id": ev["b"]["id"], "reason": "again"})
        self.assertTrue(again["already"])

    def test_snapshot_event_carries_request(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        bound, run = self.session("b", [ev["b"]])
        try:
            events = bound.context()["events"]
        finally:
            bound.close()
            self.homes["b"].run_finish(run, "t")
        request = next(e for e in events if e["id"] == ev["b"]["id"])["request"]
        self.assertEqual((request["holder"], request["state"], request["shared"]),
                         (self.ids["a"], rc.FOLLOWED_UP, True))

    def test_unshared_snapshot_event_has_no_request(self):
        ea = self.feed("a", ext="only-a")
        events = self.homes["a"].context()["events"]
        self.assertNotIn("request", next(e for e in events if e["id"] == ea["id"]))

    def test_lookout_line_has_no_body(self):
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        lines = rc.lookout_lines(self.root)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["sender"], "david")
        self.assertEqual((lines[0]["state"], lines[0]["holder"]), (rc.FOLLOWED_UP, self.ids["a"]))
        self.assertNotIn("nightly", repr(lines))
        from synthetics import lookout
        html = lookout.overview_page(self.root, agents={})
        self.assertIn("on your requests (1)", html)
        self.assertIn("followed up", html)
        self.assertNotIn("nightly", html)

    def test_ledger_holds_no_body(self):
        self.both()
        raw = rc.ledger_path(self.homes["a"].home).read_bytes()
        self.assertNotIn(b"nightly", raw)

    def test_ledger_is_host_state_not_a_home_file(self):
        from synthetics import satchel
        ev = self.both()
        self.send("a", [ev["a"]], reply=ev["a"]["id"])
        self.assertEqual(rc.ledger_path(self.homes["a"].home).parent.parent.resolve(), self.root.resolve())
        for store in self.homes.values():
            satchel.inventory(store.home)  # raises unknown_home_file if the claim work left a file in a home

    def test_prune_after_seven_days(self):
        self.both()
        conn = rc.connect(self.homes["a"].home, now=datetime.now(timezone.utc) + timedelta(days=8))
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0], 0)
        finally:
            conn.close()

    def test_seen_rewritten_at_run_begin_when_feed_write_failed(self):
        with mock.patch.object(rc, "note_seen", side_effect=sqlite3.OperationalError("disk I/O error")):
            ea = self.feed("a")
        eb = self.feed("b")
        self.assertFalse(self.info("b", eb)["shared"])
        bound, run = self.session("a", [ea])
        bound.close()
        self.homes["a"].run_finish(run, "t")
        self.assertTrue(self.info("b", eb)["shared"])


if __name__ == "__main__":
    unittest.main()
