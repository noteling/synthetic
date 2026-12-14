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
