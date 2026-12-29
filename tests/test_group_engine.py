import unittest
from unittest.mock import patch
from uuid import uuid4

from synthetics import contextbudget, engine, group_gate as gate, group_turns as turns
from synthetics.brain import BrainResult
from synthetics.promptcontext import render_context
from synthetics.store import Store
from tests.test_group_gate import GateFixture


class Integration(GateFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.home = self.root / "1"
        self.epoch = self.enable()
        self.seen = []
        self.answer = '{"reply":"group-answer"}'
        self.worker = engine.Engine(self.home, self.brain())
        with Store(self.home) as store:
            store.feed("owner", "dm-canary", thread="private")
            store.run_finish(store.run_begin()["id"], "dm-summary")
        with self.open(self.epoch) as (ledger, _):
            self.room = ledger.create(self.request)
            self.trigger = ledger.send(self.room, dict(text="group-canary", mentions=self.members[:1],
                                                       request_id=str(uuid4())))
        gate.dispatch(self.root, self.pin)
        turns.schedule(self.root, self.pin)

    def brain(self):
        test = self

        class Fake:
            def run(self, context):
                test.seen.append(render_context(context, ""))
                return BrainResult(test.answer, cost=0.05)
        return Fake()

    def route(self, mode):
        with patch.object(contextbudget, "load", return_value=contextbudget.parse(dict(mode=mode))):
            run, = self.worker.run()
        prompt, = self.seen
        self.assertIn("group-canary", prompt)
        self.assertIn("private DMs", prompt)
        self.assertNotIn("dm-", prompt)
        self.assertNotIn("group-answer", str(run))
        self.assertNotIn("group-canary", str(run))
        self.assertEqual(run["cost"], 0.05)
        with self.open(self.epoch) as (ledger, _):
            answer, original = ledger.timeline(self.room)
        self.assertEqual(answer["text"], "group-answer")
        self.assertEqual(answer["parent"], self.trigger)
        with Store(self.home) as store:
            store.feed("owner", "dm-next", thread="private")
        self.worker.run()
        self.assertIn("dm-next", self.seen[-1])
        self.assertNotIn("group-canary", self.seen[-1])
        self.assertNotIn("group-answer", self.seen[-1])

    def test_off(self):
        self.route("off")

    def test_measure(self):
        self.route("measure")

    def test_enforce(self):
        self.route("enforce")

    def test_stale(self):
        gate.disable(self.root)
        run, = self.worker.run()
        self.assertFalse(self.seen)
        self.assertTrue(run.get("group_skipped"))
        self.assertEqual(self.worker.run(), [])
        failed = dict(status="failed", id="previous")
        self.assertEqual(engine.failure_streak([run, failed], window=1), "previous")

    def test_bad(self):
        self.answer = '{"reply":"secret","reply":"bad"}'
        run, = self.worker.run()
        self.assertNotIn("secret", str(run))
        with self.open(self.epoch) as (ledger, _):
            original, = ledger.timeline(self.room)
        self.assertEqual(original["delivery"][0]["turn"], "failed")

    def test_revoked(self):
        def revoke(context):
            gate.disable(self.root)
            return BrainResult(self.answer, cost=0.55)

        self.worker.brain.run = revoke
        run, = self.worker.run()
        self.assertEqual(run["summary"], "Group result not accepted.")
        self.assertEqual(run["cost"], 0.55)
        self.assertEqual(self.worker.run(), [])

    def test_interrupt(self):
        def interrupt(context):
            raise RuntimeError("interrupted")

        self.worker.brain.run = interrupt
        with self.assertRaises(RuntimeError):
            self.worker.run()
        stale, = self.worker.run()
        self.assertTrue(stale.get("group_skipped"))
        self.assertEqual(self.worker.run(), [])

    def test_stale_keeps_stop_notices(self):
        gate.disable(self.root)
        with patch.object(self.worker, "_retire_stop_notices") as retire:
            self.worker.run()
            retire.assert_not_called()

    def test_group_releases_unrelated_claim(self):
        claims = [("project", "ask")]
        with patch.object(engine.asks, "claim", return_value=claims), \
                patch.object(engine.asks, "release") as release, \
                patch.object(self.worker, "_retire_stop_notices") as retire:
            self.worker.run()
            retire.assert_called_once()
            release.assert_called_once()
            self.assertEqual(release.call_args.args[1], claims)

    def test_executor_error_text_not_routed_to_worker_stop_or_run(self):
        from synthetics.brain import BrainError

        def crash(context):
            raise BrainError("group-canary", cost=0.02)

        self.worker.brain.run = crash
        with self.assertRaises(BrainError) as caught:
            self.worker.run()
        with Store(self.home) as store:
            failed = store.run_list(1)[0]
        self.assertEqual(failed["cost"], 0.02)
        self.assertNotIn("group-canary", str((caught.exception, failed)))

    def test_provider_text_not_routed_to_pause(self):
        from synthetics.brain import ProviderUnavailable

        def refuse(context):
            raise ProviderUnavailable("group-canary", text="group-canary", status=429)

        self.worker.brain.run = refuse
        failed, = self.worker.run()
        with Store(self.home) as store:
            pause = self.worker._provider_pause_read(store)
        self.assertEqual(pause["kind"], "quota")
        self.assertEqual(failed["provider"]["status"], 429)
        self.assertNotIn("group-canary", str((failed, pause)))

    def test_pending_dm_image_only_reaches_dm_run(self):
        from synthetics import desk_stage
        from tests.test_desk_content import PNG

        with Store(self.home) as store:
            handle = desk_stage.stage(store, lambda: None, "scope", "pic", "dm.png", "image/png", PNG)["handle"]
            with store._tx():
                event = store._event(dict(kind="message", sender="owner", source="desk", body="private-image",
                                          thread="private", auth=dict(channel="desk-owner-v1"), desk_request="pic"))
                desk_stage.bind(store, "scope", handle, event["id"])
        contexts = []

        def receive(context):
            contexts.append(context)
            return BrainResult(self.answer if "desk_group" in context else "ok")

        self.worker.brain.run = receive
        with patch.object(desk_stage, "_vision", return_value=True):
            self.worker.run(max_turns=2)
        group = contexts[0]
        self.assertNotIn("_desk_images", group)
        self.assertNotIn("desk_files", group)
        self.assertNotIn("private-image", str(group))
        self.assertIn("group-canary", str(group))
        _, dm = contexts
        self.assertEqual(dm["_desk_images"], [("image/png", PNG)])
        self.assertNotIn("group-canary", str(dm))
