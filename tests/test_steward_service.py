"""Owner status separates unresolved effects, enqueue and actual delivery."""
from tests.test_steward_live import LiveFixture
from synthetics.store import Store


class Status(LiveFixture):
    def setUp(self):
        super().setUp()
        self.enable()
        self.q = self.queue()
        self.act(None, "start", **self.q)
        self.act(None, "recover")
        self.act(None, "stop")

    def status(self):
        return self.live.status(self.install)

    def test_stopped_and_undelivered(self):
        self.act("one", "status", "owner_required")
        s = self.status()
        self.assertEqual(s["status"], "stopped")
        self.assertEqual(s["in_flight"], [self.q["id"]])
        self.assertEqual([r["delivery"] for r in s["notices"]], ["not_enqueued"] * 2)
        self.act(None, "notify", **self.q)
        self.assertEqual([r["delivery"] for r in self.status()["notices"]], ["pending"] * 2)
        with Store(self.homes["author"]) as store:
            self.assertEqual(len(store.outbox_list()), 2)
        self.assertFalse(self.target.exists())

    def test_unavailable_home_does_not_hide_effect(self):
        self.act(None, "notify", **self.q)
        self.homes["author"].rename(self.root / "old")
        s = self.status()
        self.assertEqual(s["in_flight"], [self.q["id"]])
        self.assertEqual([r["delivery"] for r in s["notices"]], ["unknown"] * 2)
        self.assertFalse(self.homes["author"].exists())


class Tick(LiveFixture):
    def setUp(self):
        super().setUp()
        (self.private / "service").mkdir(mode=0o700)
        self.enable()

    def tick(self):
        from synthetics.steward_service import tick
        return tick(self.install)

    def test_idle_no_audit_growth(self):
        before = self.path.read_bytes()
        self.assertEqual(self.tick(), dict(effect=None, notice=None))
        self.assertEqual(self.path.read_bytes(), before)

    def test_fair_after_refusal(self):
        from unittest.mock import patch
        revoked, first, second = self.queue(), self.queue(), self.queue()
        self.act("one", "revoke", **revoked)
        self.act("one", "pick", "owner_required")
        with patch("synthetics.steward_runner.run", return_value={"error":"unsafe_stage"}) as run:
            for q in (first, second, first):
                self.tick()
                run.assert_called_once_with(self.install, **q)
                run.reset_mock()

    def test_expired(self):
        import datetime
        self.queue()
        self.now += datetime.timedelta(days=1)
        self.assertIsNone(self.tick()["effect"])

    def test_orphan_busy_and_retry(self):
        from unittest.mock import patch
        from synthetics import steward_runner
        q = self.queue()
        self.queue()
        with steward_runner.claim(self.install, **q) as result:
            self.assertEqual(result["status"], "started")
            self.assertEqual(self.tick()["error"], "service_busy")
        with patch.object(Store, "message_send", side_effect=OSError):
            result = self.tick()
            self.assertIsNone(result["effect"])
            self.assertEqual(result["notice"]["error"], "outbox_unavailable")
        self.act(None, "stop")
        self.assertEqual(self.tick()["notice"]["enqueued"], 2)
        self.assertEqual(self.tick(), dict(effect=None, notice=None))
        self.assertEqual(self.act(None, "status")["in_flight"], [q["id"]])
        self.assertFalse(self.target.exists())

    def test_stop_between_selection_and_start(self):
        from unittest.mock import patch
        from synthetics import steward_runner
        q = self.queue()
        real = steward_runner.run
        def stop(layout, **kw):
            self.act(None, "stop")
            return real(layout, **kw)
        with patch.object(steward_runner, "run", side_effect=stop):
            self.assertEqual(self.tick()["effect"]["error"], "disabled")
        self.assertEqual(self.act(None, "show", **q)["status"], "disabled")

    def test_failed_notice_rotates(self):
        from unittest.mock import patch
        first, second = self.queue(), self.queue()
        for q in (first, second):
            self.act(None, "start", **q)
            self.act(None, "finish", outcome="failed", **q)
        self.act(None, "stop")
        with patch.object(Store, "message_send", side_effect=OSError):
            self.assertEqual(self.tick()["notice"]["error"], "outbox_unavailable")
        self.assertEqual(self.tick()["notice"]["enqueued"], 2)
        rows = self.live.status(self.install)["notices"]
        self.assertEqual({r["id"] for r in rows if r["delivery"] == "pending"}, {second["id"]})
        self.assertEqual(self.tick()["notice"]["enqueued"], 2)
        self.assertIsNone(self.tick()["notice"])
