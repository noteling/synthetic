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
