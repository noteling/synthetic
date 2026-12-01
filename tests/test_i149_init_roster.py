"""#149: init --human/--by naming a company person, and init never writing into a home it didn't create."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synthetics import capture
from synthetics.roster import CompanyStore, company_path
from synthetics.store import Store

ROOT = Path(__file__).resolve().parents[1]
ROWAN = "employee-28ed6d90e0fe4b42b64bae0e41e82cba"


def tree(path):
    """Every file under path with its sha256 (None for directories); {} when path doesn't exist.

    SQLite's -wal/-shm side files are left out: the read-only identity check (sqlro.connect_ro) may create or
    refresh them like any WAL reader (sqlro.py docstring); the database file itself is hashed."""
    path = Path(path)
    if not path.exists():
        return {}
    out = {}
    for p in sorted(path.rglob("*")):
        if p.name.endswith(("-wal", "-shm")):
            continue
        out[str(p.relative_to(path))] = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
    return out


def home_state(home):
    db = sqlite3.connect(str(Path(home) / "state.sqlite3"))
    try:
        events = [json.loads(d) for (d,) in db.execute("SELECT data FROM events")]
        entities = [json.loads(d) for (d,) in db.execute("SELECT data FROM entities")]
    finally:
        db.close()
    welcome = [e["sender"] for e in events if e.get("external_id") == "welcome"]
    people = sorted((e["id"], e["kind"]) for e in entities if e["kind"] != "self")
    return welcome, people


class InitRosterTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = dict(os.environ, PYTHONPATH=str(ROOT))
        self.env.pop("SYNTHETICS_SESSION_RUN", None)  # owner actor, as tests/test_humans_cli.py

    def roster(self):
        with CompanyStore.at_root(self.root) as co:
            co.append([{"kind": "person", "body": {"id": ROWAN, "kind": "employee", "name": "Rowan", "role": "r",
                                                    "source": "operator statement", "certainty": "stated"}},
                       {"kind": "alias", "body": {"alias": "rowan", "id": ROWAN, "source": "operator statement",
                                                  "certainty": "stated"}}], author="operator", operator=True)

    def cli(self, home, *args):
        return subprocess.run([sys.executable, "-m", "synthetics", "--home", str(home)] + list(args),
                              capture_output=True, text=True, env=self.env, cwd=str(ROOT))

    def init(self, home, *extra):
        return self.cli(home, "init", "--name", "Sam", "--role", "tester", *extra)

    # T1 + T8
    def test_t1_human_roster_id(self):
        self.roster()
        home = self.root / "h"
        out = self.init(home, "--human", ROWAN)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(home_state(home), ([ROWAN], []))  # welcome from the ID, no private entity
        self.assertEqual(json.loads(out.stdout)["colleague"], {"id": ROWAN, "company_person": True})
        self.assertEqual(capture.default_human(home), ROWAN)

    # T2
    def test_t2_human_alias(self):
        self.roster()
        home = self.root / "h"
        out = self.init(home, "--human", "rowan")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(home_state(home), ([ROWAN], []))
        self.assertEqual(json.loads(out.stdout)["colleague"], {"id": ROWAN, "company_person": True})
        self.assertEqual(capture.default_human(home), "rowan")  # trust config kept exactly as given

    # T3
    def test_t3_by_roster_id(self):
        self.roster()
        home = self.root / "h"
        out = self.init(home, "--by", ROWAN)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(home_state(home), ([ROWAN], []))
        self.assertEqual(capture.humans(home)["senders"], [])
        # an existing humans.json naming someone else: --by still wins, same as before
        home2 = self.root / "h2"
        home2.mkdir(mode=0o700)
        capture.write_humans(home2, {"default_human": "ana", "senders": ["ana"], "channel_prefixes": []})
        out = self.init(home2, "--by", "Rowan")  # by name
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(home_state(home2), ([ROWAN], []))
        self.assertEqual(capture.default_human(home2), "ana")

    # T4 (control: unchanged behaviour outside the roster)
    def test_t4_non_roster_human(self):
        self.roster()
        home = self.root / "h"
        out = self.init(home, "--human", "ana")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(home_state(home), (["ana"], [("ana", "person")]))

    # T8
    def test_t8_output_reports_non_company_colleague(self):
        self.roster()
        out = self.init(self.root / "h", "--human", "ana")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["colleague"], {"id": "ana", "company_person": False})

    # T5
    def test_t5_no_company_log_is_not_created(self):
        home = self.root / "h"
        out = self.init(home, "--human", "ana")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(home_state(home), (["ana"], [("ana", "person")]))
        self.assertFalse((self.root / "company").exists())

    # T6
    def test_t6_refused_init_writes_nothing(self):
        home = self.root / "h"
        out = self.init(home, "--by", "ana")
        self.assertEqual(out.returncode, 0, out.stderr)
        before = tree(self.root)
        out = self.init(home, "--by", "ana")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("already initialized", out.stderr)
        self.assertEqual(tree(self.root), before)
        self.assertFalse((self.root / "company").exists())  # C2
        # refused in validation on a fresh home: no directory at all
        out = self.init(self.root / "p", "--human", "ana", "--profile", "no-such-profile")
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse((self.root / "p").exists())
        self.assertFalse((self.root / "company").exists())

    def test_t6_colleague_name_naming_company_person_refused_before_write(self):
        self.roster()
        home = self.root / "n"
        before = tree(self.root)
        out = self.init(home, "--human", "ana", "--colleague-name", "Rowan")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("use_company_person", out.stderr)
        self.assertFalse(home.exists())
        self.assertEqual(tree(self.root), before)

    # T7
    def test_t7_half_made_home_named_and_left_alone(self):
        self.roster()
        home = self.root / "h"
        home.mkdir(mode=0o700)
        capture.write_humans(home, {"default_human": ROWAN, "senders": [ROWAN], "channel_prefixes": []})
        with Store(home) as store:  # what a pre-#149 failed init left: identity, no welcome, no entity
            ident = store.initialize("Sam", "tester")
        before = tree(self.root)
        for extra in (["--human", ROWAN], ["--by", ROWAN], []):
            out = self.init(home, *extra)
            self.assertNotEqual(out.returncode, 0)
            self.assertIn("no welcome event", out.stderr)
            self.assertIn("#149", out.stderr)
            self.assertIn(ident["id"], out.stderr)
            self.assertIn("Move the directory aside", out.stderr)
            self.assertEqual(tree(self.root), before)

    # C1
    def test_c1_unreadable_company_log_refuses_before_write(self):
        path = company_path(self.root)
        path.parent.mkdir(mode=0o700)
        path.write_bytes(b"this is not a sqlite database at all" * 64)
        before = tree(self.root)
        home = self.root / "h"
        out = self.init(home, "--human", "ana")
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse(home.exists())
        self.assertEqual(tree(self.root), before)


if __name__ == "__main__":
    unittest.main()
