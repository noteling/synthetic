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
    caller = ipc.Bridge.caller
    feed = ipc.Bridge.feed

    async def setup_audio(self, *results):
        self.args.update(return_origin="https://calendar.google.com")
        await self.start()
        self.window.calendar = AsyncMock(return_value=(
            {"status": "found", "start": "2099-12-17T15:00:00+00:00"},
            ZoomTarget(NUMBER, "password_canary")))
        self.existing = {m["id"] for m in self.store.outbox_list()}
        self.ops = []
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

    async def test_claim_order_and_duplicate(self):
        await self.setup_audio(READ, joined("unmuted"),
                               receipt(pressed=True, state_before="unmuted", state_after="muted"))
        self.assertEqual(await self.join(), {"status": "dispatched"})
        self.assertEqual(await self.join(), {"status": "refused"})
        self.assertEqual(self.ops, ["baseline", "claimed", "ready", "audio", "audio_joined",
                                    "muted", "baseline"])

    async def test_dialog_one_urgent_even_after_recovery(self):
        await self.setup_audio(READ, receipt(13, reason="no_readback", error="raw_canary",
                                             pressed=True))
        self.assertEqual((await self.join())["status"], "uncertain")
        self.assertEqual(self.ops, ["baseline", "claimed", "ready", "audio", "audio_joined"])
        self.store.recover_runs()
        alert, = [m for m in self.store.outbox_list() if m["id"] not in self.existing]
        self.assertEqual(alert["level"], "urgent")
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
        self.assertEqual(self.ops, [])
        self.assertFalse(self.store._all("join_attempts"))
