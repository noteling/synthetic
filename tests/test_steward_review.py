"""Rehearsal only: real local company and running sessions under a disposable account."""
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from synthetics import authority, cli
from synthetics.store import Store
from tests.test_steward import ID, MANIFEST, NOW, TEXT, golden

LISTED = "--all-contributors-listed"
CHECKED = "--reviewed-provenance-and-effects"


@unittest.skipIf(os.geteuid() == 0, "requires non-root account")
class Company(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.private = self.root / ".synthetics-steward"
        self.db = self.private / "dry.sqlite3"
        self.folder = self.private / "inbox" / ID
        for d in [self.private, self.folder.parent, self.folder]:
            d.mkdir(mode=0o700)
        self.ids, self.homes, self.runs = {}, {}, {}
        self.now = NOW
        for p in [patch.dict(os.environ, {"HOME": str(self.root)}, clear=True),
                  patch("pwd.getpwuid", return_value=SimpleNamespace(pw_dir=str(self.root)))]:
            p.start()
            self.addCleanup(p.stop)
        for name in ["author", "one", "two", "other"]:
            home = self.homes[name] = self.root / "team" / name
            with Store(home) as s:
                self.ids[name] = s.initialize(name, "employee")["id"]
                self.runs[name] = s.run_begin()["id"]
            self.roster("put", self.ids[name], "--name", name, "--kind", "employee")
        self.scope = [self.ids[n] for n in ("one", "two")]
        self.bundle("author")

    def roster(self, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--home", str(self.homes["author"]), "roster", "company",
                                       *args, "--by", "operator", "--source", "test"]), 0)

    def bundle(self, *names):
        raw = json.dumps(dict(MANIFEST, contributors=[self.ids[n] for n in names])).encode()
        for name, data in [("manifest.json", raw), ("evidence.txt", TEXT)]:
            path = self.folder / name
            path.write_bytes(data)
            path.chmod(0o600)
        self.digest = golden(raw)

    def call(self, actor, cmd, *args, error=False):
        env = {} if not actor else {authority.SESSION_ENV: self.runs[actor],
                                    authority.HOME_ENV: str(self.homes[actor])}
        out = io.StringIO()
        # Deliberately different from reviewer home: --home must never select the actor.
        with patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = cli.main(["--home", str(self.homes["author"]), "steward", "dry-" + cmd, *args])
        self.assertEqual(rc, int(error), out.getvalue())
        for secret in ("sentinel", str(self.root)):
            self.assertNotIn(secret, out.getvalue())
        result = json.loads(out.getvalue())
        self.assertIs(result["dry_run"], True)
        self.assertIs(result["approved"], False)
        self.assertIs(result["executable"], False)
        self.assertEqual(bool(result.get("error")), error)
        self.assertFalse((self.root / "Synthetics-meetings").exists())
        return result

    def init(self, *extra):
        p = patch("synthetics.steward_review._now", side_effect=lambda: self.now)
        p.start()
        self.addCleanup(p.stop)
        self.call(None, "init", *self.scope, *extra)
        self.assertEqual(self.db.stat().st_mode & 0o7777, 0o600)

    def submit(self):
        result = self.call("author", "submit", ID, self.digest, LISTED)
        self.assertEqual(result["submitter"], self.ids["author"])
        self.assertEqual(result["report"]["digest"], self.digest)
        self.assertRegex(result["id"], "^[0-9a-f]{32}$")
        self.assertRegex(result["review_digest"], "^[0-9a-f]{64}$")
        return result["id"], result["review_digest"]

    def quorum(self):
        pair = self.submit()
        for who in ("one", "two"):
            self.call(who, "approve", *pair, CHECKED)
        self.call("author", "verify", *pair)
        return pair


