"""Storage P4c: an owner-granted vouch lets a company employee's authenticated human captures ground intents.

Codex plan r0 GO event-611e8651 (v1-v4 and conditions 1-3). The parts that need no Postgres are here; the server
routes are in test_p4c_vouch_pg.py.
"""

import tempfile
import unittest
from pathlib import Path

from synthetics import projectlog
from synthetics.projects import ProjectError, ProjectStore
from synthetics.roster import CompanyStore, company_fold

VESPER = "employee-0dd65b419de4483a8cefd6899bea5fa8"
CODEX = "employee-a22b6a2a8f524cd6b6800b0a620dbe06"
OWNER = "operator:david"


def person(pid, name, kind="employee"):
    return {"kind": "person", "body": {"id": pid, "kind": kind, "name": name, "source": "operator statement",
                                       "certainty": "stated"}}


def vouch(project, employee, note=None):
    body = {"project": project, "employee": employee, "source": "owner relay CLI", "certainty": "stated"}
    if note is not None:
        body["note"] = note
    return {"kind": "vouch", "body": body}


class VouchValidation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for p in ("alpha", "beta"):
            ProjectStore(self.root / "projects" / p / "memory.sqlite3", p).close()
        self.co = CompanyStore.at_root(self.root)
        self.co.append([person("david", "David", "human"), person(VESPER, "Vesper"), person(CODEX, "Codex")],
                       author=OWNER, operator=True)
        self.co.grant(VESPER, "write", by="david")

    def tearDown(self):
        self.co.close()
        self.tmp.cleanup()

    def op(self, batch):
        return self.co.append(batch, author=OWNER, operator=True)

    def refused(self, code, batch, **kw):
        with self.assertRaises(ProjectError) as cm:
            self.co.append(batch, **(kw or dict(author=OWNER, operator=True)))
        self.assertEqual(cm.exception.code, code, str(cm.exception))

    def test_owner_vouch_folds_with_provenance(self):
        res = self.op([vouch("alpha", VESPER, note="captures from the alpha channel")])
        st = self.co.state()
        (vid,) = st["vouches"]
        self.assertEqual(vid, res["ids"][0] if "ids" in res else vid)
        v = st["vouches"][vid]
        self.assertEqual((v["project"], v["employee"], v["by"]), ("alpha", VESPER, OWNER))
        self.assertEqual(v["note"], "captures from the alpha channel")
        self.assertTrue(v["at"])

    def test_a_session_cannot_vouch(self):
        self.refused("owner_only", [vouch("alpha", VESPER)], author=VESPER, operator=False)

    def test_reserved_company_project_refused(self):  # condition 2
        self.refused("reserved_project", [vouch("company", VESPER)])

    def test_unknown_project_refused(self):  # condition 2
        self.refused("unknown_project", [vouch("gamma", VESPER)])

    def test_unknown_or_non_employee_refused(self):
        self.refused("unknown_person", [vouch("alpha", "employee-nobody")])
        self.refused("unknown_person", [vouch("alpha", "david")])  # a human needs no vouch: not an employee

    def test_duplicate_active_vouch_refused(self):  # condition 1: refuse; unvouch retracts the one active vouch
        self.op([vouch("alpha", VESPER)])
        self.refused("already_vouched", [vouch("alpha", VESPER)])
        self.op([vouch("beta", VESPER)])      # another project is another pair
        self.op([vouch("alpha", CODEX)])      # another employee too
        self.assertEqual(len(self.co.state()["vouches"]), 3)

    def test_retract_then_vouch_again(self):
        self.op([vouch("alpha", VESPER)])
        (vid,) = self.co.state()["vouches"]
        self.op([{"kind": "retract", "body": {"target": vid}}])
        self.assertEqual(self.co.state()["vouches"], {})
        self.op([vouch("alpha", VESPER)])
        self.assertEqual(len(self.co.state()["vouches"]), 1)

    def test_a_session_cannot_retract_a_vouch(self):
        self.op([vouch("alpha", VESPER)])
        (vid,) = self.co.state()["vouches"]
        self.refused("owner_only", [{"kind": "retract", "body": {"target": vid}}], author=VESPER, operator=False)


