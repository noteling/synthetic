"""Mic-only native contract: no application or helper runs."""
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from synthetics.floorzoom import BoundZoom, speech_turn
from synthetics.noteling_audio import _Audio

NUMBER = "123456789"
BASE = "b1.123.4_567.8,9." + "a" * 64


def success(before="muted", after="unmuted", **changes):
    data = dict(exit=0, ok=True, pressed=before != after, state_before=before,
                state_after=after, binding="verified number")
    return dict(data, **changes)


class StrictMic(unittest.TestCase):
    def setUp(self):
        self.audio = _Audio(NUMBER, "/fixture")
        self.audio.baseline = BASE
        self.audio.next_step = "audio_joined"
        self.audio._call = Mock(return_value=success("not_joined", "muted", audio_state="joined"))
        self.assertEqual(self.audio.ensure_audio_joined(), "muted")
        self.binding = dict(session=BASE, number=NUMBER, mode="verified number",
                            continuous=True, unique=True, exclusive=True)
        self.run = Mock(return_value=(success(), self.binding))
        self.launch = dict(before=0, after=1, own_launch=True, prompt=True, unique_new=True,
                           continuous=True, exclusive=True, session=BASE,
                           number=NUMBER, mode="verified number")
        self.zoom = self.audio.bind_speech(self.launch, self.run)

    def test_only_strict_calls(self):
        self.assertIsInstance(self.zoom, BoundZoom)
        for action, target in (("unmute", "unmuted"), ("mute", "muted")):
            self.assertTrue(self.zoom(action))
            args, digits, deadline = self.run.call_args.args
            self.assertEqual(args[:-1], ["--ensure", target, "--profile", "zoom", "--json",
                                         "--mic-only", "--deadline", "2", "--baseline", BASE,
                                         "--number-stdin", "--token"])
            self.assertRegex(args[-1], "^[a-f0-9]{64}$")
            self.assertEqual(digits, NUMBER.encode())
            self.assertGreater(deadline, 0)
            self.run.return_value = success("muted", "muted"), self.binding
        self.assertNotEqual(*[c.args[0][-1] for c in self.run.call_args_list])
        self.assertFalse(self.zoom("leave"))
        self.assertEqual(self.run.call_count, 2)

    def test_refusals(self):
        for code, outcome in [(20, "ensure_busy"), (21, "mic_only_refused"),
                              (11, "binding_mismatch"), (13, "no_readback")]:
            self.run.return_value = dict(exit=code, ok=False, reason="private", steps=["private"]), None
            self.assertFalse(self.zoom("unmute"))
            self.assertEqual(self.audio.mic_outcome, outcome)
        self.assertEqual(self.run.call_count, 4)

    def test_no_success_without_independent_binding(self):
        for change in (dict(session="stale"), dict(number=None), dict(continuous=False),
                       dict(mode="token-only"), dict(unique=False), dict(exclusive=False)):
            self.run.return_value = success(), dict(self.binding, **change)
            self.assertFalse(self.zoom("unmute"))
            self.assertEqual(self.audio.mic_outcome, "unknown")

    def test_malformed(self):
        for bad in (success(pressed=False), success("not_joined"), success(error="bad"),
                    success(binding="token-only"), success(reason="other"), success(exit=False),
                    success("unmuted", "muted"), success(ok=1), None, TimeoutError("private")):
            self.run.side_effect = [bad if isinstance(bad, Exception) else (bad, self.binding)]
            self.assertFalse(self.zoom("unmute"))
            self.assertEqual(self.audio.mic_outcome, "unknown")

    def test_wrong_launch_or_expired_authority(self):
        for change in (dict(session="other"), dict(number="123456788"),
                       dict(mode="token-only", number=None), dict(unique_new=False)):
            with self.assertRaises(ValueError):
                self.audio.bind_speech(dict(self.launch, **change), self.run)
        self.audio.entry_muted = False
        with self.assertRaises(ValueError):
            self.audio.bind_speech(self.launch, self.run)
        self.audio.can_leave = False
        self.assertFalse(self.zoom("mute"))
        self.run.assert_not_called()

    def test_ambiguity_stops_cleanup(self):
        for code, reason in [(12, "other"), (3, "app_ambiguous")]:
            self.audio.can_leave = True
            self.run.return_value = dict(exit=code, ok=False, reason=reason), None
            self.assertFalse(self.zoom("unmute"))
            self.assertFalse(self.zoom("mute"))
            self.assertFalse(self.audio.can_leave)
        self.assertEqual(self.run.call_count, 2)

    def test_refusal_log_and_new_tokens(self):
        for reason in ("not_bound", "binding_left", "preflight", "not_recognized",
                       "deadline_before_press", "private", ["private"]):
            self.run.return_value = dict(exit=21, ok=False, reason=reason, steps=["private"]), None
            with self.assertLogs("synthetics.noteling_audio") as log:
                self.assertFalse(self.zoom("unmute"))
            self.assertNotIn("private", str(log.output))
            self.assertIn("other" if "private" in reason else reason, str(log.output))
        self.assertEqual(self.run.call_count, 7)
        self.assertEqual(len({c.args[0][-1] for c in self.run.call_args_list}), 7)

    def test_refused_open_never_grants_playback_or_a_second_turn(self):
        for reason in ("ensure_busy", "not_bound", "binding_left", "preflight",
                       "not_recognized", "deadline_before_press"):
            with self.subTest(reason=reason):
                meeting = SimpleNamespace(lock=threading.Lock(), attempt=None, room="room",
                                          audio=self.audio, confirmed=True, closed=threading.Event(),
                                          speech_failed=threading.Event())
                play = Mock(return_value=True)
                self.run.reset_mock()
                refusal = dict(exit=20 if reason == "ensure_busy" else 21,
                               ok=False, pressed=False, reason=reason)
                self.run.side_effect = [(refusal, None), (success("muted", "muted"), self.binding)]
                turn = (meeting, "room", self.audio, lambda: True, play)
                with self.assertLogs("synthetics.noteling_audio"):
                    # True is a separate cleanup receipt, never a playback grant.
                    self.assertTrue(speech_turn(*turn))
                self.assertTrue(meeting.speech_failed.is_set())
                self.assertFalse(speech_turn(*turn))
                play.assert_not_called()
                calls = [c.args[0] for c in self.run.call_args_list]
                self.assertEqual([args[1] for args in calls], ["unmuted", "muted"])
                self.assertNotEqual(calls[0][-1], calls[1][-1])
