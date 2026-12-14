"""Private transaction API only; no launcher, real homes or external services."""
from contextlib import closing
import datetime as dt
import hashlib
import json
import os
import sqlite3
from unittest.mock import patch

from synthetics import authority, steward_review as dry
from tests.test_steward import ID
from tests.test_steward_review import Company


class LiveFixture(Company):
    def setUp(self):
        super().setUp()
        from synthetics import steward_live as live
        self.live = live
        self.path = self.private / "live.sqlite3"
        self.target = self.root / "Synthetics-meetings"
        self.release = "a" * 64
        self.install = live.Install(self.homes["other"], {self.ids[n]: h for n, h in self.homes.items()}, self.scope,
                                    "b" * 32, lambda: self.release)
        self.data = dict(artifact=ID, digest=self.digest, listed=True, consent=True)
        p = patch.object(dry, "_now", side_effect=lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

    def act(self, name, action, expected=None, **args):
        env = {} if not name else {authority.SESSION_ENV: self.runs[name],
                                   authority.HOME_ENV: str(self.homes[name])}
        with patch.dict(os.environ, env):
            r = self.live.decide(self.install, action, **args)
        for secret in ("sentinel", str(self.root)):
            self.assertNotIn(secret, json.dumps(r))
        self.assertEqual(r.get("error"), expected, r)
        if not expected:
            self.assertTrue(r["audited"])
        return r

    def enable(self):
        self.act(None, "install")
        self.act(None, "enable")

    def request(self):
        r = self.act("author", "submit", **self.data)
        self.assertTrue(r["pins"]["consent"])
        self.assertEqual(r["pins"]["manager"], self.ids["other"])
        raw = json.dumps(r["pins"], sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(r["review_digest"], hashlib.sha256(b"steward-live-v1\0"+raw).hexdigest())
        self.assertNotEqual(dry._digest(r["pins"]), r["review_digest"])
        return dict(id=r["pins"]["id"], review_digest=r["review_digest"])

    def queue(self):
        q = self.request()
        for n in ("one", "two"):
            self.act(n, "approve", reviewed=True, **q)
        self.assertEqual(self.act("author", "queue", **q)["status"], "queued")
        return q


class Live(LiveFixture):
    def test_install_consent_and_quorum(self):
        self.act("one", "install", "owner_required")
        self.assertFalse(self.path.exists())
        self.act(None, "install")
        self.act("author", "submit", "disabled", **self.data)
        self.act(None, "enable")
        self.act(None, "submit", "session_required", **self.data)
        for k, reason in (("listed", "contributors_not_attested"), ("consent", "notice_consent_required"),
                          ("digest", "bundle_digest_mismatch")):
            self.act("author", "submit", reason, **dict(self.data, **{k:False}))
        q = self.request()
        self.act("other", "approve", "outside_scope", reviewed=True, **q)
        self.act("one", "approve", "review_not_attested", **q)
        self.act("one", "approve", "review_digest_mismatch", reviewed=True,
                 **dict(q, review_digest="f"*64))
        self.act("one", "approve", reviewed=True, **q)
        self.act("one", "approve", "already_reviewed", reviewed=True, **q)
        self.act("author", "queue", "two_reviews_required", **q)
        self.act("two", "approve", reviewed=True, **q)
        self.act("two", "queue", "submitter_required", **q)
        self.act("author", "queue", **q)
        self.act("author", "queue", "already_queued", **q)
        self.assertFalse(self.target.exists())

    def test_start_needs_queue_even_after_quorum(self):
        self.enable()
        q = self.request()
        for reviewer in ("one", "two"):
            self.act(reviewer, "approve", reviewed=True, **q)
        self.act(None, "start", "queue_required", **q)
        self.act("author", "queue", **q)
        self.act(None, "start", **q)

    def test_session_switch_rolls_back_vote(self):
        self.enable()
        q = self.request()
        original = dry._actor
        actors = iter(("one", "two"))

        def switched():
            actor = original()
            return dict(actor, id=self.ids[next(actors)])

        with patch.object(dry, "_actor", side_effect=switched):
            self.act("one", "approve", "session_changed", reviewed=True, **q)
        self.act("one", "approve", reviewed=True, **q)

    def test_expiry_at_commit_rolls_back_start(self):
        self.enable()
        q = self.queue()
        decide = self.live._decide

        def crossing(*args):
            result = decide(*args)
            self.now += dt.timedelta(seconds=1)
            return result

        with patch.object(self.live, "_decide", side_effect=crossing):
            self.act(None, "start", "expired", **q)
        self.assertEqual(self.act(None, "show", **q)["status"], "queued")

    def test_dry_is_separate(self):
        self.init()
        key, digest = self.quorum()
        self.enable()
        self.act("author", "queue", "unknown_id", id=key, review_digest=digest)
        q = self.queue()
        self.call("one", "show", q["id"], error=True)

    def test_claim_spends_and_blocks(self):
        self.enable()
        q, other = self.queue(), self.queue()
        for name in ("one", "author"):
            self.act(name, "start", "owner_required", **q)
        self.assertEqual(self.act(None, "start", **q)["status"], "started")
        self.act(None, "start", "spent", **q)
        self.act(None, "start", "reconciliation_required", **other)
        self.act("one", "revoke", "in_flight", **q)
        self.assertEqual(self.act(None, "stop")["in_flight"], [q["id"]])
        self.assertEqual(self.act(None, "show", id=q["id"])["status"], "started")
        self.assertFalse(self.target.exists())

    def test_revoke_after_retirement_and_stop(self):
        self.enable()
        q, other = self.queue(), self.queue()
        self.act("other", "revoke", "original_reviewer_required", **q)
        self.roster("retire", self.ids["one"], "--reason", "test")
        self.act(None, "start", "inactive_employee", **q)
        self.act("one", "revoke", **q)
        self.act(None, "start", "revoked", **q)
        self.act(None, "stop")
        self.act(None, "enable", "stopped")
        self.act(None, "start", "disabled", **other)

    def test_recheck(self):
        self.enable()
        q = self.queue()
        self.target.symlink_to(self.root)
        self.act(None, "start", "unsafe_target", **q)
        self.target.unlink()
        self.target.mkdir(mode=0o700)
        self.act(None, "start", "target_changed", **q)
        self.target.rmdir()
        self.release = "c" * 64
        self.act(None, "start", "release_changed", **q)
        self.release = "a" * 64
        self.bundle("author", "other")
        self.act(None, "start", "bundle_changed", **q)
        self.bundle("author")
        self.now += dt.timedelta(seconds=1)
        self.act(None, "start", "expired", **q)

    def test_conflict_and_lost_audit(self):
        self.enable()
        self.bundle("author", "one")
        self.data.update(digest=self.digest)
        self.act("one", "approve", "contributor_conflict", reviewed=True, **self.request())
        self.bundle("author")
        self.data.update(digest=self.digest)
        q = self.queue()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM audit WHERE action='approve'")
        self.act(None, "start", "invalid_record", **q)

    def test_missing_or_unsafe_ledger(self):
        self.enable()
        q = self.queue()
        self.path.chmod(0o644)
        self.act(None, "start", "unsafe_ledger", **q)
        self.path.chmod(0o600)
        side = self.path.with_name("live.sqlite3-wal")
        side.touch()
        self.act(None, "start", "unexpected_sidecar", **q)
        side.unlink()
        self.path.unlink()
        self.act(None, "start", "ledger_or_input_unavailable", **q)
        self.assertFalse(self.path.exists())

    def test_lost_ack_spent_and_clock_guard(self):
        self.enable()
        q = self.queue()
        self.now -= dt.timedelta(seconds=1)
        self.act(None, "start", "clock_rollback", **q)
        self.now += dt.timedelta(seconds=1)

        def lose(db):
            db.commit()
            raise OSError("sentinel")

        with patch.object(dry, "_commit", side_effect=lose):
            r = self.act(None, "start", "ledger_or_input_unavailable", **q)
            self.assertFalse(r["audited"])
        self.act(None, "start", "spent", **q)

    def test_stopped_state_cannot_be_flipped(self):
        self.enable()
        q = self.queue()
        self.act(None, "stop")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE control SET state='enabled'")
        self.act(None, "start", "invalid_control", **q)

    def test_unrelated_missing_or_forged_spend_blocks_claim(self):
        self.enable()
        q, other = self.queue(), self.queue()
        self.act(None, "start", **q)
        with closing(sqlite3.connect(self.path)) as db:
            for change in ("UPDATE spends SET status='created'", "DELETE FROM spends"):
                with db:
                    db.execute(change)
                self.act(None, "start", "invalid_history", **other)

    def test_one_use_and_receipt_obligations(self):
        self.enable()
        q, other = self.queue(), self.queue()
        self.act(None, "handoff", "not_started", **q)
        self.act(None, "start", **q)
        self.act("one", "handoff", "owner_required", **q)
        self.act(None, "finish", "handoff_required", outcome="created", **q)
        self.act(None, "handoff", **q)
        self.act(None, "handoff", "already_handed_off", **q)
        self.act(None, "finish", "invalid_outcome", outcome="sentinel", **q)
        self.act(None, "finish", outcome="created", **q)
        self.act(None, "finish", "spent", outcome="created", **q)
        self.assertEqual(self.act(None, "show", id=q["id"])["status"], "created")
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertCountEqual(list(db.execute("SELECT * FROM receipts")),
                                  [(q["id"], self.ids[n], 0) for n in ("author", "other")])
            db.execute("UPDATE spends SET status='unchanged'")
        self.act(None, "start", "invalid_history", **other)

    def test_uncertain_after_stop(self):
        self.enable()
        q = self.queue()
        self.act(None, "start", **q)
        self.act(None, "stop")
        self.act(None, "finish", outcome="uncertain", **q)
        self.assertEqual(self.act(None, "stop")["in_flight"], [q["id"]])
        self.act(None, "handoff", "spent", **q)

    def test_finish_and_receipts_commit_together_even_if_ack_lost(self):
        self.enable()
        q = self.queue()
        self.act(None, "start", **q)
        self.act(None, "handoff", **q)
        self.now += dt.timedelta(seconds=2)
        with patch.object(dry, "_commit", side_effect=OSError("sentinel")):
            self.act(None, "finish", "ledger_or_input_unavailable", outcome="uncertain", **q)
        self.assertEqual(self.act(None, "show", id=q["id"])["status"], "started")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertFalse(list(db.execute("SELECT * FROM receipts")))

        def lose(db):
            db.commit()
            raise OSError("sentinel")

        with patch.object(dry, "_commit", side_effect=lose):
            self.act(None, "finish", "ledger_or_input_unavailable", outcome="uncertain", **q)
        self.assertEqual(self.act(None, "show", id=q["id"])["status"], "uncertain")
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(len(list(db.execute("SELECT * FROM receipts"))), 2)
            db.execute("DELETE FROM receipts")
        self.act(None, "show", "invalid_history", id=q["id"])


class Rotation(LiveFixture):
    def rotate(self, generation, expected=None, name=None):
        from dataclasses import replace
        old = self.install
        self.install = replace(old, generation=generation)
        result = self.act(name, "rotate", expected, previous=old.generation)
        if expected:
            self.install = old
        else:
            self.assertEqual(result["status"], "disabled")

    def test_rotate_stopped_drained_only(self):
        self.enable()
        new = "c"*32
        self.rotate(new, "owner_required", "one")
        self.rotate(new, "stop_required")
        q = self.queue()
        self.act(None, "start", **q)
        self.act(None, "stop")
        self.rotate(new, "reconciliation_required")
        self.act(None, "recover")
        self.rotate(new, "reconciliation_required")
        self.act(None, "reconcile", checked=True, **q)
        self.rotate(new)
        self.act(None, "enable")
        self.assertEqual(self.act(None, "show", **q)["status"], "uncertain")
        self.act(None, "start", "spent", **q)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone(), (2,))

    def test_no_old_queue_or_generation_reuse(self):
        self.enable()
        old = self.install
        q = self.queue()
        self.act(None, "stop")
        self.rotate("c"*32)
        self.act("author", "submit", "disabled", **self.data)
        self.act(None, "enable")
        self.assertEqual(self.act(None, "show", **q)["status"], "superseded")
        self.act(None, "start", "policy_changed", **q)
        current = self.install
        self.install = old
        self.act(None, "stop", "generation_changed")
        self.install = current
        self.queue()
        self.act(None, "stop")
        self.rotate(old.generation, "generation_reused")
        self.rotate("d"*32)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DELETE FROM policy WHERE generation=?", (old.generation,))
            db.commit()
        self.act(None, "enable", "invalid_policy")


class Notices(LiveFixture):
    def setUp(self):
        super().setUp()
        self.enable()
        self.q = self.queue()
        self.act(None, "start", **self.q)
        self.act(None, "recover")

    def messages(self, name="author"):
        from synthetics.store import Store
        with Store(self.homes[name]) as s:
            return s.outbox_list()

    def test_only_owner_pinned_outbox_after_stop(self):
        self.act("author", "notify", "owner_required", **self.q)
        self.assertFalse(self.messages())
        self.act(None, "stop")
        self.assertEqual(self.act(None, "notify", **self.q)["enqueued"], 2)
        self.assertEqual(self.act(None, "notify", **self.q)["enqueued"], 0)
        rows = self.messages()
        self.assertEqual(len(rows), 2)
        self.assertEqual({row["to"] for row in rows}, {self.ids["author"], self.ids["other"]})
        self.assertFalse(self.messages("other"))
        for row in rows:
            self.assertEqual(row["body"], "Steward automated notice — not a session reply/approval. "
                             "meetings.mkdir " + self.q["id"] + ": uncertain. Check local Steward status.")
        self.assertFalse(self.target.exists())

    def test_lost_ack_reuses_outbox_key(self):
        from synthetics.store import Store
        send = Store.message_send

        def lost(*a, **kw):
            send(*a, **kw)
            raise RuntimeError("sentinel")
        with patch.object(Store, "message_send", lost):
            self.assertTrue(self.act(None, "notify", "outbox_unavailable", **self.q)["audited"])
        self.assertEqual(len(self.messages()), 1)
        self.act(None, "notify", **self.q)
        self.assertEqual(len(self.messages()), 2)
        self.assertEqual(self.act(None, "show", id=self.q["id"])["status"], "uncertain")

    def test_changed_home_or_forged_recipient_refused(self):
        import shutil
        h = self.homes["author"]
        h.rename(self.root / "old")
        shutil.copytree(self.root / "old", h)
        self.act(None, "notify", "home_changed", **self.q)
        self.assertFalse(self.messages())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE receipts SET recipient='david' WHERE recipient=?", (self.ids["other"],))
        self.act(None, "notify", "invalid_history", **self.q)
        self.assertFalse(self.messages())

    def test_sent_must_match_notification_audit(self):
        for value in (1, 2, -1):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE receipts SET sent=?", (value,))
            self.act(None, "notify", "invalid_history", **self.q)
        self.assertFalse(self.messages())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE receipts SET sent=0")
        self.act(None, "notify", **self.q)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE receipts SET sent=0")
        self.act(None, "notify", "invalid_history", **self.q)


class Unavailable(LiveFixture):
    def test_audit_recheck_errors(self):
        from dataclasses import replace
        self.enable()
        q = self.queue()
        old = self.install

        def missing(*args):
            raise OSError("sentinel")

        self.install = replace(old, verify_release=missing)
        self.assertTrue(self.act(None, "start", "release_unavailable", **q)["audited"])
        self.install = old
        for obj, method, code in (
                (dry, "_active", "roster_unavailable"),
                (self.live, "_target", "target_unavailable"),
                (authority, "member_home", "home_unavailable"),
                (dry, "_inspect", "bundle_unavailable")):
            with patch.object(obj, method, missing):
                self.assertTrue(self.act(None, "start", code, **q)["audited"])
        self.assertEqual(self.act(None, "show", **q)["status"], "queued")

    def test_documented_encoding_vector(self):
        self.assertEqual(self.live._digest(dict(v=1, timeout_seconds=30, consent=True)),
                         "9cc4c1756a228c1d9b5d1869b9abce0ced34101b411a3e8a993c4b5125b42441")