def _e(seq, kind, author, body, eid=None):
    return {"seq": seq, "id": eid or "co-%d" % seq, "batch": "", "kind": kind, "author": author, "run": None,
            "at": "2026-12-10T00:00:%02dZ" % seq, "body": body}


class VouchFold(unittest.TestCase):
    """A log written past the engine (a stolen relay_app login) can't make an effective vouch or revoke one."""

    def test_vouch_counts_only_when_owner_authored(self):
        st = company_fold([_e(1, "vouch", VESPER, vouch("alpha", VESPER)["body"])])
        self.assertEqual(st["vouches"], {})
        st = company_fold([_e(1, "vouch", OWNER, vouch("alpha", VESPER)["body"])])
        self.assertEqual(list(st["vouches"]), ["co-1"])

    def test_retract_of_a_vouch_counts_only_when_owner_authored(self):
        v = _e(1, "vouch", OWNER, vouch("alpha", VESPER)["body"])
        st = company_fold([v, _e(2, "retract", VESPER, {"target": "co-1"})])
        self.assertEqual(list(st["vouches"]), ["co-1"])
        st = company_fold([v, _e(2, "retract", OWNER, {"target": "co-1"})])
        self.assertEqual(st["vouches"], {})


def _src(seq, *, via=None, vouched_by=None, role="human", auth=("fieldpost",)):
    cap = {}
    if via is not None:
        cap["via"] = via
    if vouched_by is not None:
        cap["vouched_by"] = vouched_by
    origin = {"role": role, "home": via, "source": "fieldpost", "sender": "david",
              "auth": {"channel": auth[0]} if auth else None}
    return {"seq": seq, "id": "pm-s%d" % seq, "batch": "", "kind": "source", "author": "ingest:fieldpost",
            "run": None, "at": "t", "body": {"origin": origin, "capture": cap, "quote_source": "event"}}


class VouchedSourceFold(unittest.TestCase):
    def test_vouched_authenticated_human_capture_is_human_and_verified(self):
        s = projectlog.fold([_src(1, via=VESPER, vouched_by="co-9")])["sources"]["pm-s1"]
        self.assertEqual(s["role"], "human")
        self.assertEqual((s["via"], s["vouched_by"]), (VESPER, "co-9"))
        self.assertEqual(s["ceiling"], "verified")

    def test_unvouched_token_capture_stays_other(self):  # regression: P4 k3(b)
        s = projectlog.fold([_src(1, via=VESPER)])["sources"]["pm-s1"]
        self.assertEqual((s["role"], s["claimed_role"], s["ceiling"]), ("other", "human", "observed"))
        self.assertNotIn("vouched_by", s)

    def test_vouched_by_without_via_is_ignored(self):  # a local log: judged as today
        s = projectlog.fold([_src(1, vouched_by="co-9", auth=None)])["sources"]["pm-s1"]
        self.assertNotIn("vouched_by", s)
        self.assertEqual(s["ceiling"], "observed")
        # Authenticated human, no via: only the missing server stamp keeps vouched_by out (f2 survived on auth=None).
        intent = {"seq": 2, "id": "pm-i", "batch": "", "kind": "intent", "author": VESPER, "run": None, "at": "t",
                  "body": {"title": "t", "sources": ["pm-s1"], "claims": [{"cid": "c1", "text": "x"}]}}
        st = projectlog.fold([_src(1, vouched_by="co-9"), intent])
        s = st["sources"]["pm-s1"]
        self.assertNotIn("vouched_by", s)
        self.assertNotIn("via", s)
        self.assertEqual((s["role"], s["ceiling"]), ("human", "verified"))
        self.assertNotIn("vouched by owner grant co-9", st["records"]["pm-i"]["flags"])

    def test_vouched_but_claimed_role_not_human_stays_other(self):
        s = projectlog.fold([_src(1, via=VESPER, vouched_by="co-9", role="secretary")])["sources"]["pm-s1"]
        self.assertEqual(s["role"], "other")

    def test_vouched_with_null_auth_stays_other(self):  # the server never stamps one; a forged log can't use it
        s = projectlog.fold([_src(1, via=VESPER, vouched_by="co-9", auth=None)])["sources"]["pm-s1"]
        self.assertEqual(s["role"], "other")

    def test_intent_on_a_vouched_source_is_not_flagged_token_claimed(self):
        intent = {"seq": 2, "id": "pm-i", "batch": "", "kind": "intent", "author": VESPER, "run": None, "at": "t",
                  "body": {"title": "t", "sources": ["pm-s1"], "claims": [{"cid": "c1", "text": "x"}]}}
        rec = projectlog.fold([_src(1, via=VESPER, vouched_by="co-9"), intent])["records"]["pm-i"]
        self.assertNotIn("token-claimed-source", rec["flags"])
        self.assertEqual(rec["ceiling"], "verified")


