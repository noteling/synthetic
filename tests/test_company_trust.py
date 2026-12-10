"""Storage P4a, ruling k3 (b) and (c) (Codex 12-10): a source a company server takes in through an employee's
token is no more trusted than that employee.

The server stamps ``capture.via`` with the token's employee on every source a token appends (plain or ingest) and
overwrites any client value. The fold judges such a source on via: never a human-role source, so an intent can't
cite it, whatever role it claims. Only the owner's own appends (the CLI on the relay, D3) can be human sources.
The claim (via and the original origin) survives a redaction. One box is unchanged: local captures carry no via.

This module imports only what main a878797b already has, so its fail-first shows the gap there: a token could
append a source claiming role human and cite it in an intent.
"""

import unittest
from pathlib import Path

from synthetics import projectservice
from synthetics.projectlog import fold
from synthetics.projects import ProjectError, ProjectStore

from tests import test_company_project as tcp
from tests.pgcluster import PgDatabase


def source(home, text="please build it", src="fieldpost", role="human", via=None):
    cap = {"mode": "tag", "binding_id": None}
    if via is not None:
        cap["via"] = via
    return {"kind": "source", "bytes": text,
            "body": {"origin": {"home": home, "event_id": "event-x", "source": src, "role": role, "sender": "david",
                                "auth": {"channel": "fieldpost"}},
                     "capture": cap, "quote_source": "event"}}


def intent(src_id, title="Build it"):
    return {"kind": "intent", "body": {"title": title, "claims": [{"cid": "c1", "text": "build it"}],
                                       "sources": [src_id]}}


class Base(PgDatabase, tcp.Home):
    def setUp(self):
        tcp.Home.setUp(self)
        self.pg_setup()
        self.ops = ProjectStore(Path(self.temp.name) / "ops" / "p" / "memory.sqlite3", "p", backend=self.owner())
        self.addCleanup(self.ops.close)
        self.ops.grant(self.me, "write", by="op")

    def raw(self, method, path, body=None, employee=None):
        return projectservice.dispatch(self.app_dsn, "tenant-a", employee or self.me, method, path, {}, body)

    def append(self, batch, **kw):
        return self.raw("POST", "/v1/project/p/append", dict({"batch": batch}, **kw))


class TokenSourcesAreNeverHuman(Base):
    def test_plain_append_source_claiming_human_cannot_ground_an_intent(self):
        status, out = self.append([source(self.me)])
        self.assertEqual(status, 200, out)
        sid = out["ids"][0]
        status, out = self.append([intent(sid)])
        self.assertEqual((status, out.get("error")), (400, "not_human_source"), out)
        with self.assertRaises(ProjectError) as cm:  # judged on the log, whoever cites it
            self.ops.append([intent(sid)], author="operator:op", operator=True)
        self.assertEqual(cm.exception.code, "not_human_source")
        src = self.ops.state()["sources"][sid]
        self.assertEqual((src["role"], src.get("via"), src.get("claimed_role")), ("other", self.me, "human"))
        self.assertEqual(src["ceiling"], "observed")

    def test_an_intent_citing_an_ingest_entry_is_judged_on_via_not_the_source_label(self):
        status, out = self.append([source(self.me)], ingest=True, key="capture:%s:e1" % self.me)
        self.assertEqual(status, 200, out)
        sid = out["ids"][0]
        self.assertTrue(self.ops.entries()[-1]["author"].startswith("ingest:"))
        status, out = self.append([intent(sid)])
        self.assertEqual((status, out.get("error")), (400, "not_human_source"), out)
        self.assertEqual(self.ops.state()["sources"][sid]["role"], "other")

    def test_a_client_sent_via_is_overwritten_by_the_token_employee(self):
        status, out = self.append([source(self.me, via="david")])
        self.assertEqual(status, 200, out)
        self.assertEqual(self.ops.entries()[-1]["body"]["capture"]["via"], self.me)

    def test_the_owners_own_source_still_grounds_an_intent(self):
        sid = self.ops.append([source("owner-cli")], author="operator:op", operator=True)["ids"][0]
        self.ops.append([intent(sid)], author="operator:op", operator=True)
        self.assertEqual(self.ops.state()["records"][self.ops.entries()[-1]["id"]]["status"], "current")
        # Freeze item 3 (Codex 12-10): the owner's appends (D3) stay unstamped, exactly as today.
        self.assertNotIn("via", next(e for e in self.ops.entries() if e["id"] == sid)["body"]["capture"])
        src = self.ops.state()["sources"][sid]
        self.assertEqual((src["role"], src.get("via"), src.get("claimed_role")), ("human", None, None))

    def test_via_and_origin_survive_redaction_on_the_server(self):
        sid = self.append([source(self.me)], ingest=True, key="capture:%s:e1" % self.me)[1]["ids"][0]
        self.ops.redact(sid, reason="r", by="op")
        body = next(e for e in self.ops.entries() if e["id"] == sid)["body"]
        self.assertEqual(body["capture"]["via"], self.me)
        self.assertEqual((body["origin"]["home"], body["origin"]["role"]), (self.me, "human"))
        src = self.ops.state()["sources"][sid]
        self.assertEqual((src["redacted"], src["via"], src["claimed_role"]), (True, self.me, "human"))


