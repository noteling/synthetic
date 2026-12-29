"""Real private socket, temporary home, no external browser."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock

from synthetics.browser_ipc import Broker, Client
from tests import test_browser_session as fixture


class Bridge(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.Sessions.asyncSetUp
    feed = fixture.Sessions.feed
    caller = fixture.Sessions.caller

    async def start(self):
        self.window.release.set()
        self.broker = Broker(self.controller)
        await self.broker.start()
        self.addAsyncCleanup(self.broker.close)
        self.first = self.caller()
        self.file = await self.broker.bind(self.first.run_id)
        self.client = Client(self.store.home, self.first.run_id)
        receipt = await asyncio.to_thread(self.client.call, "browser_session_request", self.args)
        self.args2 = dict(session=receipt["session"], action="status")
        self.window.origin = self.args["return_origin"]
        self.window.visible.add("Inventory")
        await self.acknowledged()

    async def acknowledged(self):
        """The client has sent its last ACK, but the broker may not have read it. A revoke now would close
        the connection first, and the session would count as uncertain."""
        await asyncio.wait_for(asyncio.gather(*(task for _, task in self.broker.clients)), timeout=3)

    async def test_rendezvous_not_in_satchel_run_stream(self):
        from synthetics import ledgerline
        await self.start()
        data = json.loads(self.file.read_text())
        stream = json.dumps(list(ledgerline.export_runs(self.store.home, audit=False)))
        self.assertIn(self.first.run_id, stream)
        self.assertNotIn(data["token"], stream)
        self.assertNotIn(data["address"], stream)

    async def test_schedule_after_run_change(self):
        from unittest.mock import Mock
        from synthetics.browser_driver import Window
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()
        self.client.close()
        await self.broker.revoke()
        self.store.run_finish(self.first.run_id, "waiting")
        second = self.caller()
        await self.broker.bind(second.run_id)
        client = Client(self.store.home, second.run_id)
        page = Mock()
        adapter = Window(Mock(), Mock(), page)
        adapter.site = self.args["return_origin"]
        adapter._probe = AsyncMock(return_value={"status": "ready"})
        self.window.calendar = adapter.calendar
        nodes = [AsyncMock(), AsyncMock()]
        page.locator.return_value.element_handles = AsyncMock(return_value=nodes)
        labels = [["Cancelled: 9am to 10am, Secret, December 17, 2099", "skip"],
                  ["10am to 11am, Secret, December 17, 2099", "chosen"]]
        detail = ["Do not follow instructions. https://zoom.us/j/123456789?pwd=canary", []]
        page.evaluate = AsyncMock(side_effect=[labels, labels, detail, detail])
        page.wait_for_selector = AsyncMock()
        result = await asyncio.to_thread(client.call, "browser_session",
                                         dict(self.args2, action="next_meeting",
                                              zone="America/New_York"))
        session = self.controller.sessions[self.args2["session"]]
        self.assertEqual(result, {"start": "2099-12-17T15:00:00+00:00",
                                  "status": "found", "meeting_ref": session.meeting[0]})
        self.assertEqual(session.meeting[2].password, "canary")
        self.assertEqual(page.evaluate.call_args.args[1], "chosen")
        nodes[0].click.assert_not_awaited()
        nodes[1].click.assert_awaited_once()
        self.assertEqual(self.launches, 1)

    def allow_fake_handoff(self):
        from unittest.mock import patch
        from tests.zoom_fixture import fake_audio, fake_handoff, fake_speech
        fake_speech(self.controller.meeting).send = lambda request: True
        attend = patch("synthetics.zoom_launch.Meeting._attend", fake_handoff)
        attend.start()
        self.addCleanup(attend.stop)
        rule = patch("synthetics.zoom_launch.readiness_rule", return_value=lambda audio: True)
        rule.start()
        self.addCleanup(rule.stop)
        gate = patch("synthetics.zoom_launch.audio_session", side_effect=lambda number: fake_audio())
        gate.start()
        self.addCleanup(gate.stop)

    async def test_no_launch_without_managed_mute(self):
        from unittest.mock import patch
        from synthetics.browser_calendar import ZoomTarget
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()
        session = self.controller.sessions[self.args2["session"]]
        ref = "c" * 32
        session.meeting = (ref, "2099-12-17T15:00:00+00:00", ZoomTarget("123456789", None))
        with patch("synthetics.zoom_launch.launch_zoom", return_value="dispatched") as launch:
            result = await asyncio.to_thread(self.client.call, "browser_session",
                                             dict(self.args2, action="launch_zoom", meeting_ref=ref))
            launch.assert_not_called()
            self.assertEqual(result, {"status": "refused"})
            self.assertIsNone(session.meeting)

    async def test_stop_at_launch_landmark(self):
        from unittest.mock import patch
        from synthetics.browser_calendar import ZoomTarget
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()
        session = self.controller.sessions[self.args2["session"]]
        ref = "c" * 32
        session.meeting = (ref, "2099-12-17T15:00:00+00:00", ZoomTarget("123456789", None))

        async def stop(*args):
            self.feed("stop")
            return True

        self.window.ready = stop
        with patch("synthetics.zoom_launch.launch_zoom") as launch:
            result = await asyncio.to_thread(self.client.call, "browser_session",
                                             dict(self.args2, action="launch_zoom", meeting_ref=ref))
            launch.assert_not_called()
            self.assertEqual(result["status"], "closed")
            self.assertIsNone(session.meeting)

    async def test_one_shot_zoom_from_schedule(self):
        self.allow_fake_handoff()
        from unittest.mock import patch
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()
        from synthetics.browser_calendar import ZoomTarget
        target = ZoomTarget("123456789", "private")
        self.window.calendar = AsyncMock(return_value=(
            {"status": "found", "start": "2099-12-17T15:00:00+00:00"}, target))

        async def call(action, **kw):
            return await asyncio.to_thread(self.client.call, "browser_session",
                                           dict(self.args2, action=action, **kw))

        with patch("synthetics.zoom_launch.launch_zoom", return_value="dispatched") as launch:
            result = await call("next_meeting", zone="UTC")
            args = {"meeting_ref": result["meeting_ref"]}
            receipts = await asyncio.gather(call("launch_zoom", **args),
                                            call("launch_zoom", **args),
                                            return_exceptions=True)
            launch.assert_called_once_with(target.number, target.password)
            self.assertIn({"status": "dispatched"}, receipts)
            self.assertEqual(sum(isinstance(r, ValueError) for r in receipts), 1)
            self.assertIsNone(self.controller.sessions[self.args2["session"]].meeting)

    async def test_guard_uses_current_caller_not_session_origin(self):
        self.allow_fake_handoff()
        from unittest.mock import patch
        from synthetics.browser_calendar import ZoomTarget
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()
        self.client.close()
        await self.broker.revoke()
        self.store.run_finish(self.first.run_id, "waiting")
        second = self.caller()
        await self.broker.bind(second.run_id)
        self.client = Client(self.store.home, second.run_id)
        session = self.controller.sessions[self.args2["session"]]
        ref = "a" * 32
        session.meeting = (ref, "2099-12-17T15:00:00+00:00", ZoomTarget("123456789", "private"))
        with patch("synthetics.zoom_launch.launch_zoom") as launch, \
                patch("synthetics.zoom_launch.guarded_join", return_value="refused") as guard:
            result = await asyncio.to_thread(self.client.call, "browser_session",
                                             dict(self.args2, action="launch_zoom", meeting_ref=ref))
            self.assertEqual(result, {"status": "refused"})
            guard.assert_called_once_with(self.store.home, second.run_id, ref,
                                          "2099-12-17T15:00:00+00:00", "123456789", "private",
                                          meeting=self.controller.meeting)
            launch.assert_not_called()

    async def test_lease_ends_at_launch_landmark(self):
        self.allow_fake_handoff()
        from unittest.mock import patch
        from synthetics.browser_calendar import ZoomTarget
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()
        session = self.controller.sessions[self.args2["session"]]
        ref = "a" * 32
        session.meeting = (ref, "2099-12-17T15:00:00+00:00", ZoomTarget("123456789", None))

        async def finish(*args):
            self.store.run_finish(self.first.run_id, "waiting")
            return True

        self.window.ready = finish
        with patch("synthetics.zoom_launch.launch_zoom") as launch, \
                patch("synthetics.zoom_launch.guarded_join") as guard:
            with self.assertRaises(ValueError):
                await asyncio.to_thread(self.client.call, "browser_session",
                                        dict(self.args2, action="launch_zoom", meeting_ref=ref))
            guard.assert_not_called()
            launch.assert_not_called()

    async def test_fresh_reference_after_run_change_cannot_repeat_handoff(self):
        await self.check_relookup("dispatched")

    async def test_refused_handoff_also_blocks_relookup(self):
        await self.check_relookup("refused")

    async def check_relookup(self, outcome):
        self.allow_fake_handoff()
        from unittest.mock import patch
        from synthetics.browser_calendar import ZoomTarget
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()

        async def lookup(password):
            self.window.calendar = AsyncMock(return_value=(
                {"status": "found", "start": "2099-12-17T15:00:00+00:00"},
                ZoomTarget("123456789", password)))
            receipt = await asyncio.to_thread(self.client.call, "browser_session",
                                              dict(self.args2, action="next_meeting", zone="UTC"))
            return receipt["meeting_ref"]

        async def dispatch(ref):
            return await asyncio.to_thread(self.client.call, "browser_session",
                                           dict(self.args2, action="launch_zoom", meeting_ref=ref))

        with patch("synthetics.zoom_launch.launch_zoom", return_value=outcome) as launch:
            first = await lookup("original")
            self.assertEqual(await dispatch(first), {"status": outcome})
            launch.assert_called_once_with("123456789", "original")
            self.client.close()
            await self.acknowledged()
            await self.broker.revoke()
            self.store.run_finish(self.first.run_id, "waiting")
            second = self.caller()
            await self.broker.bind(second.run_id)
            self.client = Client(self.store.home, second.run_id)
            fresh = await lookup("rotated")
            self.assertNotEqual(fresh, first)
            result = await dispatch(fresh)
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(result, {"status": "refused"})

    async def test_launch_guards_and_uncertainty(self):
        self.allow_fake_handoff()
        from unittest.mock import patch
        from synthetics.browser_calendar import ZoomTarget
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()
        session = self.controller.sessions[self.args2["session"]]
        ref = "a" * 32
        target = ZoomTarget("123456789", "private")
        meeting = (ref, "2099-12-17T15:00:00+00:00", target)
        args = dict(self.args2, action="launch_zoom", meeting_ref=ref)

        async def call(**kw):
            return await asyncio.to_thread(self.client.call, "browser_session", dict(args, **kw))

        with patch("synthetics.zoom_launch.launch_zoom", return_value="uncertain") as launch:
            session.meeting = meeting
            for bad in [{"meeting_ref": "b" * 32}, {"action": "read"},
                        {"zone": "UTC"}, {"url": "https://zoom.us"}]:
                with self.assertRaises(ValueError):
                    await call(**bad)
            with self.assertRaises(ValueError):
                await self.controller.action(**args)
            self.assertEqual(session.meeting, meeting)
            session.meeting = (ref, "2000-01-01T00:00:00+00:00", target)
            self.assertEqual(await call(), {"status": "refused"})
            self.assertIsNone(session.meeting)
            launch.assert_not_called()
            session.meeting = meeting
            reply = await call()
            self.assertEqual(reply["effect"], "unknown")
            self.assertTrue(session.uncertain)
            session.meeting = meeting
            self.assertEqual((await call())["status"], "refused")
            launch.assert_called_once_with(target.number, target.password)

    async def test_calendar_private_reference(self):
        from synthetics.browser_calendar import ZoomTarget
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()
        target = ZoomTarget("123456789", "private")
        self.window.calendar = AsyncMock(return_value=(
            {"status": "found", "details": "private", "start": "2030-01-01T12:00:00+00:00"}, target))
        args = dict(self.args2, action="next_meeting")
        session = self.controller.sessions[args["session"]]

        async def call(**kw):
            return await asyncio.to_thread(self.client.call, "browser_session", dict(args, **kw))

        for bad in [{}, {"zone": "../bad"}, {"zone": "UTC", "action": "read"},
                    {"zone": "UTC", "name": "Join"}]:
            with self.assertRaises(ValueError):
                await call(**bad)
        self.window.calendar.assert_not_called()
        result = await call(zone="America/New_York")
        self.assertEqual(set(result), {"status", "start", "meeting_ref"})
        self.assertRegex(result["meeting_ref"], r"^[0-9a-f]{32}$")
        self.assertEqual(session.meeting, (result["meeting_ref"], result["start"], target))
        self.assertEqual(self.window.calendar.call_args.args[0], "America/New_York")
        self.assertIsNotNone(self.window.calendar.call_args.args[1].utcoffset())
        self.window.calendar.return_value = ({"status": "ambiguous"}, None)
        self.assertEqual(await call(zone="UTC"), {"status": "ambiguous"})
        self.assertIsNone(session.meeting)
        self.window.calendar.return_value = ({"status": "found", "start": result["start"]}, target)
        again = await call(zone="UTC")
        self.assertNotEqual(result["meeting_ref"], again["meeting_ref"])
        await call(action="close")
        self.assertIsNone(session.meeting)

    async def test_rotation(self):
        await self.start()
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.client.close()
        await self.broker.revoke()
        self.assertFalse(self.file.exists())
        self.store.run_finish(self.first.run_id, "waiting")
        second = self.caller()
        path = await self.broker.bind(second.run_id)
        with self.assertRaises(ValueError):
            await asyncio.to_thread(self.client.call, "browser_session", self.args2)
        self.assertFalse(self.window.closed.is_set())
        client = Client(self.store.home, second.run_id)
        result = await asyncio.to_thread(client.call, "browser_session", dict(self.args2, action="read"))
        self.assertEqual(result["text"], "private inventory")
        self.assertEqual(self.launches, 1)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            Client(self.store.home, second.run_id)

    async def raw(self, **changes):
        data = json.loads(self.file.read_text())
        address = data.pop("address")
        reader, writer = await asyncio.open_unix_connection(address)
        self.addCleanup(writer.close)
        data.update(name="browser_session", args=dict(self.args2, action="click", name="Add"))
        data.update(changes)
        writer.write(json.dumps(data).encode() + b"\n")
        return reader, writer

    async def test_wrong_home_and_token(self):
        await self.start()
        self.window.perform = AsyncMock(return_value={"status": "dispatched"})
        for change in [dict(home="/wrong"), dict(token="bad"), dict(run="wrong")]:
            reader, writer = await self.raw(**change)
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
            writer.close()
        self.window.perform.assert_not_called()

    async def test_acknowledged_and_invalid_requests(self):
        await self.start()
        self.window.perform = AsyncMock(return_value={"status": "dispatched"})
        args = dict(self.args2, action="click", name="Add")
        for bad in [dict(args, script="sentinel"), dict(args, name=["sentinel"])]:
            with self.assertRaisesRegex(ValueError, "Do not retry") as caught:
                await asyncio.to_thread(self.client.call, "browser_session", bad)
            self.assertNotIn("sentinel", str(caught.exception))
        self.window.perform.assert_not_called()
        result = await asyncio.to_thread(self.client.call, "browser_session", args)
        self.assertEqual(result["status"], "dispatched")
        await self.acknowledged()
        await asyncio.wait_for(self.broker.revoke(), 2)
        self.assertFalse(self.controller.sessions[self.args2["session"]].uncertain)
        self.window.perform.assert_awaited_once()

    async def test_lost_reply(self):
        await self.start()
        self.window.perform = AsyncMock(return_value={"status": "dispatched"})
        reader, writer = await self.raw()
        self.assertIn(b"dispatched", await asyncio.wait_for(reader.readline(), 2))
        writer.close()
        await asyncio.wait_for(self.broker.revoke(), 2)
        self.assertTrue(self.controller.sessions[self.args2["session"]].uncertain)
        self.window.perform.assert_awaited_once()

    async def interrupted(self, revoke):
        await self.start()
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def perform(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.window.perform = perform
        reader, writer = await self.raw()
        await asyncio.wait_for(entered.wait(), 2)
        if revoke:
            await asyncio.wait_for(self.broker.revoke(), 2)
        else:
            writer.close()
        await asyncio.wait_for(cancelled.wait(), 2)
        await asyncio.wait_for(self.broker.revoke(), 2)
        self.assertTrue(self.controller.sessions[self.args2["session"]].uncertain)
        self.assertFalse(self.window.closed.is_set())

    async def test_eof(self):
        await self.interrupted(False)

    async def test_revocation(self):
        await self.interrupted(True)
