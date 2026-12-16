import threading
import unittest
from unittest.mock import Mock

from synthetics.floorzoom import BoundZoom
from synthetics.floorsay import Speech


class BoundTests(unittest.TestCase):
    def setUp(self):
        self.reply = dict(number="123456789", session="private", state="Mute", verified=True)
        self.reply.update(mode="verified number", unique=True, continuous=True, exclusive=True)
        self.launch = dict(before=0, after=1, own_launch=True, prompt=True, unique_new=True,
                           continuous=True, exclusive=True, session="private",
                           number="123456789", mode="verified number")
        self.ensure = Mock(return_value=self.reply)
        self.zoom = BoundZoom.from_launch("123456789", self.launch, self.ensure)

    def test_exact_readback(self):
        for action, state in (("unmute", "Mute"), ("mute", "Unmute"), ("leave", "left")):
            self.reply.update(state=state)
            self.assertTrue(self.zoom(action))
            args = self.ensure.call_args.args
            self.assertEqual(args[:3], ("123456789", "private", action))
            self.assertGreater(args[3], 0)
        self.assertFalse(self.zoom("unmute"))
        self.assertEqual(self.ensure.call_count, 3)
        self.assertNotIn("private", repr(self.zoom))

    def test_no_generic_actions_or_invalid_binding(self):
        for number, token in (("", "private"), ("123456789", " "), (123456789, "private")):
            with self.assertRaises(ValueError):
                BoundZoom.from_launch(number, dict(self.launch, session=token), self.ensure)
        with self.assertRaises(ValueError):
            BoundZoom("123456789", "private", self.ensure)
        self.assertFalse(self.zoom("press"))
        self.ensure.assert_not_called()

    def test_reject_press_or_wrong_binding(self):
        for change in (dict(session="other"), dict(number="123456788"), dict(state="Unmute"),
                       dict(state=""), dict(verified=1), dict(verified=False, pressed=True)):
            zoom = BoundZoom.from_launch("123456789", self.launch, Mock(return_value=dict(self.reply, **change)))
            self.assertFalse(zoom("unmute"))
        self.assertFalse(self.zoom("leave"))

    def test_stalled_unmute_attempts_cleanup_never_speaks(self):
        release = threading.Event()
        calls = []

        def ensure(number, token, action, deadline):
            calls.append(action)
            if action == "unmute":
                release.wait(2)
                return self.reply
            if action == "mute":
                raise TimeoutError
            return dict(self.reply, state="left")

        zoom = BoundZoom.from_launch("123456789", self.launch, ensure)
        zoom.budget = .1
        send = Mock()
        try:
            self.assertEqual(Speech("fixture", zoom, send).say("Hello"),
                             dict(outcome="unverified", mic="left"))
            self.assertEqual(calls, ["unmute", "mute", "leave"])
            send.assert_not_called()
        finally:
            release.set()

class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.launch = dict(before=0, after=1, own_launch=True, prompt=True,
                           exclusive=True, continuous=True, unique_new=True,
                           session="pid-window-generation", number=None, mode="token-only")
        self.reply = dict(session=self.launch["session"], number=None, mode="token-only",
                          verified=True, continuous=True, exclusive=True, unique=True, state="Mute")
        self.ensure = Mock(return_value=self.reply)

    def bind(self, **changes):
        return BoundZoom.from_launch("123456789", dict(self.launch, **changes), self.ensure)

    def test_no_open_only_or_ambiguous_binding(self):
        for key in self.launch:
            data = self.launch.copy()
            del data[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                BoundZoom.from_launch("123456789", data, self.ensure)
        for key, value in dict(before=1, after=2, own_launch=False, prompt=False, exclusive=1,
                               continuous=False, unique_new=False, session="", number="123456788",
                               mode="verified number").items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.bind(**{key: value})
        with self.assertRaises(ValueError):
            self.bind(before=False, after=True)
        self.ensure.assert_not_called()

    def test_token_requires_positive_continuity_and_explicit_unreadable(self):
        zoom = self.bind()
        self.assertEqual(zoom.mode, "token-only")
        self.assertTrue(zoom("unmute"))
        for key in self.reply:
            data = self.reply.copy()
            del data[key]
            self.ensure.return_value = data
            with self.subTest(key=key):
                self.assertFalse(self.bind()("unmute"))
        for key, value in dict(unique=False, exclusive=1, continuous=False, session="other",
                               number="123456788", mode="verified number").items():
            self.ensure.return_value = dict(self.reply, **{key: value})
            with self.subTest(key=key):
                self.assertFalse(self.bind()("unmute"))

    def test_verified_number_never_downgrades(self):
        launch = dict(mode="verified number", number="123456789")
        with self.assertRaises(ValueError):
            self.bind(mode="verified number", number="123456788")
        zoom = self.bind(**launch)
        self.assertEqual(zoom.mode, "verified number")
        self.reply.update(launch)
        self.assertTrue(zoom("unmute"))
        self.reply.update(number=None, state="Unmute", mode="token-only")
        self.assertFalse(zoom("mute"))
        self.reply.update(state="left")
        self.assertFalse(zoom("leave"))

    def test_unknown_leave_fails_cleanup(self):
        self.reply.update(state="unknown")
        send = Mock()
        result = Speech("fixture", self.bind(), send).say("Hello")
        self.assertEqual(result["mic"], "unknown")
        self.assertEqual([c.args[2] for c in self.ensure.call_args_list], ["unmute", "mute", "leave"])
        send.assert_not_called()
