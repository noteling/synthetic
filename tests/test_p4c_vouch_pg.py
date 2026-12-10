"""Storage P4c on the company server (tests/pgcluster.py): the ingest stamp, the token routes, may_read, and the
relay_app insert policy (finding (a)). Codex plan r0 GO event-611e8651."""

import unittest
from pathlib import Path
from unittest import mock

from synthetics import projectservice
from synthetics.projects import ProjectError, ProjectStore

from tests import test_company_project as tcp
from tests.pgcluster import PgDatabase

AUTH = {"channel": "fieldpost", "at": "2026-12-10T00:00:00Z"}
OWNER = "operator:david"

try:
    import psycopg
except ImportError:  # the no-driver run skips with PgDatabase
    psycopg = None


def person(pid, name, kind="employee"):
    return {"kind": "person", "body": {"id": pid, "kind": kind, "name": name, "source": "operator statement",
                                       "certainty": "stated"}}


def source(home, *, role="human", auth=AUTH, capture=None, src="fieldpost", text="please ship it"):
    return {"kind": "source", "bytes": text,
            "body": {"origin": {"home": home, "event_id": "event-x", "source": src, "role": role, "auth": auth,
                                "sender": "david"},
                     "capture": dict(capture or {"mode": "tag"}), "quote_source": "event"}}


def intent(src_id):
    return {"kind": "intent", "body": {"title": "ship", "sources": [src_id], "act": "ship",
                                       "claims": [{"cid": "c1", "text": "David wants it shipped"}]}}


class VouchServer(PgDatabase, tcp.Home):
    def setUp(self):
        tcp.Home.setUp(self)
        self.pg_setup()
        self.ops = ProjectStore(Path(self.temp.name) / "ops" / "p" / "memory.sqlite3", "p", backend=self.owner())
        self.addCleanup(self.ops.close)
        self.ops.grant(self.me, "write", by="op")
        self.ops.grant("emp-other", "write", by="op")
        self.co = projectservice.open_company(self.owner_dsn, "tenant-a", create=True)
        self.addCleanup(self.co.close)
        self.co.append([person(self.me, "Vesper"), person("emp-other", "Other"), person("david", "David", "human")],
                       author=OWNER, operator=True)
        self.co.grant(self.me, "write", by="op")

    def raw(self, method, path, body=None, query=None, employee=None):
        return projectservice.dispatch(self.app_dsn, "tenant-a", employee or self.me, method, path, query or {},
                                       body)

    def vouch(self, project="p", employee=None):
        out = self.co.append([{"kind": "vouch", "body": {"project": project, "employee": employee or self.me,
                                                         "source": "owner relay CLI", "certainty": "stated"}}],
                             author=OWNER, operator=True)
        return out["ids"][0]

    def ingest(self, item, employee=None, key="capture:%s:e1"):
        employee = employee or self.me
        status, out = self.raw("POST", "/v1/project/p/append",
                               {"batch": [item], "ingest": True, "key": key % employee}, employee=employee)
        self.assertEqual(status, 200, out)
        return self.ops.entries()[-1]

    def cap(self, entry):
        return entry["body"]["capture"]


class IngestStamp(VouchServer):
    def test_a_vouched_authenticated_human_capture_is_stamped_and_grounds_an_intent(self):
        vid = self.vouch()
        e = self.ingest(source(self.me))
        self.assertEqual((self.cap(e)["via"], self.cap(e)["vouched_by"]), (self.me, vid))
        s = self.ops.state()["sources"][e["id"]]
        self.assertEqual((s["role"], s["ceiling"], s["vouched_by"]), ("human", "verified", vid))
        status, out = self.raw("POST", "/v1/project/p/append", {"batch": [intent(e["id"])]})
        self.assertEqual(status, 200, out)

    def test_no_vouch_no_stamp_and_the_intent_is_refused(self):
        e = self.ingest(source(self.me))
        self.assertNotIn("vouched_by", self.cap(e))
        status, out = self.raw("POST", "/v1/project/p/append", {"batch": [intent(e["id"])]})
        self.assertEqual((status, out["error"]), (400, "not_human_source"))

    def test_a_revoked_vouch_stamps_nothing_new_and_leaves_old_stamps(self):
        vid = self.vouch()
        old = self.ingest(source(self.me), key="capture:%s:e1")
        self.co.append([{"kind": "retract", "body": {"target": vid}}], author=OWNER, operator=True)
        new = self.ingest(source(self.me, text="second"), key="capture:%s:e2")
        self.assertNotIn("vouched_by", self.cap(new))
        self.assertEqual(self.ops.state()["sources"][old["id"]]["vouched_by"], vid)  # permanent; redact is the remedy

    def test_a_vouch_for_another_project_does_not_count(self):
        q = ProjectStore(Path(self.temp.name) / "ops" / "q" / "memory.sqlite3", "q", backend=self.owner(project="q"))
        q.close()
        self.vouch(project="q")
        self.assertNotIn("vouched_by", self.cap(self.ingest(source(self.me))))

    def test_a_vouch_for_another_employee_does_not_count(self):
        self.vouch(employee="emp-other")
        self.assertNotIn("vouched_by", self.cap(self.ingest(source(self.me))))

    def test_null_auth_is_not_stamped(self):
        self.vouch()
        self.assertNotIn("vouched_by", self.cap(self.ingest(source(self.me, auth=None))))

    def test_a_claimed_role_other_than_human_is_not_stamped(self):
        self.vouch()
        self.assertNotIn("vouched_by", self.cap(self.ingest(source(self.me, role="secretary"))))

    def test_a_client_vouched_by_is_dropped(self):
        e = self.ingest(source(self.me, capture={"vouched_by": "co-forged"}), key="capture:%s:e1")
        self.assertNotIn("vouched_by", self.cap(e))
        vid = self.vouch()
        e = self.ingest(source(self.me, capture={"vouched_by": "co-forged"}, text="2"), key="capture:%s:e2")
        self.assertEqual(self.cap(e)["vouched_by"], vid)

    def test_a_plain_token_append_is_never_stamped(self):
        self.vouch()
        for cap in (None, {"vouched_by": "co-forged"}):
            status, out = self.raw("POST", "/v1/project/p/append", {"batch": [source(self.me, capture=cap)]})
            self.assertEqual(status, 200, out)
            c = self.cap(self.ops.entries()[-1])
            self.assertEqual(c["via"], self.me)
            self.assertNotIn("vouched_by", c)

    def test_owner_cli_sources_stay_unstamped_and_cannot_carry_vouched_by(self):  # D3 regression
        self.vouch()
        self.ops.append([source(self.me)], author="operator:david", operator=True)
        c = self.cap(self.ops.entries()[-1])
        self.assertNotIn("via", c)
        self.assertNotIn("vouched_by", c)
        with self.assertRaises(ProjectError) as cm:
            self.ops.append([source(self.me, capture={"vouched_by": "co-x"})], author="operator:david", operator=True)
        self.assertEqual(cm.exception.code, "server_stamp")