class OneBox(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ps = ProjectStore(Path(self.temp.name) / "projects" / "p" / "memory.sqlite3", "p")
        self.addCleanup(self.ps.close)

    def test_a_local_capture_without_via_still_grounds_an_intent(self):
        sid = self.ps.append([source("emp-me")], author="ingest:fieldpost")["ids"][0]
        self.ps.append([intent(sid)], author="emp-me")
        self.assertEqual(self.ps.state()["sources"][sid]["role"], "human")
        # Freeze item 3: a single-box capture is never stamped with via.
        self.assertNotIn("via", next(e for e in self.ps.entries() if e["id"] == sid)["body"]["capture"])
        self.assertIsNone(self.ps.state()["sources"][sid].get("via"))

    def test_via_and_origin_survive_redaction_locally(self):
        sid = self.ps.append([source("emp-me", via="emp-me")], author="ingest:fieldpost")["ids"][0]
        self.ps.redact(sid, reason="r", by="op")
        body = next(e for e in self.ps.entries() if e["id"] == sid)["body"]
        self.assertEqual((body["capture"]["via"], body["origin"]["role"]), ("emp-me", "human"))
        self.assertEqual(self.ps.source_bytes(sid), b"")

    def test_lookout_shows_via_and_not_the_claimed_human_role(self):
        from synthetics import lookout
        sid = self.ps.append([source("emp-me", via="emp-me")], author="ingest:fieldpost")["ids"][0]
        rows = lookout.messages(self.ps.entries(), {sid: "please build it"})
        row = next(r for r in rows if sid in r["entries"])
        self.assertEqual((row["role"], row["via"], row["claimed_role"]), ("other", "emp-me", "human"))

    def test_uncovered_lists_the_folded_role(self):
        from contextlib import contextmanager
        from synthetics import capture
        from synthetics.store import Store
        sid = self.ps.append([source("emp-me", via="emp-me")], author="ingest:fieldpost")["ids"][0]

        @contextmanager
        def opener(_name):
            yield self.ps
        with Store(Path(self.temp.name) / "home") as store:
            me = store.initialize("Me", "member")["id"]
            rows = capture.uncovered(store, me, projects=["p"], opener=opener)["project"]
        self.assertEqual([(r["id"], r["role"]) for r in rows], [(sid, "other")])

    def test_fold_flags_an_intent_that_cites_a_token_claimed_source(self):
        entries = [
            {"seq": 1, "id": "pm-s", "batch": "b1", "kind": "source", "author": "ingest:fieldpost", "run": None,
             "at": "2026-12-10T00:00:00Z", "body": source("emp-me", via="emp-me")["body"]},
            {"seq": 2, "id": "pm-i", "batch": "b2", "kind": "intent", "author": "emp-me", "run": None,
             "at": "2026-12-10T00:00:01Z", "body": intent("pm-s")["body"]},
        ]
        st = fold(entries)
        self.assertIn("token-claimed-source", st["records"]["pm-i"]["flags"])
        self.assertEqual(st["sources"]["pm-s"]["role"], "other")


if __name__ == "__main__":
    unittest.main()
