"""Calendar to real guard and provider. Neither native boundary is live."""
import asyncio
import hashlib
import sys
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from synthetics import zoom_launch as zoom
from synthetics.browser_calendar import ZoomTarget
from tests import test_browser_ipc as ipc
from tests.test_noteling_audio import BASE, NUMBER, READ, DIALOG, joined, receipt


class CalendarAudio(IsolatedAsyncioTestCase):
    asyncSetUp = ipc.Bridge.asyncSetUp
    start = ipc.Bridge.start
    acknowledged = ipc.Bridge.acknowledged
    caller = ipc.Bridge.caller
    feed = ipc.Bridge.feed

    async def setup_audio(self, *results):
        self.real_rule = zoom.readiness_rule
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()
        self.window.calendar = AsyncMock(return_value=(
            {"status": "found", "start": "2099-12-17T15:00:00+00:00"},
            ZoomTarget(NUMBER, "password_canary")))
        self.existing = {m["id"] for m in self.store.outbox_list()}
        self.ops = []
        self.urls = []

        def send(request):
            url = request["action"]
            self.urls.append(url)
            self.at_send = self.ops.copy()
            if url == "attend":
                from synthetics.store import Store
                self.room = request["meeting"]
                with Store(request["home"]) as db:
                    db.meeting_begin(self.room, "stand", session=True)
            elif request["meeting"] != self.room:
                self.urls.append("wrong room")
            return True

        def arm(audio):
            return lambda current: dict(before=0, after=1, own_launch=current is audio,
                                        prompt=True, unique_new=True, continuous=True,
                                        exclusive=True, session=BASE, number=NUMBER,
                                        mode="verified number")

        self.controller.meeting = zoom.Meeting(send, speech_observer=arm,
                                               mic_run=lambda *args: None)
        self.binary = Path(self.store.home).resolve() / "fixture"
        self.binary.write_bytes(b"fake native")
        self.binary.chmod(0o700)
        self.pin = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        responses = iter(results)

        def native(argv, **kw):
            self.ops.append(argv[2])
            if argv[0] != str(self.binary):
                self.ops.append("bad path")
            if argv[2] == "baseline":
                return receipt(baseline=BASE)
            return next(responses)

        def dispatch(*args):
            from synthetics.store import Store
            with Store(self.store.home) as db:
                self.ops.append(db._all("join_attempts")[0]["status"])
            return "dispatched"

        def ready(audio):
            self.ops.append("ready")
            return True

        for p in (patch.object(zoom, "launch_zoom", side_effect=dispatch),
                  patch("subprocess.run", side_effect=native),
                  patch.object(sys, "platform", "darwin"),
                  patch.object(zoom, "_BINARY", self.binary, create=True),
                  patch.object(zoom, "_AUDIO_SHA256", self.pin, create=True),
                  patch.object(zoom, "readiness_rule", return_value=ready, create=True)):
            p.start()
            self.addCleanup(p.stop)

        # Release retained audio before removing the fake native boundary.
        self.addCleanup(self.controller.meeting.shutdown)

    async def join(self):
        async def call(action, **kwargs):
            return await asyncio.to_thread(self.client.call, "browser_session",
                                           dict(self.args2, action=action, **kwargs))
        found = await call("next_meeting", zone="UTC")
        result = await call("launch_zoom", meeting_ref=found["meeting_ref"])
        dump = "\n".join(self.store.db.iterdump())
        for secret in (NUMBER, BASE, "password_canary", found["meeting_ref"], "raw_canary"):
            self.assertNotIn(secret, dump)
            self.assertNotIn(secret, str(result))
        return result

    async def test_unsupported_floor_preserves_ref_before_native_work(self):
        await self.setup_audio(READ, joined("muted"))
        with patch("synthetics.runtime.read_state", return_value={
                "effective": {"brain": "configured"}}):
            self.assertEqual(await self.join(), {"status": "refused"})
        session = self.controller.sessions[self.args2["session"]]
        self.assertIsNotNone(session.meeting)
        self.assertEqual(self.ops, [])
        self.assertFalse(self.store._all("join_attempts"))

    async def test_real_readiness_between_dispatch_and_audio(self):
        await self.setup_audio(READ, READ, joined("muted"),
                               receipt(pressed=True, state_after="left"))
        zoom.readiness_rule.side_effect = self.real_rule
        self.assertEqual(await self.join(), {"status": "dispatched"})
        self.assertEqual(self.at_send, ["baseline", "claimed", "audio", "audio", "audio_joined"])

    async def test_claim_order_and_duplicate(self):
        await self.setup_audio(READ, joined("unmuted"),
                               receipt(pressed=True, state_before="unmuted", state_after="muted"),
                               receipt(pressed=True, state_after="left"))
        self.assertEqual(await self.join(), {"status": "dispatched"})
        self.assertEqual(await self.join(), {"status": "refused"})
        self.assertEqual(self.ops, ["baseline", "claimed", "ready", "audio", "audio_joined",
                                    "muted"])
        self.assertEqual(self.urls, ["attend"])
        self.assertEqual(self.at_send, self.ops)

    async def test_shutdown_ends_once_and_leaves(self):
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))
        self.assertEqual(await self.join(), {"status": "dispatched"})
        await self.controller.shutdown()
        self.assertTrue(self.controller.meeting.shutdown())
        self.assertEqual(self.urls, ["attend", "end"])
        self.assertEqual(self.ops[-1], "left")

    async def test_end_failure_still_leaves_no_retry(self):
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))
        self.assertEqual(await self.join(), {"status": "dispatched"})
        self.controller.meeting.send = lambda request: self.urls.append(request["action"])  # None is not acceptance
        with self.assertRaisesRegex(RuntimeError, "Meeting teardown"):
            await self.controller.shutdown()
        self.controller.meeting.shutdown()
        self.assertEqual(self.urls, ["attend", "end"])
        self.assertEqual(self.ops.count("left"), 1)

    async def test_no_transport_no_claim(self):
        await self.setup_audio()
        self.controller.meeting = zoom.Meeting()
        self.assertEqual(await self.join(), {"status": "refused"})
        self.assertFalse(self.ops)
        self.assertFalse(self.store._all("join_attempts"))

    async def failed_attend(self, failure):
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))

        def send(request):
            url = request["action"]
            self.urls.append(url)
            if url == "end":
                raise TimeoutError("raw_canary")
            if failure:
                raise failure
            return False

        self.controller.meeting.send = send
        self.assertEqual((await self.join())["status"], "uncertain")
        self.controller.meeting.shutdown()
        self.store.recover_runs()
        self.assertEqual(self.urls, ["attend", "end"])
        self.assertEqual(self.ops.count("left"), 1)
        alert, = [m for m in self.store.outbox_list() if m["id"] not in self.existing]
        self.assertIn("Stand", alert["body"])
        self.assertEqual(alert["level"], "urgent")

    async def test_stand_not_running(self):
        await self.failed_attend(ProcessLookupError("raw_canary"))

    async def test_turn_ends_during_attend(self):
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))

        def send(request):
            url = request["action"]
            self.urls.append(url)
            if url == "attend":
                from synthetics.store import Store
                with Store(self.store.home) as db:
                    db.run_finish(self.first.run_id, "done")
            return True

        self.controller.meeting.send = send
        with self.assertRaises(ValueError):
            await self.join()
        self.assertEqual(self.urls, ["attend", "end"])
        self.assertEqual(self.ops.count("left"), 1)
        self.assertEqual(self.store._all("join_attempts")[0]["status"], "uncertain")
        alert, = [m for m in self.store.outbox_list() if m["id"] not in self.existing]
        self.assertEqual(alert["level"], "urgent")

    async def test_stand_busy_refused(self):
        await self.failed_attend(None)

    async def test_dialog_one_urgent_even_after_recovery(self):
        await self.setup_audio(READ, receipt(13, reason="no_readback", error="raw_canary",
                                             pressed=True))
        self.assertEqual((await self.join())["status"], "uncertain")
        self.assertEqual(self.ops, ["baseline", "claimed", "ready", "audio", "audio_joined"])
        self.store.recover_runs()
        alert, = [m for m in self.store.outbox_list() if m["id"] not in self.existing]
        self.assertEqual(alert["level"], "urgent")
        self.assertEqual(self.urls, [])
        self.assertIn("Join with Computer Audio may be showing", alert["body"])
        self.assertIn("Do not retry", alert["body"])

    async def test_ambiguous_stops(self):
        await self.setup_audio(READ, receipt(12, reason="app_ambiguous", error="raw_canary"))
        self.assertEqual((await self.join())["status"], "uncertain")
        self.assertEqual(self.ops, ["baseline", "claimed", "ready", "audio", "audio_joined"])
        alert, = [m for m in self.store.outbox_list() if m["id"] not in self.existing]
        self.assertNotIn("Join with Computer Audio", alert["body"])

    async def test_cancel_during_readiness(self):
        await self.setup_audio(READ, DIALOG)

        def cancel(audio):
            from synthetics.store import Store
            with Store(self.store.home) as db:
                db.run_finish(self.first.run_id, "done")
            return True

        zoom.readiness_rule.return_value = cancel
        with self.assertRaises(ValueError):
            await self.join()
        self.assertEqual(self.ops, ["baseline", "claimed"])
        self.assertEqual(self.store._all("join_attempts")[0]["status"], "uncertain")

    async def test_readiness_requires_explicit_success(self):
        await self.setup_audio(READ, joined("muted"))
        zoom.readiness_rule.return_value = lambda audio: "unknown"
        self.assertEqual((await self.join())["status"], "uncertain")
        self.assertEqual(self.ops, ["baseline", "claimed"])

    async def test_missing_rule_or_untrusted_binary(self):
        await self.setup_audio()
        with patch.object(zoom, "_AUDIO_SHA256", None):
            self.assertEqual(await self.join(), {"status": "refused"})
        with patch.object(zoom, "readiness_rule", return_value=None):
            self.assertEqual(await self.join(), {"status": "refused"})
        alias = self.binary.with_name("alias")
        alias.symlink_to(self.binary)
        with patch.object(zoom, "_BINARY", alias):
            self.assertEqual(await self.join(), {"status": "refused"})
        self.binary.write_bytes(b"changed")
        self.assertEqual(await self.join(), {"status": "refused"})
        self.assertEqual(self.urls, [])
        self.assertEqual(self.ops, [])
        self.assertFalse(self.store._all("join_attempts"))

    async def test_receipt_without_pending_is_not_dispatch(self):
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))
        self.controller.meeting.send = lambda request: True
        with patch.object(zoom, "PENDING_SECONDS", .05, create=True):
            self.assertEqual((await self.join())["status"], "uncertain")
        self.assertEqual(self.ops.count("left"), 1)

    async def test_missing_attachment_leaves_once(self):
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))
        with patch.object(zoom, "ATTACH_SECONDS", .25, create=True):
            self.assertEqual((await self.join())["status"], "dispatched")
        self.assertEqual(self.store._all("join_attempts")[0]["status"], "claimed")
        self.store.run_finish(self.first.run_id, "done")
        await asyncio.to_thread(self.controller.meeting.watcher.join, 3)
        self.assertEqual(self.store._all("join_attempts")[0]["status"], "uncertain")
        self.controller.meeting.shutdown()
        self.store.recover_runs()
        self.assertEqual(self.ops.count("left"), 1)
        self.assertEqual(self.urls, ["attend", "end"])
        self.assertEqual(len([m for m in self.store.outbox_list() if m["id"] not in self.existing]), 1)

    async def test_ready_after_yield(self):
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))
        self.assertEqual((await self.join())["status"], "dispatched")
        room = self.store.meeting_pending()["meeting"]
        self.store.run_finish(self.first.run_id, "done")
        hold = self.store.meeting_attach(room)
        run = self.store.meeting_run_begin(room, hold["token"])
        await asyncio.sleep(.25)
        self.assertEqual(self.store._all("join_attempts")[0]["status"], "claimed")
        self.assertFalse(self.store.floor_ready(room, "wrong", run["id"]))
        self.assertTrue(self.store.floor_ready(room, hold["token"], run["id"]))
        await asyncio.to_thread(self.controller.meeting.watcher.join, 3)
        self.assertEqual(self.store._all("join_attempts")[0]["status"], "dispatched")
        self.assertEqual(self.urls, ["attend"])


    async def test_stale_pending_never_ends_other_room(self):
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))
        calls = []

        def send(request):
            calls.append(request)
            if request["action"] == "attend":
                from synthetics.store import Store
                with Store(request["home"]) as db:
                    db.meeting_begin("manual", "stand", session=True)
                return True
            return False  # mismatched End ignored

        self.controller.meeting.send = send
        self.assertEqual((await self.join())["status"], "uncertain")
        attend, end = calls
        self.assertRegex(attend["meeting"], r"^stand-[a-f0-9-]{36}$")
        self.assertEqual(end, dict(attend, action="end"))
        self.assertEqual(self.store.meeting_pending()["meeting"], "manual")
        self.assertEqual(self.ops.count("left"), 1)

    async def test_no_reply_and_operator_cleared_retry_use_distinct_sessions(self):
        cycle = (READ, joined("muted"), receipt(pressed=True, state_after="left"))
        await self.setup_audio(*cycle, *cycle)
        calls = []
        self.controller.meeting.send = calls.append  # no reply to either action
        with patch("webbrowser.open") as link, patch("subprocess.Popen") as spawn:
            self.assertEqual((await self.join())["status"], "uncertain")
            first, = self.store._all("join_attempts")
            self.assertEqual(first["status"], "uncertain")

            # Exercise the worker boundary directly: browser tokens are single-use.
            def retry():
                return zoom.guarded_join(self.store.home, self.first.run_id, "f" * 32,
                                         "2099-12-17T15:00:00+00:00", NUMBER, None,
                                         meeting=self.controller.meeting)

            self.assertEqual(retry(), "refused")
            self.assertEqual(len(calls), 2)
            self.store.clear_join(first["id"])  # simulate explicit operator clearance
            self.assertEqual(retry(), "uncertain")
            link.assert_not_called()
            spawn.assert_not_called()
        self.assertEqual([a["status"] for a in self.store._all("join_attempts")],
                         ["uncertain", "uncertain"])
        self.assertEqual(self.ops.count("left"), 2)
        for call in zoom.subprocess.run.call_args_list:
            self.assertEqual(call.args[0][0], str(self.binary))
            self.assertNotIn("stand://", str(call))
        a, end_a, b, end_b = calls
        for attend, end in ((a, end_a), (b, end_b)):
            self.assertEqual(attend["action"], "attend")
            self.assertEqual(attend["home"], str(self.store.home.resolve()))
            self.assertRegex(attend["meeting"],
                             r"^stand-[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$")
            self.assertEqual(end, dict(attend, action="end"))
        self.assertNotEqual(a["meeting"], b["meeting"])

    async def test_launch_opens_speech_lane_until_shutdown(self):
        await self._speech_lane(abort=False)

    async def test_terminal_playback_error_remutes_then_watcher_ends_once(self):
        await self._speech_lane(abort=True)

    async def _speech_lane(self, abort):
        from synthetics import zoom_link
        from tests.test_noteling_mic import success
        await self.setup_audio(READ, joined("muted"), receipt(pressed=True, state_after="left"))
        launch = dict(before=0, after=1, own_launch=True, prompt=True, unique_new=True,
                      continuous=True, exclusive=True, session=BASE,
                      number=NUMBER, mode="verified number")

        def native(args, digits, deadline):
            opening = args[1] == "unmuted"
            self.ops.append("unmute" if opening else "mute")
            report = success() if opening else success("unmuted", "muted")
            return report, dict(launch, unique=True)

        meeting = self.controller.meeting
        with patch.object(meeting, "speech_observer", lambda audio: lambda current: launch), patch.object(meeting, "mic_run", native):
            self.assertEqual(await self.join(), {"status": "dispatched"})
            room = self.room
            self.store.run_finish(self.first.run_id, "done")
            hold = self.store.meeting_attach(room)
            run = self.store.meeting_run_begin(room, hold["token"])
            mic = await asyncio.to_thread(zoom_link.connect, self.store.home, room, hold, run["id"])
            self.assertIsNotNone(mic)
            self.addCleanup(mic.close)
            self.assertTrue(self.store.floor_ready(room, hold["token"], run["id"]))
            for _ in range(100):
                if self.controller.meeting.attempt is None:
                    break
                await asyncio.sleep(.02)
            self.assertIsNone(self.controller.meeting.attempt)
            self.assertTrue(await asyncio.to_thread(mic, "unmute"))
            if abort:
                self.assertTrue(await asyncio.to_thread(mic, "abort"))
                watcher = self.controller.meeting.watcher
                await asyncio.to_thread(watcher.join, 2)
                self.assertFalse(watcher.is_alive())
                self.assertEqual(self.urls, ["attend", "end"])
            await self.controller.shutdown()
            self.assertEqual(self.ops[-3:], ["unmute", "mute", "left"])
            self.assertEqual(self.urls, ["attend", "end"])
