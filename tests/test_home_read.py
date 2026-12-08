"""Distribution D2c-2 (reviews/distribution/P0-r1-addendum.md; Codex rulings B3, B5, C5, question-6069df46; D2c-1
follow-ups from event-5906991e): home.read lets the holder of the owner's preset read another employee's memories,
self notes and work list through the home_read tool, audited in both homes; events, private views, the outbox and
work descriptions/notes are never returned; only the owner's preset root carries the action."""
import json
import os
import sqlite3
from unittest import mock

from synthetics import authority, doctor, homeread, mcp
from synthetics.projects import ProjectError
from synthetics.store import Store
from tests import test_preset as tp

SECRET = "sk-ant-api03-" + "Q" * 40


class HomeReadCase(tp.PresetCase):
    def setUp(self):
        super().setUp()
        bob = self.homes["bob"]
        s = Store(bob)
        self.addCleanup(s.close)
        w = s.work_put("BOB-WORK-TITLE", description="BOB-DESC-SENTINEL")
        s.work_put(id=w["id"], note="BOB-NOTE-SENTINEL", status="ready")
        done = s.work_put("BOB-CLOSED-WORK")
        s.work_put(id=done["id"], status="cancelled", cancel_reason="test")
        s.feed("alex", "BOB-EVENT-SENTINEL", external_id="e1")
        session = Store(bob, run_id=self.runs["bob"])
        self.addCleanup(session.close)
        session.message_send("alex", "BOB-OUTBOX-SENTINEL", key="m1")
        old = session.memory_put(self.ids["bob"], "tea", "BOB-OLD-MEMORY", source="test")
        session.memory_put(self.ids["bob"], "tea", "BOB-NEW-MEMORY", source="test", replaces=old["id"])
        session.memory_put(self.ids["bob"], "key", "BOB-SECRET-MEMORY " + SECRET, source="test")
        session.self_note("how-i-work", "BOB-SELF-NOTE", source="test")
        session.view_put("alex", claims=[{"cid": "c1", "text": "BOB-VIEW-SENTINEL", "kind": "working",
                                          "source": "test", "certainty": "observed"}])

    def read(self, args=None, who="ada", run=True):
        with Store(self.homes[who]) as s:
            return homeread.call(s, self.runs[who] if run else None, "home_read",
                                 dict({"employee": self.ids["bob"]}, **(args or {})))

    def read_refused(self, code, args=None, who="ada", exc=authority.AuthorityError, **kw):
        with self.assertRaises(exc) as cm:
            self.read(args, who=who, **kw)
        self.assertEqual(cm.exception.code, code, cm.exception)
        return cm.exception

    def receipts(self, name="bob"):
        return [r["data"] for r in self.audit(name, homeread.RECEIPT)]


