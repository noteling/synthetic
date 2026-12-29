"""Many processes export one project: every row lands in log.jsonl once, and an older log with repeats still imports."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics.projects import ProjectError, ProjectStore
from synthetics.projectservice import _ServerCompany, _ServerProject
from synthetics.projectstore import SqliteProjectBackend

REPO = Path(__file__).resolve().parent.parent
WRITER = """
import sys, time
from pathlib import Path
from synthetics.projects import ProjectStore
path, who, go = sys.argv[1], sys.argv[2], Path(sys.argv[3])
with ProjectStore(path, "p") as ps:
    print("ready", flush=True)
    while not go.exists():
        time.sleep(0.005)
    for n in range(12):
        ps.append([{"kind": "post", "body": {"topic": who, "body": "note %d" % n}}], author=who, run=None,
                  key="%s-%d" % (who, n))
"""


class ExportOnce(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "p" / "memory.sqlite3"
        self.path.parent.mkdir()

    def post(self, ps, n):
        ps.append([{"kind": "post", "body": {"topic": "t", "body": "note %d" % n}}], author="a", run=None,
                  key="k%d" % n)

    def seqs(self):
        return [json.loads(line)["seq"] for line in (self.path.parent / "log.jsonl").read_text().splitlines()]

    def test_processes_writing_at_once_export_each_row_once_in_order(self):
        ProjectStore(self.path, "p").close()
        go = self.root / "go"
        env = dict(os.environ, PYTHONPATH=str(REPO))
        procs = [subprocess.Popen([sys.executable, "-c", WRITER, str(self.path), "w%d" % i, str(go)], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(4)]
        try:
            for p in procs:
                self.assertEqual(p.stdout.readline(), "ready\n")
            go.touch()
            for p in procs:
                _, err = p.communicate(timeout=60)
                self.assertEqual(p.returncode, 0, err)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.communicate()
        self.assertEqual(self.seqs(), list(range(1, 49)))

    def test_a_second_export_waits_for_the_first(self):
        """The race, made certain: the second store exports while the first is between its read and its write."""
        with ProjectStore(self.path, "p") as ps:
            self.post(ps, 1)
            ps.backend.meta_put("export_through", "0")
            (self.path.parent / "log.jsonl").unlink()
            child = ("import sys\nfrom synthetics.projects import ProjectStore\n"
                     "with ProjectStore(sys.argv[1], 'p') as ps:\n    print('ready', flush=True)\n    ps.export()\n")
            entries, procs = ps.entries, []

            def slow(*args, **kwargs):
                rows = entries(*args, **kwargs)
                if not procs:
                    p = subprocess.Popen([sys.executable, "-c", child, str(self.path)], stdout=subprocess.PIPE,
                                         text=True, env=dict(os.environ, PYTHONPATH=str(REPO)))
                    procs.append(p)
                    self.assertEqual(p.stdout.readline(), "ready\n")
                    try:
                        p.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        pass  # it waits for our lock, as it should
                    else:
                        self.fail("the second export did not wait")
                return rows
            ps.entries = slow
            try:
                ps.export()
            finally:
                for p in procs:
                    try:
                        p.communicate(timeout=30)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.communicate()
        self.assertEqual(self.seqs(), [1])

    def test_a_log_with_exact_repeats_imports_once(self):
        with ProjectStore(self.path, "p") as ps:
            for n in range(3):
                self.post(ps, n)
            head, state = ps.head_seq(), ps.state()
        one, two, three = (self.path.parent / "log.jsonl").read_text().splitlines()
        old = self.root / "old.jsonl"
        old.write_text("\n".join([one, two, two, one, three]) + "\n")
        with ProjectStore.import_jsonl(old, self.root / "copy" / "memory.sqlite3", "p") as cp:
            self.assertEqual((cp.head_seq(), cp.state()), (head, state))

    def test_two_different_rows_with_one_seq_are_refused(self):
        with ProjectStore(self.path, "p") as ps:
            self.post(ps, 1)
        line = (self.path.parent / "log.jsonl").read_text()
        old = self.root / "old.jsonl"
        old.write_text(line + line.replace("note 1", "note 2"))
        with self.assertRaises(ProjectError) as cm:
            ProjectStore.import_jsonl(old, self.root / "copy" / "memory.sqlite3", "p")
        self.assertEqual(cm.exception.code, "conflicting_rows")

    def log(self):
        return (self.path.parent / "log.jsonl").read_text()

    def test_a_redaction_says_when_the_file_still_holds_the_text_and_the_next_export_removes_it(self):
        with ProjectStore(self.path, "p") as ps:
            secret = ps.append([{"kind": "post", "body": {"topic": "t", "body": "SECRET"}}], author="a", run=None,
                               key="s")["ids"][0]
            with mock.patch.object(ProjectStore, "_export_lock", side_effect=PermissionError("no lock file")):
                with self.assertRaises(ProjectError) as cm:
                    ps.redact(secret, reason="r", by="b")
            self.assertEqual(cm.exception.code, "redact_rebuild_failed")
            self.assertIn(secret + " is redacted in the project log", str(cm.exception))
            self.assertIn("SECRET", self.log())
            self.post(ps, 1)
        self.assertNotIn("SECRET", self.log())
        self.assertEqual(self.seqs(), [1, 2, 3])

    def test_a_rebuild_cut_short_leaves_the_old_file_whole(self):
        with ProjectStore(self.path, "p") as ps:
            for n in range(3):
                self.post(ps, n)
            before = self.log()
            child = ("import os, sys\nimport synthetics.projects as projects\n"
                     "ps = projects.ProjectStore(sys.argv[1], 'p')\ncanon, n = projects._canon, []\n"
                     "def cut(value):\n    n.append(1)\n    if len(n) == 2:\n        os._exit(9)\n"
                     "    return canon(value)\n"
                     "projects._canon = cut\nps.export(rebuild=True)\n")
            done = subprocess.run([sys.executable, "-c", child, str(self.path)], timeout=60,
                                  env=dict(os.environ, PYTHONPATH=str(REPO)))
            self.assertEqual(done.returncode, 9)
            self.assertEqual(self.log(), before)
            self.post(ps, 3)
        self.assertEqual(self.seqs(), [1, 2, 3, 4])

    def test_a_redaction_killed_before_or_during_the_rewrite_is_finished_by_the_next_write(self):
        cuts = {"before": "ProjectStore._write_export = lambda ps, rebuild: os._exit(9)\n",
                "during": "write, canon = ProjectStore._write_export, projects._canon\n"
                          "def spy(ps, rebuild):\n    n = []\n    def cut(value):\n        n.append(1)\n"
                          "        if len(n) == 2:\n            os._exit(9)\n        return canon(value)\n"
                          "    projects._canon = cut\n    try:\n        return write(ps, rebuild)\n"
                          "    finally:\n        projects._canon = canon\n"
                          "ProjectStore._write_export = spy\n"}
        for when, cut in cuts.items():
            with self.subTest(when), ProjectStore(self.root / when / "memory.sqlite3", "p") as ps:
                log = self.root / when / "log.jsonl"
                secret = ps.append([{"kind": "post", "body": {"topic": "t", "body": "SECRET"}}], author="a", run=None,
                                   key="s")["ids"][0]
                self.post(ps, 1)
                child = ("import os, sys\nimport synthetics.projects as projects\n"
                         "from synthetics.projects import ProjectStore\nps = ProjectStore(sys.argv[1], 'p')\n" + cut +
                         "ps.redact(sys.argv[2], reason='r', by='b')\n")
                done = subprocess.run([sys.executable, "-c", child, str(self.root / when / "memory.sqlite3"), secret],
                                      timeout=60, env=dict(os.environ, PYTHONPATH=str(REPO)))
                self.assertEqual(done.returncode, 9)
                self.assertIn("SECRET", log.read_text())
                self.post(ps, 2)
                self.assertNotIn("SECRET", log.read_text())
                self.assertEqual([json.loads(line)["seq"] for line in log.read_text().splitlines()], [1, 2, 3, 4])

    def test_a_rewrite_keeps_the_file_private(self):
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        with ProjectStore(self.path, "p") as ps:
            self.post(ps, 1)
            ps.rebuild_export()
        self.assertEqual((self.path.parent / "log.jsonl").stat().st_mode & 0o777, 0o600)

    def test_a_failed_append_export_keeps_the_append_and_an_explicit_rebuild_reports_it(self):
        with ProjectStore(self.path, "p") as ps:
            self.post(ps, 1)
            with mock.patch.object(ProjectStore, "_export_lock", side_effect=PermissionError("no lock file")):
                self.post(ps, 2)
                self.assertEqual((ps.head_seq(), ps.export()), (2, 1))
                with self.assertRaises(ProjectError) as cm:
                    ps.rebuild_export()
            self.assertEqual(cm.exception.code, "export_rebuild_failed")
            self.assertEqual(ps.export(), 2)
        self.assertEqual(self.seqs(), [1, 2])

    def test_the_company_server_redacts_without_an_export_file(self):
        ps = _ServerProject(SqliteProjectBackend(self.path), "p")
        self.addCleanup(ps.close)
        secret = ps.append([{"kind": "post", "body": {"topic": "t", "body": "SECRET"}}], author="a", run=None,
                           key="s")["ids"][0]
        self.assertEqual(ps.redact(secret, reason="r", by="b")["redacted"], secret)
        self.assertNotIn("SECRET", json.dumps(ps.entries()))
        self.assertEqual(_ServerCompany(ps.backend).rebuild_export(), 0)


if __name__ == "__main__":
    unittest.main()
