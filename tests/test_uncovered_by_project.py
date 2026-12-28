"""Gap 12-06: the snapshot's project_uncovered count is broken down per readable project (additive field)."""
import os
import tempfile
import unittest
from pathlib import Path

from synthetics import capture
from synthetics.projects import ProjectStore
from synthetics.store import Store
from tests.humans_fixture import write_host_humans

T = "codex:00000000-0000-4000-8000-000000000002"
OTHER = "employee-other"


class UncoveredByProjectTest(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SYNTHETICS_SESSION_RUN", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "vesper")
        write_host_humans(self.store.home)
        self.me = self.store.initialize("Vesper", "maintainer", "test")["id"]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def ps(self, project):
        return ProjectStore(self.root / "projects" / project / "memory.sqlite3", project)

    def source(self, project, author, text):
        ev = self.store.feed("david", text, source="codex-desktop:x", thread=T)
        return capture.promote(self.store, project, event_id=ev["id"], text=text, author=author)["ids"][0]

    def build(self):
        # alpha: this home may write; 1 uncovered source.
        with self.ps("alpha") as ps:
            ps.grant(self.me, "write", by="op")
        self.source("alpha", self.me, "alpha one")
        # beta: this home may only read; 2 uncovered sources written by another employee.
        with self.ps("beta") as ps:
            ps.grant(self.me, "read", by="op")
            ps.grant(OTHER, "write", by="op")
        self.source("beta", OTHER, "beta one")
        self.source("beta", OTHER, "beta two")
        # gamma: this home can't read it; its source never counts.
        with self.ps("gamma") as ps:
            ps.grant(OTHER, "write", by="op")
        self.source("gamma", OTHER, "gamma one")
        # delta: readable and fully considered; it has nothing to report.
        with self.ps("delta") as ps:
            ps.grant(self.me, "write", by="op")
        sid = self.source("delta", self.me, "delta one")
        with self.ps("delta") as ps:
            ps.append([{"kind": "considered", "body": {"source": sid, "reason": "seen"}}], author=self.me)

    def page(self, **args):
        from synthetics.mcp import Server
        return Server(self.store).call("project_uncovered", args)

    def test_page_across_projects_while_first_page_still_pending(self):
        self.build()
        first = self.page(limit=1)
        self.assertEqual(first["project"][0]["project"], "alpha")
        self.assertIsNotNone(first["next_cursor"])
        second = self.page(limit=1, cursor=first["next_cursor"])
        self.assertEqual(second["project"][0]["project"], "beta")
        self.assertIsNotNone(second["next_cursor"])
        third = self.page(limit=1, cursor=second["next_cursor"])
        self.assertIsNone(third["next_cursor"])
        self.assertEqual(second["project"] + third["project"], self.page(project="beta")["project"])
        self.assertEqual(third["project_total"], 3)
        self.assertEqual(first, self.page(limit=1))

    def test_scoped_sequence_and_resume_after_coverage(self):
        self.build()
        first, last = self.page(project="beta")["project"]
        self.assertEqual(self.page(project="beta", cursor=first["seq"])["project"], [last])
        token = self.page(limit=2)["next_cursor"]
        with self.ps("beta") as ps:
            ps.append([{"kind": "considered", "body": {"source": first["id"], "reason": "seen"}}], author=OTHER)
        self.assertEqual(self.page(cursor=token)["project"], [last])
        with self.ps("beta") as ps:
            ps.revoke(self.me, by="op")
        resumed = self.page(cursor=token)
        self.assertEqual(resumed["project"], [])
        self.assertEqual(resumed["project_total"], 1)
        self.assertIsNone(resumed["next_cursor"])

    def test_mixed_streams_finish_independently(self):
        self.build()
        ids = [self.store.feed("david", str(i), source="codex-desktop:x", thread=T)["id"] for i in range(4)]
        for scope in ({}, {"project": "alpha"}):
            expected = self.page(**scope)["project"]
            pages = [self.page(limit=1, **scope)]
            for _ in range(3):
                pages.append(self.page(limit=1, cursor=pages[-1]["next_cursor"], **scope))
            self.assertEqual([r for p in pages for r in p["project"]], expected)
            self.assertEqual([r["event_id"] for p in pages for r in p["private"]], ids)
            self.assertIsNone(pages[-1]["next_cursor"])

    def test_private_ends_first_and_project_sequences_overlap(self):
        self.build()
        self.source("alpha", self.me, "alpha two")
        self.store.feed("david", "private", source="codex-desktop:x", thread=T)
        first = self.page(limit=2)
        self.assertEqual(len(first["private"]), 1)
        second = self.page(limit=2, cursor=first["next_cursor"])
        self.assertEqual(second["private"], [])
        self.assertEqual(second["project"], self.page(project="beta")["project"])
        self.assertEqual(first["project"][0]["seq"], second["project"][0]["seq"])
        self.assertIsNone(second["next_cursor"])

    def test_malformed_cursor_rejected(self):
        token = {"project": "alpha", "seq": 1, "private": 0}
        for bad in (True, -1, {}, dict(token, seq=False), dict(token, private=2**63), dict(token, extra=0)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.page(cursor=bad)

    def test_snapshot_breaks_count_down_per_project_and_keeps_total(self):
        self.build()
        got = self.store.context()["project_uncovered"]
        self.assertEqual(got["project"], 3)
        self.assertEqual(got["by_project"], {"alpha": 1, "beta": 2})
        self.assertEqual(got["project"], sum(got["by_project"].values()))
        self.assertEqual((got["private"], got["private_more"]), (0, False))

    def test_by_project_follows_the_tool_scoped_totals(self):
        self.build()
        got = capture.uncovered_counts(self.store, self.me)
        for name in ("alpha", "beta"):
            self.assertEqual(got["by_project"][name],
                             capture.uncovered(self.store, self.me, projects=[name])["project_total"])
        rep = capture.uncovered(self.store, self.me)
        self.assertEqual(rep["project_total"], got["project"])
        # The tool's report keeps its shape: the split is a snapshot field only.
        self.assertEqual(set(rep), {"project", "project_total", "private", "next_cursor", "uncovered_from_seq"})

    def test_by_project_counts_beyond_the_report_page(self):
        with self.ps("alpha") as ps:
            ps.grant(self.me, "write", by="op")
        for i in range(60):
            self.source("alpha", self.me, "alpha %d" % i)
        got = self.store.context()["project_uncovered"]
        self.assertFalse(got["private_more"])
        first = self.page(limit=50)
        self.assertIsNotNone(first["next_cursor"])
        tail = self.page(limit=50, cursor=first["next_cursor"])
        self.assertEqual(len(tail["project"]), 10)
        self.assertGreater(tail["project"][0]["seq"], first["project"][-1]["seq"])
        self.assertIsNone(tail["next_cursor"])
        self.assertEqual((got["project"], got["by_project"]), (60, {"alpha": 60}))

    def test_no_uncovered_project_keeps_the_old_shape(self):
        with self.ps("delta") as ps:
            ps.grant(self.me, "write", by="op")
        sid = self.source("delta", self.me, "delta one")
        with self.ps("delta") as ps:
            ps.append([{"kind": "considered", "body": {"source": sid, "reason": "seen"}}], author=self.me)
        self.assertEqual(self.store.context()["project_uncovered"], {"project": 0, "private": 0, "private_more": False})


if __name__ == "__main__":
    unittest.main()