class LocalAppendRefusesVouchedBy(unittest.TestCase):
    """Only the company server stamps vouched_by; a local append that carries one is refused."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ps = ProjectStore(Path(self.tmp.name) / "p" / "memory.sqlite3", "p")

    def tearDown(self):
        self.ps.close()
        self.tmp.cleanup()

    def test_refused_even_for_the_operator(self):
        item = {"kind": "source", "bytes": "hello",
                "body": {"origin": {"role": "human"}, "capture": {"via": VESPER, "vouched_by": "co-1"}}}
        with self.assertRaises(ProjectError) as cm:
            self.ps.append([item], author="ingest:fieldpost", operator=True)
        self.assertEqual(cm.exception.code, "server_stamp")


class VouchLabels(unittest.TestCase):
    """Codex (event-611e8651): "vouched by owner grant <id>" wherever the role or a ceiling built on it is shown."""

    def entries(self):
        intent = {"seq": 2, "id": "pm-i", "batch": "", "kind": "intent", "author": VESPER, "run": None, "at": "t",
                  "body": {"title": "ship it", "sources": ["pm-s1"], "claims": [{"cid": "c1", "text": "x"}]}}
        return [_src(1, via=VESPER, vouched_by="co-9"), intent]

    def test_flag_digest_and_view(self):
        from synthetics import contextbudget, projectview
        rec = projectlog.fold(self.entries())["records"]["pm-i"]
        self.assertIn("vouched by owner grant co-9", rec["flags"])
        self.assertIn("(vouched by owner grant co-9)", contextbudget._digest_line(rec))
        plain = dict(rec, flags=["observed-only"])
        self.assertNotIn("vouched", contextbudget._digest_line(plain))
        self.assertIn("vouched by owner grant co-9", projectview.render(self.entries(), "p"))

    def test_lookout_sources_and_threads(self):
        from synthetics import lookout
        with tempfile.TemporaryDirectory() as root:
            html = lookout.sources_table(root, "p", self.entries(), {"pm-s1": "please ship it"})
        self.assertIn("vouched by owner grant co-9", html)
        (row,) = lookout.messages(self.entries(), {"pm-s1": "please ship it"})
        self.assertEqual((row["role"], row["vouched_by"], row["claimed_role"]), ("human", "co-9", None))
        (row,) = lookout.messages([_src(1, via=VESPER)], {"pm-s1": "x"})
        self.assertEqual((row["role"], row["vouched_by"], row["claimed_role"]), ("other", None, "human"))

    def test_intent_refusal_names_the_vouch_remedy(self):
        with tempfile.TemporaryDirectory() as tmp:
            ps = ProjectStore(Path(tmp) / "p" / "memory.sqlite3", "p")
            try:
                ps.append([{"kind": "source", "bytes": "x",
                            "body": {"origin": {"role": "human", "auth": {"channel": "f"}},
                                     "capture": {"via": VESPER}}}], author="ingest:f", operator=True)
                sid = ps.entries()[-1]["id"]
                with self.assertRaises(ProjectError) as cm:
                    ps.append([{"kind": "intent", "body": {"title": "t", "sources": [sid],
                                                           "claims": [{"cid": "c1", "text": "x"}]}}],
                              author="operator:x", operator=True)
                self.assertEqual(cm.exception.code, "not_human_source")
                self.assertIn("company vouch", str(cm.exception))
            finally:
                ps.close()


if __name__ == "__main__":
    unittest.main()
