"""Pacing requires separate consent and a confirmed warning for this episode."""
import json
import unittest
from datetime import timedelta

from synthetics import weekly
from synthetics.store import Store
from tests import test_weekly as fixtures

NOW = fixtures.NOW


class Consent(unittest.TestCase):
    setUp = fixtures.Commands.setUp
    call = fixtures.Commands.call

    def install(self, *extra):
        return self.call("--install-weekly", self.file, "--enable-notices", *extra)

    def check(self, count, active, at=NOW, confirm=False):
        rows = [fixtures.run(i, at) for i in range(count)] + [fixtures.run("old", at - timedelta(days=8))]
        with Store(self.home) as s:
            weekly.evaluate(s, at, rows)
            messages = s._all("messages")
            if confirm:
                m = messages[-1]
                m["channel_states"] = {"fake": {"state": "delivered", "receipt": "ok",
                                                "updated_at": at.isoformat()}}
                s._save("messages", m, "test")
            self.assertEqual(weekly.pacing_active(s, at, rows), active)
            return len(messages)

    def test_owner_status_distinguishes_consent_from_eligibility(self):
        from unittest.mock import patch

        def report(n=90, partial=False, *flags, at=NOW):
            rows = [fixtures.run(i, NOW) for i in range(n)]
            if not partial:
                rows.append(fixtures.run("old", NOW - timedelta(days=8)))
            original = Store._all
            with patch.object(weekly, "now", return_value=at), patch.object(
                    Store, "_all", lambda s, table: rows if table == "runs" else original(s, table)):
                return self.call("--weekly", *flags)

        self.install()
        self.assertNotIn("Optional pacing", report())
        self.install("--enable-pacing")
        self.assertNotIn("Optional pacing", report(90, False, "--preview", self.file))
        self.check(90, False)
        self.assertIn("delivery not confirmed", report())
        self.check(90, True, confirm=True)
        self.assertIn("eligible now", report())
        self.assertIn("incomplete usage", report(partial=True))
        self.assertIn("below the high threshold", report(89))
        self.assertIn("needs a warning this week", report(at=NOW + timedelta(days=7)))
        self.assertIn("warning not current", report(at=NOW - timedelta(seconds=1)))
        with Store(self.home) as s:
            s.channel_register("fake", "c" * 64, ["fake:"], "test", ["person"])
        self.assertIn("warning route changed or unavailable", report())
        self.install("--enable-pacing")
        text = report()
        self.assertIn("Last warning: delivery confirmed", text)
        self.assertIn("needs a new high or allowance warning", text)
        for private in ("person", "fake", "message-"):
            self.assertNotIn(private, text)

    def test_no_implicit_upgrade(self):
        self.install()
        self.check(90, False, confirm=True)
        self.install("--enable-pacing")
        self.assertEqual(self.check(90, False), 1)
        self.check(100, True, confirm=True)
        self.install()
        self.check(100, False)
        self.assertFalse(json.loads(self.call("--all-homes"))["employees"][0]["weekly"]["pacing"])
        self.check(100, False, NOW + timedelta(days=7), confirm=True)

    def test_reinstall_and_new_week(self):
        self.install("--enable-pacing")
        self.check(80, False, confirm=True)
        self.check(90, False)
        self.check(90, True, confirm=True)
        self.check(89, False)
        self.call("--clear-weekly")
        self.install("--enable-pacing")
        self.assertEqual(self.check(90, False), 2)
        self.check(100, True, confirm=True)
        later = NOW + timedelta(days=7)
        self.check(90, False, later)
        self.check(90, True, later, confirm=True)

    def test_owner_and_notices_required(self):
        flags = ("--install-weekly", self.file, "--enable-pacing")
        self.assertIn("owner-only", self.call(*flags, "--enable-notices", session=True, ok=False))
        self.assertIn("--enable-notices", self.call(*flags, ok=False))
        self.file.write_text(json.dumps(dict(fixtures.RULE, action="notify")))
        self.assertIn("trim_optional", self.call(*flags, "--enable-notices", ok=False))

    def test_real_ack_rotation_and_ambiguity(self):
        import hashlib
        key = "test-only-credential"
        digest = hashlib.sha256(key.encode()).hexdigest()
        with Store(self.home) as s:
            s.channel_register("fake", digest, ["fake:"], "test")
        self.install("--enable-pacing")
        self.check(100, False)
        with Store(self.home) as s:
            m = s._all("messages")[-1]
            self.assertIn("8", m["body"])
            s.channel_claim(key, m["id"])
            s.channel_ack(key, m["id"], "delivered", receipt="ok")
        self.check(100, True)
        with Store(self.home) as s:
            s.channel_register("second", "b" * 64, ["other:"], "test", ["person"])
        self.check(100, False)
        with Store(self.home) as s:
            s.channel_register("second", "b" * 64, ["other:"], "test", [])
            s.channel_register("fake", "c" * 64, ["fake:"], "test")
        self.check(100, False)

    def test_partial_and_backward_clock(self):
        self.install("--enable-pacing")
        self.check(100, True, confirm=True)
        with Store(self.home) as s:
            rows = [fixtures.run(i) for i in range(100)]
            self.assertFalse(weekly.pacing_active(s, NOW, [fixtures.run(i, NOW) for i in range(100)]))
            self.assertFalse(weekly.pacing_active(s, NOW, rows + [fixtures.run(101, NOW + timedelta(days=1))]))
            self.assertFalse(weekly.pacing_active(s, NOW - timedelta(seconds=1), rows))
            m = s._all("messages")[-1]
            m["channel_states"]["fake"].pop("receipt")
            s._save("messages", m, "test")
            self.assertFalse(weekly.pacing_active(s, NOW, rows))
            m["channel_states"]["fake"]["receipt"] = "ok"
            s._save("messages", m, "test")
            for state in ("pending", "failed", "uncertain", "dropped"):
                m = s._all("messages")[-1]
                m["channel_states"]["fake"]["state"] = state
                s._save("messages", m, "test")
                self.assertFalse(weekly.pacing_active(s, NOW, rows))

    def test_rolling_rearm(self):
        self.file.write_text(json.dumps(dict(fixtures.RULE, window={"kind": "rolling7d"})))
        self.install("--enable-pacing")
        self.check(100, True, confirm=True)
        self.check(89, False)
        self.check(74, False)
        self.check(90, False)
        self.check(90, True, confirm=True)