class NoTokenRouteVouches(VouchServer):
    def start(self, run):
        status, out = self.raw("POST", "/v1/runs/start", {"run": run, "host": "h"})
        self.assertEqual(status, 200, out)

    def test_company_append_cannot_create_or_retract_a_vouch(self):
        self.start("run-1")
        body = {"project": "p", "employee": self.me, "source": "s", "certainty": "stated"}
        status, out = self.raw("POST", "/v1/company/append",
                               {"batch": [{"kind": "vouch", "body": body}], "run": "run-1", "fenced": True})
        self.assertEqual((status, out["error"]), (403, "owner_only"))
        vid = self.vouch()
        status, out = self.raw("POST", "/v1/company/append",
                               {"batch": [{"kind": "retract", "body": {"target": vid}}], "run": "run-1",
                                "fenced": True})
        self.assertEqual((status, out["error"]), (403, "owner_only"))
        self.assertIn(vid, self.co.state()["vouches"])

    def test_project_routes_know_no_vouch_kind(self):
        body = {"project": "p", "employee": self.me, "source": "s", "certainty": "stated"}
        status, out = self.raw("POST", "/v1/project/p/append", {"batch": [{"kind": "vouch", "body": body}]})
        self.assertEqual((status, out["error"]), (400, "bad_kind"))
        status, out = self.raw("POST", "/v1/project/p/append",
                               {"batch": [{"kind": "vouch", "body": body}], "ingest": True})
        self.assertEqual((status, out["error"]), (400, "bad_ingest"))

    def test_the_owner_vouch_refuses_company_and_unknown_projects(self):  # condition 2, server copy
        for proj, code in (("company", "reserved_project"), ("nope", "unknown_project")):
            with self.assertRaises(ProjectError) as cm:
                self.vouch(project=proj)
            self.assertEqual(cm.exception.code, code)


class CompanyMayRead(VouchServer):
    """Low finding (P4b1): the company routes ask _ServerCompany.may_read, the one place for the read rule."""

    def test_reads_follow_may_read(self):
        with mock.patch.object(projectservice._ServerCompany, "may_read", lambda self, employee: False):
            for path in ("/v1/company/state", "/v1/company/entries"):
                status, out = self.raw("GET", path)
                self.assertEqual((status, out["error"]), (403, "no_grant"), path)
            status, meta = self.raw("GET", "/v1/company")
            self.assertEqual((status, meta["may_read"]), (200, False))
            self.assertNotIn("head_seq", meta)
        status, meta = self.raw("GET", "/v1/company")
        self.assertEqual((status, meta["may_read"]), (200, True))


@unittest.skipIf(psycopg is None, "needs psycopg")
class AppLoginCannotWriteOwnerEntries(VouchServer):
    """Finding (a): the relay_app login can't insert an owner-authored (operator:*) entry, in any project."""

    def insert(self, dsn, author, seq):
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("SELECT set_config('search_path', 'projects, pg_temp', false)")
            conn.execute("SELECT set_config('relay.tenant', 'tenant-a', false)")
            conn.execute("INSERT INTO entries (tenant_id, project, seq, id, batch, kind, author, run, at, body) "
                         "VALUES ('tenant-a', 'company', %s, %s, 'b', 'audit-probe', %s, NULL, 't', '{}')",
                         (seq, "co-raw-%d" % seq, author))

    def test_relay_app_insert_of_an_operator_author_is_refused(self):
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.insert(self.app_dsn, OWNER, 900)
        self.insert(self.app_dsn, self.me, 901)   # the control: the policy is about the author only
        self.insert(self.owner_dsn, OWNER, 902)   # the owner login still writes owner entries
