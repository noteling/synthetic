"""Confirmed worker lifecycle with real holds, fake Stand and native boundaries."""
import asyncio
import json
import threading
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock

from tests import test_calendar_audio as calendar
from tests.test_noteling_audio import BASE, NUMBER, READ, joined, receipt


class ZoomEnd(IsolatedAsyncioTestCase):
    asyncSetUp = calendar.CalendarAudio.asyncSetUp
    start = calendar.CalendarAudio.start
    caller = calendar.CalendarAudio.caller
    feed = calendar.CalendarAudio.feed
    setup_audio = calendar.CalendarAudio.setup_audio
    join = calendar.CalendarAudio.join

    async def confirmed(self):
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))
        self.meeting = self.controller.meeting
        self.default_probe = getattr(self.meeting, "room_ended", None)
        getattr(self.meeting, "speech_failed", threading.Event()).set()
        self.ended = threading.Event()
        self.meeting.room_ended = lambda audio: self.ended.is_set()
        self.assertEqual(await self.join(), {"status": "dispatched"})
        self.store.run_finish(self.first.run_id, "done")
        self.token = self.store.meeting_attach(self.room)["token"]
        self.run_id = self.store.meeting_run_begin(self.room, self.token)["id"]
        self.assertTrue(self.store.floor_ready(self.room, self.token, self.run_id))
        for _ in range(100):
            if self.store._all("join_attempts")[0]["status"] == "dispatched":
                break
            await asyncio.sleep(.02)
        else:
            self.fail("not confirmed")
        self.assertEqual(self.urls, ["attend"])
        self.audio = self.meeting.audio

    async def check_end(self, reason="floor", end="accepted", leave="verified", left=1):
        await asyncio.to_thread(self.meeting.watcher.join, 2)
        self.assertFalse(self.meeting.watcher.is_alive())
        self.assertEqual(self.urls, ["attend", "end"])
        self.assertIsNone(self.meeting.audio)
        self.meeting.shutdown()
        self.store.recover_runs()
        self.assertEqual(self.urls, ["attend", "end"])
        self.assertEqual(self.ops.count("left"), left)
        self.assertEqual(self.ops.count("claimed"), 1)
        attempt, = self.store._all("join_attempts")
        self.assertEqual(attempt["status"], "dispatched")
        row, = self.store.db.execute("SELECT record_id,data FROM audit WHERE action='join.cleanup'")
        self.assertEqual(row["record_id"], attempt["id"])
        self.assertEqual(json.loads(row["data"]), dict(reason=reason, end=end, leave=leave))
        dump = "\n".join(self.store.db.iterdump())
        for secret in (NUMBER, BASE, "password_canary", "raw_canary"):
            self.assertNotIn(secret, dump)

    async def test_end_before_watcher_confirms(self):
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))
        self.assertEqual(await self.join(), {"status": "dispatched"})
        meeting = self.controller.meeting
        with meeting.lock:
            self.store.run_finish(self.first.run_id, "done")
            token = self.store.meeting_attach(self.room)["token"]
            run = self.store.meeting_run_begin(self.room, token)["id"]
            self.assertTrue(self.store.floor_ready(self.room, token, run))
            self.store.run_finish(run, "done")
            self.store.meeting_end(self.room, token)
        await asyncio.to_thread(meeting.watcher.join, 2)
        self.assertFalse(meeting.watcher.is_alive())
        meeting.shutdown()
        self.assertEqual(self.urls, ["attend", "end"])
        self.assertEqual(self.ops.count("left"), 1)
        self.assertEqual(self.store._all("join_attempts")[0]["status"], "uncertain")

    async def test_finished_run_before_hold_release(self):
        await self.confirmed()
        self.store.run_finish(self.run_id, "done")
        await self.check_end()
        self.assertNotIn("left", self.at_send)

    async def test_hold_released_while_running(self):
        await self.confirmed()
        self.store.meeting_end(self.room, self.token)
        await self.check_end()

    async def test_room_first(self):
        await self.confirmed()
        self.ended.set()
        await self.check_end("room")

    async def test_end_refused_still_leaves(self):
        await self.confirmed()
        self.meeting.send = lambda req: self.urls.append(req["action"])
        self.store.run_finish(self.run_id, "done")
        await self.check_end(end="unconfirmed")

    async def test_ineligible_no_leave(self):
        await self.confirmed()
        self.audio.can_leave = False
        self.audio.leave = Mock()
        self.store.run_finish(self.run_id, "done")
        await self.check_end(leave="ineligible", left=0)
        self.audio.leave.assert_not_called()

    async def test_teardown_raises(self):
        await self.confirmed()
        self.audio.leave = Mock(side_effect=TimeoutError("raw_canary"))
        self.store.run_finish(self.run_id, "done")
        await self.check_end(leave="unconfirmed", left=0)
        self.audio.leave.assert_called_once_with()

    async def test_shutdown_after_confirmation(self):
        await self.confirmed()
        self.audio.leave = Mock(return_value=False)
        self.assertFalse(await asyncio.to_thread(self.meeting.shutdown))
        await self.check_end("shutdown", leave="unconfirmed", left=0)
        self.audio.leave.assert_called_once_with()

    async def test_shutdown_during_end(self):
        await self.confirmed()
        entered = threading.Event()
        resume = threading.Event()
        send = self.meeting.send

        def delayed(request):
            entered.set()
            return resume.wait(3) and send(request)

        self.meeting.send = delayed
        self.store.run_finish(self.run_id, "done")
        self.assertTrue(await asyncio.to_thread(entered.wait, 2))
        shutdown = asyncio.create_task(asyncio.to_thread(self.meeting.shutdown))
        try:
            self.assertTrue(await asyncio.to_thread(self.meeting.closed.wait, 2))
        finally:
            resume.set()
        self.assertTrue(await shutdown)
        await self.check_end()

    async def test_both_triggers(self):
        await self.confirmed()
        with self.meeting.lock:
            self.ended.set()
            self.store.run_finish(self.run_id, "done")
        await self.check_end()

    async def test_unknown_does_not_end(self):
        await self.confirmed()
        unavailable = self.default_probe
        for probe, reason in ((unavailable, "unavailable"), (lambda audio: 1, "unknown"),
                              (Mock(side_effect=ValueError("raw_canary")), "error")):
            with self.meeting.lock:
                self.meeting.room_ended = probe
            for _ in range(50):
                rows = self.store.db.execute("SELECT data FROM audit WHERE action='join.room_probe'")
                if {"reason": reason} in [json.loads(row[0]) for row in rows]:
                    break
                await asyncio.sleep(.02)
            else:
                self.fail(reason)
            self.assertEqual(self.urls, ["attend"])
        self.store.run_finish(self.run_id, "done")
        await self.check_end()

    async def test_speech_failure(self):
        await self.confirmed()
        with self.meeting.lock:
            signal = getattr(self.meeting, "speech_failed", threading.Event())
            self.assertFalse(signal.is_set())
            signal.set()
        await self.check_end("speech_failed")

    async def test_confirmed_run_not_stale_hold_snapshot(self):
        from unittest.mock import patch
        from synthetics.store import Store
        snapshot = Store.worker_hold

        def stale(store):
            hold = snapshot(store)
            if hold and hold.get("ready_run"):
                return dict(hold, ready_run="run-previous")
            return hold

        with patch.object(Store, "worker_hold", stale):
            await self.confirmed()
        self.ended.set()
        await self.check_end("room")
