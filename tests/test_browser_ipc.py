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