class ScopeTests(HomeReadCase):
    def test_the_preset_carries_home_read_over_memories_self_and_works(self):
        self.assertEqual(authority.PRESET_SUPER["home.read"],
                         {"homes": ["employees"], "parts": ["memories", "self", "works"]})
        self.assertIn("home.read", authority.OWNER_SETUP_ACTIONS)
        self.assertIn("read other employees' memory", authority.preset_warning("Ada", self.ids["ada"]))
        self.assertIn("never their private views", authority.preset_warning("Ada", self.ids["ada"]))

    def test_events_views_and_outbox_are_never_a_part(self):
        for part in ("events", "views", "outbox", "*"):
            with self.assertRaises(authority.AuthorityError) as cm:
                authority.parse_scope(["home.read"], {"home.read": {"homes": ["employees"], "parts": [part]}})
            self.assertEqual(cm.exception.code, "bad_scope", part)
        ok = authority.parse_scope(["home.read"], {"home.read": {"homes": ["employees"], "parts": ["works"]}})
        self.assertEqual(ok["home.read"]["parts"], ["works"])

    def test_a_root_citing_human_words_cannot_carry_home_read(self):
        src = [{"event": "event-" + "a" * 32, "excerpt": "read everything", "auth": "fieldpost"}]
        body = {"grantee": self.ids["ada"], "actions": ["home.read"],
                "scope": {"home.read": {"homes": ["employees"], "parts": ["memories"]}}, "sources": src}
        with self.company() as cs:
            with self.assertRaises(ProjectError) as cm:
                cs.append([{"kind": "delegation", "body": body}], author="operator:test", operator=True)
            self.assertEqual(cm.exception.code, "owner_setup_only")
            # control: the same human-sourced root with an ordinary action is accepted
            cs.append([{"kind": "delegation", "body": dict(body, actions=["limit.resume"], scope={
                "limit.resume": {"homes": ["employees"]}})}], author="operator:test", operator=True)
        self.assertEqual([d["actions"] for d in self.delegations()], [["limit.resume"]])

    def test_a_child_cannot_hold_home_read(self):
        pid = self.grant()
        scope = json.dumps({"home.read": {"homes": [self.ids["ada"]], "parts": ["works"]}})
        err = self.refused("exceeds_parent", "ada", "authority", "delegate", "--grantee", self.ids["bob"],
                           "--action", "home.read", "--scope", scope, "--parent", pid, session="ada")
        self.assertIn("C5", err)
        self.assertEqual([d["id"] for d in self.delegations()], [pid])

    def test_covering_skips_home_read_on_any_root_but_the_owner_preset(self):
        pid = self.grant()
        with self.company() as cs:
            state = cs.state()
        self.assertEqual(authority.covering(state, self.ids["ada"], "home.read", lambda sc: True)["id"], pid)
        forged = json.loads(json.dumps(state))
        forged["delegations"][pid]["sources"] = [{"event": "event-" + "a" * 32, "excerpt": "x", "auth": "fieldpost"}]
        self.assertIsNone(authority.covering(forged, self.ids["ada"], "home.read", lambda sc: True))
        self.assertEqual(authority.covering(forged, self.ids["ada"], "limit.resume", lambda sc: True)["id"], pid)
        child = json.loads(json.dumps(state))
        root = child["delegations"][pid]
        child["delegations"]["co-child"] = dict(root, id="co-child", parent=pid, seq=root["seq"] + 1, sources=[],
                                                actions=["home.read"])
        root["actions"] = [a for a in root["actions"] if a != "home.read"]  # only the (written-by-hand) child has it
        self.assertIsNone(authority.covering(child, self.ids["ada"], "home.read", lambda sc: True))