from tests import test_idle_skip as idle
from unittest import mock


class Cadence(idle.IdleCase):
    @mock.patch.object(weekly, "pacing_active", return_value=True)
    def test_only_unchanged_fourth_skip_is_extra(self, active):
        wid = self.reviewed()
        for n in range(1, 8):
            r = self.assert_skipped(wid)[1]["routine"]
            self.assertEqual(r.get("paced_reviews", 0), int(n >= 4))
            self.assertEqual(r["idle_full_every"], 4)
        self.assert_fired(wid, "full review due (every 8 due times)")

    @mock.patch.object(weekly, "pacing_active", return_value=True)
    def test_disable_midcycle(self, active):
        wid = self.reviewed("team-review")
        for _ in range(4):
            self.assert_skipped(wid)
        active.return_value = False
        self.assert_fired(wid, "full review due (every 4 due times)")

    @mock.patch.object(weekly, "pacing_active", return_value=True)
    def test_one_is_mandatory(self, active):
        wid = self.reviewed()
        self.set_routine(wid, idle_full_every=1)
        self.assert_fired(wid, "full review due (every 1 due times)")
        active.assert_not_called()

    @mock.patch.object(weekly, "pacing_active", return_value=True)
    def test_changed_work_still_runs(self, active):
        wid = self.reviewed()
        self.set_routine(wid, idle_skips_since_review=3)
        self.s.work_put("assigned")
        r = self.assert_fired(wid, "work in ready status")["routine"]
        self.assertNotIn("paced_reviews", r)


class Admission(unittest.TestCase):
    setUp = fixtures.Commands.setUp
    call = fixtures.Commands.call

    def prepare(self):
        self.file.write_text(json.dumps(dict(fixtures.RULE, unit="tokens", executor="claude",
                                             token_fields=["input"], window={"kind": "rolling7d"})))
        self.call("--install-weekly", self.file, "--enable-notices", "--enable-pacing")
        at = weekly.now()
        with Store(self.home) as s:
            seed = s._all("runs")[0]
            seed["started_at"] = (at - timedelta(days=8)).isoformat()
            s._save("runs", seed, "test")
            s.run_finish(s.run_begin(event_ids=[], executor="claude")["id"], "seed", tokens={"input": 101})
            weekly.evaluate(s, weekly.now(), weekly.projection(s))
            m = s._all("messages")[-1]
            m["channel_states"] = {"fake": {"state": "delivered", "receipt": "ok"}}
            s._save("messages", m, "test")
            s.feed("test", "hello")
        self.assertTrue(json.loads(self.call("--all-homes"))["employees"][0]["weekly"]["pacing"])

    def session(self):
        from synthetics.engine import Engine
        from tests.test_engine import Brain
        contexts = []
        self.assertEqual(len(Engine(self.home, Brain(contexts.append)).run()), 1)
        return contexts[0]

    def test_before_opening_the_run(self):
        self.prepare()
        advice = self.session()["weekly_pacing"]
        for term in ("optional", "assignments", "deadlines", "replies"):
            self.assertIn(term, advice)
        # The first session did not report tokens.
        with Store(self.home) as s:
            s.feed("test", "again")
        self.assertNotIn("weekly_pacing", self.session())

    def test_no_advice_on_missing_evidence(self):
        self.prepare()
        with mock.patch.object(weekly, "_route", side_effect=ValueError):
            self.assertNotIn("weekly_pacing", self.session())


class DeliveredCadence(idle.IdleCase):
    def test_install_to_fourth_tick_and_disable(self):
        import hashlib
        key = "test-ack-disposable"
        self.s.channel_register("fake", hashlib.sha256(key.encode()).hexdigest(), ["fake:"], "test", ["person"])
        (self.home / "humans.json").write_text('{"default_human":"person"}')
        source = self.home.parent / "policy"
        source.write_text(json.dumps(dict(fixtures.RULE, allowance=1, window={"kind": "rolling7d"})))
        old = self.s.run_begin(event_ids=[])["id"]
        self.s.run_finish(old, "old")
        self.raw("runs", old, lambda row: row.update(started_at=(idle.now() - timedelta(days=9)).isoformat()))
        wid = self.reviewed()
        weekly.change(self.s, source, enable=True, pace=True)
        weekly.evaluate(self.s, idle.now(), weekly.projection(self.s))
        mid = self.s._all("messages")[-1]["id"]
        self.s.channel_claim(key, mid)
        self.s.channel_ack(key, mid, "delivered", receipt="ack")
        for _ in range(4):
            self.assert_skipped(wid)
        self.assertEqual(self.work(wid)["routine"]["paced_reviews"], 1)
        weekly.change(self.s, source, enable=True)
        self.assert_fired(wid, "full review due (every 4 due times)")
