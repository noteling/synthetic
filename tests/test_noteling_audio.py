"""Noteling 0.10.44 receipts, never a native launch."""
import json
import subprocess
import unittest
from unittest.mock import patch

from synthetics import noteling_audio, zoom_launch


NUMBER = "987654321"
EXE = "/fixture/Noteling"
BASE = "b1.123.4_567.8,9." + "a" * 64


def receipt(code=0, **fields):
    body = dict(exit=code, ok=code == 0, binding="verified number", **fields)
    return subprocess.CompletedProcess([], code, json.dumps(body).encode())


READ = receipt(pressed=False, audio_state="not_joined")
CHANGE = receipt(12, reason="state_changed", pressed=False,
                 state_before="not_joined", audio_state="not_joined")
DIALOG = receipt(13, reason="no_readback", pressed=True,
                 state_before="not_joined", audio_state="not_joined")


def joined(mic, pressed=True):
    return receipt(pressed=pressed, audio_state="joined",
                   state_before="not_joined" if pressed else mic, state_after=mic)


class NativeFixture(unittest.TestCase):
    def setUp(self):
        native = patch.object(subprocess, "run")
        self.run = native.start()
        self.addCleanup(native.stop)
        dispatch = patch.object(zoom_launch, "launch_zoom", return_value="dispatched")
        self.launch = dispatch.start()
        self.addCleanup(dispatch.stop)

    def start(self, *results):
        self.run.reset_mock()
        self.run.side_effect = [receipt(baseline=BASE), *results]
        self.audio = noteling_audio.prepare(NUMBER, EXE, enabled=True)
        self.assertIsNotNone(self.audio)
        return zoom_launch._enter(self.audio, NUMBER, None, lambda: True, lambda audio: True)

    def operations(self, *ops):
        self.assertEqual(self.run.call_count, 1 + len(ops))
        tokens = set()
        for call, op in zip(self.run.call_args_list, ("baseline", *ops)):
            args = [EXE, "--ensure", op, "--profile", "zoom", "--json"]
            if op != "baseline":
                args += ["--baseline", BASE, "--number-stdin"]
            if op not in ("baseline", "audio"):
                token = call.args[0][-1]
                self.assertRegex(token, "^[a-f0-9]{64}$")
                self.assertNotIn(token, tokens)
                tokens.add(token)
                args += ["--token", token]
            self.assertEqual(call.args, (args,))
            self.assertEqual(call.kwargs["input"], b"" if op == "baseline" else NUMBER.encode())
            self.assertTrue(0 < call.kwargs["timeout"] <= 15)


