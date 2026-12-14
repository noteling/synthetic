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
            self.assertEqual(self.tick().get("error"), "service_busy")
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


class Canary(LiveFixture):
    def setUp(self):
        super().setUp()
        from dataclasses import replace
        from synthetics import steward_service
        self.tick = steward_service.tick
        (self.private / "service").mkdir(mode=0o700)
        self.install = replace(self.install, config_digest="c"*64)
        self.act(None, "install")

    def test_disabled_receipt_and_rotation(self):
        from dataclasses import replace
        from unittest.mock import patch
        self.act(None, "enable", "canary_required")
        self.assertIsNone(self.act(None, "status")["canary"])
        with patch("synthetics.steward_service._dispatch") as dispatch:
            self.assertEqual(self.tick(self.install)["status"], "canary")
            before = self.path.read_bytes()
            self.assertEqual(self.tick(self.install)["status"], "canary")
            self.assertEqual(self.path.read_bytes(), before)
            dispatch.assert_not_called()
        self.assertEqual(self.act(None, "status")["canary"], self.install.generation)
        self.act(None, "stop")
        previous = self.install
        self.install = replace(previous, generation="d"*32, config_digest="e"*64)
        self.act(None, "rotate", previous=previous.generation)
        self.assertEqual(self.tick(previous)["error"], "generation_changed")
        self.act(None, "enable", "canary_required")
        self.assertIsNone(self.act(None, "status")["canary"])
        self.tick(self.install)
        self.assertEqual(self.act(None, "status")["canary"], self.install.generation)
        self.act(None, "enable")
        self.assertFalse(self.target.exists())

    def test_verify_first_and_stop_wins(self):
        from dataclasses import replace
        bad = replace(self.install, verify_release=lambda: "f"*64)
        self.assertEqual(self.tick(bad)["error"], "release_changed")
        self.act(None, "enable", "canary_required")
        self.tick(self.install)
        self.act(None, "stop")
        self.act(None, "enable", "stopped")

    def test_installed_service_entry(self):
        from unittest.mock import patch
        from synthetics import steward_install as module, steward_review
        policy = steward_review._json(dict(v=1, manager=self.ids["other"], scope=self.scope,
                                          homes={k: str(v) for k, v in self.install.homes.items()}))
        import hashlib
        source = dict(archive="/source", release=self.release, runtime="a"*64, executable="/python",
                      policy=policy, config=hashlib.sha256(policy.encode()).hexdigest())
        pins, data, new = module.prepare(self.root, source, policy.encode())
        self.act(None, "stop")
        previous = self.install.generation
        self.install = new
        with patch.object(module.boot, "installed", return_value=data):
            self.act(None, "rotate", previous=previous)
            self.assertEqual(module.entry("service", pins, data), 0)
            self.assertEqual(self.act(None, "status")["canary"], new.generation)
            self.assertEqual(self.act(None, "enable")["status"], "enabled")