class Review(Company):
    def test_cli_owner_and_scope(self):
        self.assertEqual(self.call("one", "init", *self.scope, error=True)["error"], "owner_required")
        for scope in [self.scope[:1], self.scope[:1]*2, ["one", self.scope[1]],
                      [self.scope[0], "employee-" + "f"*32]]:
            self.call(None, "init", *scope, error=True)
        self.assertFalse(self.db.exists())
        self.init()
        self.call(None, "init", *self.scope, error=True)
        self.call("one", "reset", *self.scope, error=True)
        self.call(None, "submit", ID, self.digest, LISTED, error=True)

    def test_attestations_and_conflicts(self):
        self.init(self.ids["author"])
        self.call("author", "submit", ID, self.digest, error=True)
        self.call("other", "submit", ID, self.digest, LISTED, error=True)
        self.call("author", "submit", ID, "0"*64, LISTED, error=True)
        self.bundle("author", "one")
        pair = self.submit()
        for who in ["author", "one", "other", None]:
            self.call(who, "approve", *pair, CHECKED, error=True)
        self.call("two", "approve", *pair, error=True)
        self.call("two", "approve", *pair, CHECKED)
        self.call("author", "verify", *pair, error=True)

    def test_quorum_replay_and_audit(self):
        self.init()
        pair = self.submit()
        self.call("one", "approve", *pair, CHECKED)
        self.call("one", "approve", *pair, CHECKED, error=True)
        self.call("author", "verify", *pair, error=True)
        self.call("two", "approve", *pair, CHECKED)
        self.call("author", "verify", *pair)
        again = self.submit()
        for a, b in zip(pair, again):
            self.assertNotEqual(a, b)
        self.call("two", "approve", again[0], pair[1], CHECKED, error=True)
        self.call("author", "verify", *again, error=True)
        self.call("author", "revoke", *pair, error=True)
        self.call("one", "revoke", *pair)
        self.call("one", "revoke", *pair)
        self.call("author", "verify", *pair, error=True)
        self.call("two", "approve", *pair, CHECKED, error=True)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            rows = db.execute("SELECT * FROM audit").fetchall()
        self.assertEqual(len(rows), 15)
        self.assertIn(self.runs["two"], str(rows))
        self.assertNotIn(str(self.root), str(rows))
        self.assertNotIn("sentinel", str(rows))

    def test_revoke_after_drift_and_removal(self):
        self.init()
        pair = self.quorum()
        self.roster("retire", self.ids["one"], "--reason", "test")
        self.call("author", "verify", *pair, error=True)
        self.call(None, "reset", self.ids["two"], self.ids["other"])
        self.now += dt.timedelta(seconds=1)
        (self.folder / "manifest.json").unlink()
        self.call("one", "revoke", *pair)
        self.assertEqual(self.call("two", "show", pair[0])["status"], "revoked")

    def test_rotation_same_scope(self):
        self.init()
        pair = self.quorum()
        self.call(None, "reset", *self.scope)
        self.assertEqual(self.call("author", "verify", *pair, error=True)["error"], "policy_changed")
        self.call("two", "revoke", *pair)

    def test_expiry_and_rollback(self):
        self.init()
        pair = self.quorum()
        self.now += dt.timedelta(seconds=1)
        self.call("author", "verify", *pair, error=True)
        self.now = NOW
        self.assertFalse(self.call("author", "verify", *pair, error=True)["audited"])

    def test_bundle_and_runtime_drift(self):
        self.init()
        pair = self.quorum()
        with patch("synthetics.steward_review._runtime", return_value={"python": "changed"}):
            self.call("author", "verify", *pair, error=True)
        self.bundle("author", "other")
        self.call("author", "verify", *pair, error=True)
        self.call("one", "revoke", *pair)

    def test_inactive_session(self):
        self.init()
        pair = self.quorum()
        with Store(self.homes["one"]) as store:
            store.run_finish(self.runs["one"], "done")
        self.call("one", "revoke", *pair, error=True)
        self.call("one", "show", pair[0], error=True)
        self.call("two", "verify", *pair)

    def test_unsafe_ledger(self):
        self.init()
        pair = self.quorum()
        for suffix in ("-journal", "-wal", "-shm"):
            path = Path(str(self.db) + suffix)
            path.symlink_to(self.folder / "manifest.json")
            self.assertFalse(self.call("one", "verify", *pair, error=True)["audited"])
            path.unlink()
        self.db.chmod(0o644)
        self.call("one", "verify", *pair, error=True)
        self.db.chmod(0o600)
        os.link(self.db, self.root / "link")
        self.call("one", "verify", *pair, error=True)
        (self.root / "link").unlink()
        self.db.write_bytes(b"not a ledger")
        self.call("one", "verify", *pair, error=True)

    def test_digest_vector(self):
        from synthetics.steward_review import _digest
        value = {"z": [1, False], "action": "meetings.mkdir"}
        self.assertEqual(_digest(value), hashlib.sha256(
            b'steward-review-v1\0{"action":"meetings.mkdir","z":[1,false]}').hexdigest())

    def test_remote_or_other_company(self):
        self.init()
        pair = self.quorum()
        with patch("synthetics.remoteproject.is_company", return_value=True), \
                patch("synthetics.roster.company_state_for_home", side_effect=AssertionError):
            self.assertEqual(self.call("one", "verify", *pair, error=True)["error"], "remote_company")
            self.call(None, "reset", *self.scope, error=True)
        moved = self.root / "moved"
        self.homes["one"].rename(moved)
        self.homes["one"] = moved
        self.call("one", "revoke", *pair, error=True)
        self.call("one", "verify", *pair, error=True)

    def test_id_collision_and_lock(self):
        self.init()
        pair = self.quorum()
        with patch("synthetics.steward_review._new_id", return_value=pair[0]):
            self.call("author", "submit", ID, self.digest, LISTED, error=True)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertFalse(self.call("one", "verify", *pair, error=True)["audited"])
        self.call("one", "verify", *pair)

    def test_no_success_without_audit(self):
        self.init()
        pair = self.submit()
        with patch("synthetics.steward_review._commit", side_effect=sqlite3.OperationalError("sentinel")):
            self.assertFalse(self.call("one", "approve", *pair, CHECKED, error=True)["audited"])
        self.call("two", "approve", *pair, CHECKED)
        self.call("author", "verify", *pair, error=True)

    def concurrent(self, *requests):
        # Separate process env, session, clock and output. Never select the real account.
        script = """
import os, sys, pwd
from types import SimpleNamespace
pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=os.environ['HOME'])
from synthetics import cli, steward_review
import datetime as dt
NOW = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
steward_review._now = lambda: NOW
assert sys.stdin.readline() == 'go\\n'
sys.exit(cli.main(sys.argv[1:]))
"""
        procs = []
        try:
            for actor, cmd, *args in requests:
                env = dict(os.environ, SYNTHETICS_HOME=str(self.homes[actor]),
                           SYNTHETICS_SESSION_RUN=self.runs[actor])
                procs.append(subprocess.Popen([sys.executable, "-c", script, "steward",
                                               "dry-" + cmd, *args], env=env,
                                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE, text=True))
            for proc in procs:
                proc.stdin.write("go\n")
                proc.stdin.flush()
            for proc in procs:
                out, err = proc.communicate(timeout=12)
                self.assertIn(proc.returncode, [0, 1], err)
                self.assertTrue(json.loads(out)["audited"], out)
            return [p.returncode for p in procs]
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate(timeout=5)

    def test_concurrent_votes_and_revoke(self):
        self.init()
        pair = self.submit()
        vote = ("one", "approve", *pair, CHECKED)
        self.assertEqual(sorted(self.concurrent(vote, vote)), [0, 1])
        self.call("author", "verify", *pair, error=True)
        self.call("two", "approve", *pair, CHECKED)
        rc = self.concurrent(("two", "revoke", *pair), ("one", "verify", *pair))
        self.assertEqual(rc[0], 0)
        self.call("author", "verify", *pair, error=True)

    def test_redacted_status_and_pin_changes(self):
        self.init()
        pair = self.quorum()
        status = self.call("other", "show", pair[0])
        self.assertEqual(status["reason"], "two_reviews_recorded")
        pins = {k: v for k, v in status.items() if k not in {
            "status", "reason", "review_digest", "reviewers", "audited", "dry_run", "approved", "executable"}}
        raw = json.dumps(pins, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(pair[1], hashlib.sha256(b"steward-review-v1\0" + raw).hexdigest())
        self.assertEqual(pins["timeout_seconds"], 30)
        self.assertEqual(set(pins["runtime"]), {"python", "synthetics.cli", "synthetics.steward",
                                                "synthetics.steward_review", "synthetics.authority",
                                                "synthetics.roster"})
        from synthetics import steward_review as review
        for name in pins["runtime"]:
            drift = dict(pins["runtime"], **{name: "0" * 64})
            with patch.object(review, "_runtime", return_value=drift):
                self.assertEqual(self.call("one", "show", pair[0])["reason"], "pins_changed")
                self.call("author", "verify", *pair, error=True)
        for name in pins:
            changed = dict(pins, **{name: "changed"})
            self.assertNotEqual(review._digest(changed), pair[1])
        self.now += dt.timedelta(seconds=1)
        self.assertEqual(self.call("one", "show", pair[0])["reason"], "expired")

    def test_session_and_clock_rechecked(self):
        self.init()
        pair = self.submit()
        from synthetics import steward_review as review
        original = review._actor
        def finish():
            a = original()
            with Store(self.homes["one"]) as store:
                store.run_finish(self.runs["one"], "done")
            return a
        with patch.object(review, "_actor", side_effect=finish):
            self.assertEqual(self.call("one", "approve", *pair, CHECKED, error=True)["error"],
                             "session_not_running")
        with patch.object(review, "_now", side_effect=[NOW, NOW, NOW + dt.timedelta(seconds=1),
                                                       NOW + dt.timedelta(seconds=1)]):
            self.assertEqual(self.call("two", "approve", *pair, CHECKED, error=True)["error"], "expired")
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM votes").fetchone(), (0,))

    def test_failed_first_init_requires_owner_recovery(self):
        with patch("synthetics.steward_review._commit", side_effect=OSError):
            self.call(None, "init", *self.scope, error=True)
        self.assertEqual(self.db.stat().st_size, 0)
        result = self.call(None, "init", *self.scope, error=True)
        self.assertEqual(result["error"], "wrong_schema")
        self.assertIn("docs/steward.md", result["recovery"])
        self.assertEqual(self.db.stat().st_size, 0)
        saved = self.db.with_suffix(".failed")
        self.db.rename(saved)
        self.init()
        self.assertEqual(saved.stat().st_size, 0)

    def test_wrong_schema_and_paths(self):
        self.call("one", "show", ID, error=True)
        self.assertFalse(self.db.exists())
        self.init()
        self.private.chmod(0o755)
        self.assertFalse(self.call("one", "show", ID, error=True)["audited"])
        self.private.chmod(0o700)
        saved = self.private / "saved"
        self.db.rename(saved)
        self.db.symlink_to(saved)
        self.assertFalse(self.call("one", "show", ID, error=True)["audited"])
        self.db.unlink()
        os.mkfifo(self.db, 0o600)
        self.assertFalse(self.call("one", "show", ID, error=True)["audited"])
        self.db.unlink()
        saved.rename(self.db)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA user_version=2")
            self.assertEqual(self.call("one", "show", ID, error=True)["error"], "wrong_schema")
            db.execute("PRAGMA user_version=1")
            db.execute("CREATE TABLE unexpected (x TEXT)")
        self.assertEqual(self.call("one", "show", ID, error=True)["error"], "wrong_schema")

    def test_same_company_home_changed_and_contributor_retired(self):
        self.init()
        self.bundle("author", "other")
        pair = self.quorum()
        self.roster("retire", self.ids["other"], "--reason", "test")
        self.assertEqual(self.call("author", "verify", *pair, error=True)["error"], "inactive_employee")
        moved = self.homes["one"].with_name("renamed")
        self.homes["one"].rename(moved)
        self.homes["one"] = moved
        self.assertEqual(self.call("one", "revoke", *pair, error=True)["error"], "original_reviewer_required")
        self.call("two", "revoke", *pair)

    def test_reason_codes_and_no_grant_bypass(self):
        self.init()
        pair = self.submit()
        with patch.object(authority, "member_home", return_value=False):
            self.assertEqual(self.call("one", "approve", *pair, CHECKED, error=True)["error"],
                             "not_active_member")
        self.assertEqual(self.call("other", "approve", *pair, CHECKED, error=True)["error"],
                         "outside_scope")
        self.assertEqual(self.call("one", "approve", *pair, error=True)["error"], "review_not_attested")
        self.call("one", "approve", *pair, CHECKED)
        self.assertEqual(self.call("one", "approve", *pair, CHECKED, error=True)["error"], "already_reviewed")
        self.call("one", "revoke", *pair)
        self.assertEqual(self.call("two", "show", pair[0])["reason"], "revoked")
        self.assertEqual(self.call("two", "approve", *pair, CHECKED, error=True)["error"], "revoked")