class AudioTest(NativeFixture):
    def test_release_pin(self):
        # Executable, not the disk image. Do not inspect the installed app.
        self.assertEqual(zoom_launch._AUDIO_SHA256,
                         "9d35b7521240db19d693f5c117c2795e9d7ddff00183a4a450d143e1d7e7d66b")
        self.assertEqual(str(zoom_launch._BINARY), "/Applications/Noteling.app/Contents/MacOS/Noteling")

    def test_disabled(self):
        with patch.object(zoom_launch, "_AUDIO_SHA256", None):
            self.assertIsNone(zoom_launch.audio_session(NUMBER))
        self.assertIsNone(noteling_audio.prepare(NUMBER, EXE))
        self.assertIsNone(noteling_audio.prepare(NUMBER, EXE, enabled="false"))
        self.assertIsNone(noteling_audio.prepare(NUMBER, "Noteling", enabled=True))
        self.assertIsNone(noteling_audio.prepare(NUMBER + "\n", EXE, enabled=True))
        self.run.assert_not_called()

    def test_invalid_baseline(self):
        for result in [receipt(baseline="invalid"), receipt(12, reason="meeting_open"),
                       subprocess.TimeoutExpired([], 15)]:
            self.run.side_effect = [result]
            self.assertIsNone(noteling_audio.prepare(NUMBER, EXE, enabled=True))

    def test_no_change_on_initial_joined_or_unknown(self):
        for result in [joined("unmuted", False), receipt(pressed=False, audio_state="unknown"),
                       receipt(pressed=True, audio_state="not_joined")]:
            self.assertEqual(self.start(result), "uncertain")
            self.operations("audio")

    def test_muted_and_auto_join_between_calls(self):
        for pressed in [True, False]:
            self.assertEqual(self.start(READ, joined("muted", pressed)), "dispatched")
            self.operations("audio", "audio_joined")

    def test_immediate_mute_only_on_positive_unmuted(self):
        for pressed in [True, False]:
            mute = receipt(pressed=pressed, state_before="unmuted" if pressed else "muted",
                           state_after="muted")
            self.assertEqual(self.start(READ, joined("unmuted"), mute), "dispatched")
            self.operations("audio", "audio_joined", "muted")

    def test_state_changed_never_represses(self):
        self.assertEqual(self.start(READ, CHANGE, joined("muted", False)), "dispatched")
        self.operations("audio", "audio_joined", "audio")
        mute = receipt(pressed=True, state_before="unmuted", state_after="muted")
        self.assertEqual(self.start(READ, CHANGE, joined("unmuted", False), mute), "dispatched")
        self.operations("audio", "audio_joined", "audio", "muted")
        self.assertEqual(self.start(READ, CHANGE, READ, receipt(11)), "uncertain")
        self.operations("audio", "audio_joined", "audio", "left")

    def test_possible_dialog_stops(self):
        self.assertEqual(self.start(READ, DIALOG), "uncertain")
        self.assertIs(self.audio.dialog, True)
        self.audio.ensure_audio_joined()
        self.audio.ensure_muted()
        self.operations("audio", "audio_joined")

    def test_no_retry_on_untrusted_receipt_or_timeout(self):
        for bad in [subprocess.CompletedProcess([], 0, b'{"exit":false,"ok":true}'),
                    subprocess.CompletedProcess([], 0, b'private'),
                    subprocess.TimeoutExpired([], 15),
                    joined("unknown"),
                    subprocess.CompletedProcess([], 0, joined("muted").stdout.replace(
                        b"verified number", b"token-only"))]:
            self.assertEqual(self.start(READ, bad, receipt(11)), "uncertain")
            self.audio.ensure_audio_joined()
            self.operations("audio", "audio_joined", "left")

    def test_ambiguous_binding_cannot_authorize_join(self):
        for read in [subprocess.CompletedProcess([], 0, READ.stdout.replace(
                b"verified number", b"token-only")), receipt(11, reason="binding_lost"),
                subprocess.CompletedProcess([], 0, READ.stdout.replace(b'"exit": 0', b'"exit": false'))]:
            self.assertEqual(self.start(read), "uncertain")
            self.assertEqual(self.audio.ensure_audio_joined(), "unknown")
            self.operations("audio")

    def test_bad_mute_triggers_one_bound_leave(self):
        left = receipt(pressed=True, state_after="left")
        self.assertEqual(self.start(READ, joined("unmuted"),
                                    receipt(pressed=True, state_after="unmuted"), left), "uncertain")
        self.audio.leave()
        self.operations("audio", "audio_joined", "muted", "left")

    def test_ambiguous_exit_stops_even_cleanup(self):
        ambiguous = receipt(12, reason="app_ambiguous", pressed=False)
        self.run.side_effect = [receipt(12, reason="app_ambiguous", baseline=BASE)]
        self.assertIsNone(noteling_audio.prepare(NUMBER, EXE, enabled=True))
        for results, ops in [
                ([ambiguous], ["audio"]),
                ([READ, subprocess.CompletedProcess([], 12, joined("muted").stdout)], ["audio", "audio_joined"]),
                ([READ, ambiguous], ["audio", "audio_joined"]),
                ([READ, CHANGE, ambiguous], ["audio", "audio_joined", "audio"]),
                ([READ, joined("unmuted"), CHANGE], ["audio", "audio_joined", "muted"]),
                ([READ, joined("unmuted"), ambiguous], ["audio", "audio_joined", "muted"])]:
            with self.subTest(ops=ops):
                self.assertEqual(self.start(*results), "uncertain")
                self.assertFalse(self.audio.leave())
                self.operations(*ops)

    def test_changed_requires_matching_prior_state(self):
        for fields in [dict(reason="state_unknown", pressed=False),
                       dict(reason="state_changed", pressed=True),
                       dict(reason="state_changed", pressed=False),
                       dict(reason="state_changed", pressed=False, state_before="not_joined",
                            audio_state="joined")]:
            self.assertEqual(self.start(READ, receipt(12, **fields), joined("muted", False)),
                             "uncertain")
            self.operations("audio", "audio_joined")


