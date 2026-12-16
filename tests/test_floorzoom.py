import threading
import unittest
from unittest.mock import Mock

from synthetics.floorzoom import BoundZoom
from synthetics.floorsay import Speech


class BoundTests(unittest.TestCase):
    def setUp(self):
        self.reply = dict(number="123456789", session="private", state="Mute", verified=True)
        self.ensure = Mock(return_value=self.reply)
        self.zoom = BoundZoom("123456789", "private", self.ensure)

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
                BoundZoom(number, token, self.ensure)
        self.assertFalse(self.zoom("press"))
        self.ensure.assert_not_called()

    def test_reject_press_or_wrong_binding(self):
        for change in (dict(session="other"), dict(number="123456788"), dict(state="Unmute"),
                       dict(state=""), dict(verified=1), dict(verified=False, pressed=True)):
            zoom = BoundZoom("123456789", "private", Mock(return_value=dict(self.reply, **change)))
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

        zoom = BoundZoom("123456789", "private", ensure)
        zoom.budget = .1
        send = Mock()
        try:
            self.assertEqual(Speech("fixture", zoom, send).say("Hello"),
                             dict(outcome="unverified", mic="left"))
            self.assertEqual(calls, ["unmute", "mute", "leave"])
            send.assert_not_called()
        finally:
            release.set()