class ReadTests(HomeReadCase):
    def test_the_holder_reads_memories_self_and_open_works_masked_and_audited_in_both_homes(self):
        pid = self.grant()
        out = self.read()
        self.assertEqual(out["employee"], self.ids["bob"])
        self.assertEqual(out["delegation"], pid)
        values = [m["value"] for m in out["memories"]]
        self.assertIn("BOB-NEW-MEMORY", values)
        self.assertNotIn("BOB-OLD-MEMORY", values)  # superseded: only with include_superseded
        secret = [v for v in values if v.startswith("BOB-SECRET-MEMORY")][0]
        self.assertNotIn(SECRET, secret)
        self.assertIn("[hidden]", secret)
        self.assertIn("BOB-SELF-NOTE", out["self"]["text"])
        self.assertTrue(out["self"]["live"])
        self.assertEqual([w["title"] for w in out["works"]], ["BOB-WORK-TITLE"])
        self.assertNotIn("note", out["works"][0])
        self.assertNotIn("description", out["works"][0])
        text = json.dumps(out)
        for never in ("BOB-EVENT-SENTINEL", "BOB-OUTBOX-SENTINEL", "BOB-VIEW-SENTINEL", "BOB-DESC-SENTINEL",
                      "BOB-NOTE-SENTINEL", SECRET):
            self.assertNotIn(never, text)
        receipt = self.receipts("bob")
        self.assertEqual(len(receipt), 1)
        self.assertEqual((receipt[0]["actor"], receipt[0]["run"], receipt[0]["delegation"], receipt[0]["target"],
                          receipt[0]["parts"]), (self.ids["ada"], self.runs["ada"], pid, self.ids["bob"],
                                                 ["memories", "self", "works"]))
        used = [r["data"] for r in self.audit("ada", "authority.used") if r["data"]["action"] == "home.read"]
        self.assertEqual((used[0]["delegation"], used[0]["target"]), (pid, self.ids["bob"]))
        self.assertEqual(self.receipts("ada"), [])

    def test_options_parts_filters_and_closed_works(self):
        self.grant()
        out = self.read({"parts": ["works"], "include_closed": True})
        self.assertEqual(sorted(k for k in ("memories", "self", "works") if k in out), ["works"])
        self.assertEqual(sorted(w["title"] for w in out["works"]), ["BOB-CLOSED-WORK", "BOB-WORK-TITLE"])
        out = self.read({"parts": ["memories"], "include_superseded": True, "query": "tea bob"})
        self.assertEqual(sorted(m["value"] for m in out["memories"]), ["BOB-NEW-MEMORY", "BOB-OLD-MEMORY"])
        out = self.read({"parts": ["memories"], "limit": 1})
        self.assertEqual((len(out["memories"]), out["memories_more"]), (1, 1))
        out = self.read({"parts": ["memories"], "since": "2999-01-01T00:00:00Z"})
        self.assertEqual((out["memories"], out["memories_more"]), ([], 0))
        self.assertEqual(self.receipts("bob")[-1]["parts"], ["works"])  # newest first: [-1] is the first read

    def test_work_titles_are_masked(self):
        self.grant()
        with Store(self.homes["bob"]) as s:
            s.work_put("deploy with " + SECRET)
        out = self.read({"parts": ["works"]})
        titles = [w["title"] for w in out["works"]]
        self.assertIn("deploy with [hidden]", titles)
        self.assertNotIn(SECRET, json.dumps(out))

    def test_a_preset_scope_without_a_part_refuses_that_part(self):
        with mock.patch.dict(authority.PRESET_SUPER, {"home.read": {"homes": ["employees"], "parts": ["works"]}}):
            self.grant()
        self.assertEqual(self.read({"parts": ["works"]})["employee"], self.ids["bob"])
        self.read_refused("not_delegated", {"parts": ["works", "memories"]})
        self.assertEqual(len(self.receipts("bob")), 1)

    def test_without_a_preset_nothing_is_read_and_bob_gets_no_receipt(self):
        self.read_refused("not_delegated")
        self.assertEqual(self.receipts("bob"), [])
        refused = [r["data"] for r in self.audit("ada", "authority.refused")]
        self.assertEqual((refused[0]["action"], refused[0]["code"]), ("home.read", "not_delegated"))

    def test_an_inert_preset_reads_nothing(self):
        self.grant()
        self.two_humans = tp.SingleOwnerTests.two_humans.__get__(self)
        self.two_humans()
        self.read_refused("preset_inert")
        self.assertEqual(self.receipts("bob"), [])

    def test_a_preset_revoked_before_the_read_reads_nothing(self):
        self.grant()
        self.ok("ada", "authority", "preset", "revoke")
        self.read_refused("not_delegated")
        self.assertEqual(self.receipts("bob"), [])

    def test_the_read_is_rechecked_with_the_receipt_and_a_failed_receipt_reads_nothing(self):
        self.grant()
        calls = []
        with mock.patch.object(homeread, "read_home", side_effect=lambda *a, **k: calls.append(1) or {}), \
                mock.patch.object(homeread, "_receipt", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.read()
        self.assertEqual(calls, [])
        with mock.patch.object(authority, "fenced_file", side_effect=authority.AuthorityError(
                "delegation_retracted", "gone")) as fenced, mock.patch.object(homeread, "read_home") as rh:
            with self.assertRaises(authority.AuthorityError):
                self.read()
        self.assertTrue(fenced.called)
        self.assertFalse(rh.called)

    def test_self_unknown_and_no_session_are_refused(self):
        self.grant()
        self.read_refused("self_target", {"employee": self.ids["ada"]}, exc=homeread.HomeReadError)
        self.read_refused("unknown_employee", {"employee": "nobody"}, exc=homeread.HomeReadError)
        self.read_refused("not_a_session", run=False, exc=homeread.HomeReadError)
        self.read_refused("bad_parts", {"parts": []}, exc=homeread.HomeReadError)
        self.assertEqual(self.receipts("bob"), [])
        self.assertEqual(self.audit("bob", "authority.owner"), [])

    def test_a_retired_employee_is_not_readable(self):
        self.grant()
        self.ok("ada", "roster", "company", "retire", self.ids["bob"], "--by", "alex", "--reason", "test", "--source", "test")
        self.read_refused("not_delegated")
        self.assertEqual(self.receipts("bob"), [])

    def test_the_reader_connection_refuses_every_other_table(self):
        conn = homeread.connect(self.homes["bob"])
        try:
            for sql in ("SELECT data FROM events", "SELECT data FROM messages", "SELECT data FROM runs",
                        "SELECT id FROM roster_log", "SELECT data FROM questions", "SELECT * FROM audit"):
                with self.assertRaises(sqlite3.DatabaseError, msg=sql):
                    conn.execute(sql).fetchall()
            self.assertTrue(conn.execute("SELECT count(*) FROM works").fetchone()[0] >= 1)
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM memories")
        finally:
            conn.close()

    def test_the_tool_is_offered_and_dispatched(self):
        self.assertIn("home_read", mcp.METHODS)
        self.assertIn("home_read", [t["name"] for t in mcp.offered(self.homes["ada"])])
        schema = mcp.METHODS["home_read"]["inputSchema"]
        self.assertEqual(schema["properties"]["parts"]["items"]["enum"], ["memories", "self", "works"])


class PresetFollowUpTests(HomeReadCase):
    def test_revoke_is_audited_in_the_holder_home(self):
        pid = self.grant()
        self.ok("ada", "authority", "preset", "revoke")
        rows = [r["data"] for r in self.audit("ada", "authority.preset")]
        revoke = [r for r in rows if r["what"] == "preset revoke"]
        self.assertEqual((revoke[0]["revoked"], revoke[0]["grantee"]), ([pid], self.ids["ada"]))
        self.ok("ada", "authority", "preset", "revoke")  # nothing left: still audited, nothing revoked
        rows = [r["data"] for r in self.audit("ada", "authority.preset") if r["data"]["what"] == "preset revoke"]
        self.assertEqual(sorted(len(r["revoked"]) for r in rows), [0, 1])

    def test_doctor_lists_the_children_uses_too(self):
        pid = self.grant()
        scope = json.dumps({"worker.manage": {"homes": [self.ids["ada"]], "ops": ["restart"]}})
        child = self.ok("ada", "authority", "delegate", "--grantee", self.ids["bob"], "--action", "worker.manage",
                        "--scope", scope, "--parent", pid, session="ada")["ids"][0]
        check = ("authority", "check", "worker.manage", "--target-home", str(self.homes["ada"]), "--item", "restart")
        self.assertEqual(self.cli("bob", *check, session="bob")[0], 0)
        self.assertEqual(self.check_bob()[0], 0)
        uses = doctor.diagnose(self.homes["ada"])["preset"]["uses"]
        self.assertEqual(sorted((u["home"], u["delegation"]) for u in uses),
                         sorted([(self.ids["bob"], child), (self.ids["ada"], pid)]))
        self.assertEqual(uses, sorted(uses, key=lambda u: u["at"], reverse=True))

    def test_doctor_keeps_fifty_uses_across_the_holder_and_its_children(self):
        pid = self.grant()
        scope = json.dumps({"worker.manage": {"homes": [self.ids["ada"]], "ops": ["restart"]}})
        child = self.ok("ada", "authority", "delegate", "--grantee", self.ids["bob"], "--action", "worker.manage",
                        "--scope", scope, "--parent", pid, session="ada")["ids"][0]
        with Store(self.homes["ada"]) as s:
            for n in range(40):
                s.audit_note("authority.used", pid, {"action": "kit.run", "what": "a%d" % n, "delegation": pid})
        with Store(self.homes["bob"]) as s:
            for n in range(20):
                s.audit_note("authority.used", child, {"action": "worker.manage", "what": "b%d" % n,
                                                       "delegation": child})
        uses = doctor.diagnose(self.homes["ada"])["preset"]["uses"]
        self.assertEqual(len(uses), 50)
        self.assertEqual(uses[0]["what"], "b19")  # newest first across both homes

    def test_doctor_names_an_outdated_preset_and_reconfirming_adds_home_read(self):
        with mock.patch.dict(authority.PRESET_SUPER):
            del authority.PRESET_SUPER["home.read"]
            old = self.grant()
        report = doctor.diagnose(self.homes["ada"])
        self.assertTrue(report["preset"]["presets"][0]["outdated"])
        finding = [f for f in report["findings"] if f["code"] == "preset_outdated"]
        self.assertIn("home.read", finding[0]["detail"])
        self.read_refused("not_delegated")
        new = self.grant()
        self.assertNotEqual(new, old)
        self.assertEqual([d["id"] for d in self.delegations()], [new])
        self.assertNotIn("preset_outdated", {f["code"] for f in doctor.diagnose(self.homes["ada"])["findings"]})
        self.assertEqual(self.read({"parts": ["works"]})["employee"], self.ids["bob"])


if __name__ == "__main__":
    import unittest
    unittest.main()