def waiting(reason, **fields):
    body = dict(exit=3, ok=False, reason=reason, **fields)
    return subprocess.CompletedProcess([], 3, json.dumps(body).encode())


class Readiness(NativeFixture):
    def enter(self, *responses, active=lambda: True):
        self.run.reset_mock()
        self.run.side_effect = [receipt(baseline=BASE), *responses]
        self.audio = noteling_audio.prepare(NUMBER, EXE, enabled=True)
        return zoom_launch._enter(self.audio, NUMBER, None, active,
                                  zoom_launch.readiness_rule(active))

    @patch("synthetics.zoom_launch.time.sleep")
    def test_only_positive_observation_then_fresh_read(self, sleep):
        self.assertEqual(self.enter(waiting("no_app"), waiting("no_meeting"),
                                    READ, READ, joined("muted")), "dispatched")
        self.operations("audio", "audio", "audio", "audio", "audio_joined")
        self.launch.assert_called_once()
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(self.enter(READ, joined("unmuted", False)), "uncertain")
        self.operations("audio", "audio")

    @patch("synthetics.zoom_launch.time.sleep")
    def test_stop_on_ambiguity_or_invalid_receipt(self, sleep):
        for reply in [waiting("audio_prompt_only"), waiting("read_truncated"),
                      waiting("no_app", pressed=False), waiting("no_meeting", binding="verified number"),
                      receipt(12, reason="two_meetings"), receipt(14, reason="number_mismatch"),
                      receipt(pressed=False, audio_state="unknown"), joined("muted", False),
                      receipt(pressed=False, audio_state="not_joined", state_before="muted"),
                      receipt(pressed=True, audio_state="not_joined"), subprocess.TimeoutExpired([], 1)]:
            with self.subTest(reply=reply):
                self.assertEqual(self.enter(reply, READ), "uncertain")
                self.operations("audio")
        sleep.assert_not_called()

    def test_no_late_success(self):
        with patch("synthetics.zoom_launch.time.monotonic", side_effect=[0, 1, 100]):
            self.assertEqual(self.enter(READ), "uncertain")
        self.operations("audio")
        self.assertLess(self.run.call_args.kwargs["timeout"], 15)

    @patch("synthetics.zoom_launch.time.sleep")
    def test_stop_on_cancellation_and_attempt_limit(self, sleep):
        self.assertEqual(self.enter(waiting("no_app"), READ,
                                    active=lambda: not sleep.called), "uncertain")
        self.operations("audio")
        self.assertEqual(self.enter(*[waiting("no_app")] * 50), "uncertain")
        self.operations(*["audio"] * 20)


class BusyLeave(NativeFixture):
    @patch("synthetics.noteling_audio.time.sleep")
    def test_only_busy_retries(self, sleep):
        busy = receipt(20, reason="ensure_busy")
        left = receipt(pressed=True, state_after="left")
        for results, expected in [([busy, busy, left], True), ([busy]*3, False),
                                  ([receipt(20, reason="other")], False),
                                  ([receipt(20, reason="ensure_busy", pressed=True)], False),
                                  ([receipt(21, reason="deadline_before_press")], False)]:
            self.run.reset_mock()
            self.run.side_effect = [receipt(baseline=BASE), *results]
            audio = noteling_audio.prepare(NUMBER, EXE, enabled=True)
            audio.can_leave = True
            self.assertIs(audio.leave(), expected)
            self.assertFalse(audio.leave())
            self.operations(*(["left"] * len(results)))
