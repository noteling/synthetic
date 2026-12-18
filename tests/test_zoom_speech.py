"""Worker-owned mic: no native processes or real rooms."""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from synthetics.zoom_launch import Meeting
from synthetics.floorzoom import BoundZoom, speech_turn


class WorkerSpeechTests(unittest.TestCase):
    def setUp(self):
        self.actions = []
        self.room = SimpleNamespace(attach_done=threading.Event(), watch_wake=threading.Event(),
                                    lock=threading.Lock(), closed=threading.Event(),
                                    speech_failed=threading.Event(), room="room", attempt=None, confirmed="claim")
        self.launch = dict(before=0, after=1, own_launch=True, prompt=True, unique_new=True,
                           continuous=True, exclusive=True, session="private",
                           number="123456789", mode="verified number")

        def ensure(number, session, action, deadline):
            self.actions.append((action, self.room.lock.locked()))
            return dict(self.launch, unique=True, verified=True, state=BoundZoom.targets[action])

        self.ensure = Mock(side_effect=ensure)
        self.mic = BoundZoom.from_launch("123456789", self.launch, self.ensure)
        self.audio = self.room.audio = SimpleNamespace(speech_mic=self.mic)
        self.live = Mock(return_value=True)
        self.play = Mock(return_value=True)

    def turn(self):
        return speech_turn(self.room, "room", self.audio, self.live, self.play)

    def test_one_locked_cycle(self):
        self.play.side_effect = lambda: self.room.lock.locked()
        self.assertTrue(self.turn())
        self.assertEqual(self.actions, [("unmute", True), ("mute", True)])
        self.play.assert_called_once_with()
        self.assertFalse(self.room.speech_failed.is_set())

    def test_stale_or_unconfirmed_never_opens(self):
        for field, replacement in (("room", "other"), ("attempt", "pending"),
                                   ("audio", None), ("audio", SimpleNamespace(speech_mic=self.mic))):
            previous = getattr(self.room, field)
            setattr(self.room, field, replacement)
            self.assertFalse(self.turn())
            setattr(self.room, field, previous)
        self.live.return_value = False
        self.assertFalse(self.turn())
        self.live.return_value = True
        self.room.closed.set()
        self.assertFalse(self.turn())
        self.assertFalse(self.room.speech_failed.is_set())
        self.ensure.assert_not_called()

    def test_lost_lease_after_unmute_suppresses_play_and_remutes(self):
        self.live.side_effect = [True, False]
        self.assertTrue(self.turn())  # mute receipt only
        self.play.assert_not_called()
        self.assertEqual(self.actions, [("unmute", True), ("mute", True)])
        self.assertTrue(self.room.speech_failed.is_set())

    def test_disconnect_remutes_and_stops(self):
        self.play.side_effect = BrokenPipeError
        self.assertTrue(self.turn())
        self.assertTrue(self.room.speech_failed.is_set())
        self.assertFalse(self.turn())
        self.assertEqual(self.actions, [("unmute", True), ("mute", True)])

    def test_failed_mute_signals_watcher_never_leaves(self):
        self.ensure.side_effect = [dict(self.launch, unique=True, verified=True, state="Mute"), TimeoutError]
        self.assertFalse(self.turn())
        self.assertTrue(self.room.speech_failed.is_set())
        self.assertEqual([c.args[2] for c in self.ensure.call_args_list], ["unmute", "mute"])

    def test_missing_confirmation_never_opens(self):
        self.room.confirmed = None
        self.assertFalse(self.turn())
        self.ensure.assert_not_called()

    def test_first_turn_can_arrive_just_before_watcher_confirmation(self):
        self.room.attempt, self.room.confirmed = "pending", None

        def settle(timeout):
            self.assertFalse(self.room.lock.locked())
            with self.room.lock:
                self.room.confirmed, self.room.attempt = self.room.attempt, None
            return True

        # Schedule the watcher exactly at the unlocked wait, independent
        # of host load. Don't patch the global clock used by threading.
        with patch("synthetics.floorzoom.time") as clock, patch.object(
                self.room.attach_done, "wait", side_effect=settle) as wait:
            clock.monotonic.side_effect = [1.] * 50 + [2.]
            self.assertTrue(self.turn())
            wait.assert_called_once()
            self.assertAlmostEqual(wait.call_args.args[0], .2)
        self.assertEqual(self.actions, [("unmute", True), ("mute", True)])

    def test_pending_turn_wakes_its_own_monitor_without_a_poll_tick(self):
        other = Meeting()
        self.room = Meeting()
        self.room.room, self.room.audio = "room", self.audio
        self.room.home, self.room.attempt = "fixture", "claim"
        with patch("synthetics.store.Store") as factory, patch("synthetics.floorzoom.time") as clock:
            clock.monotonic.side_effect = [1.] * 50 + [2.]
            store = factory.return_value.__enter__.return_value
            store.meeting_pending.return_value = None
            store.worker_hold.return_value = dict(meeting="room", yield_run="run",
                                                  channel="stand", ready_run="floor")
            store.confirm_join.return_value = ("dispatched", "floor")

            waiting = threading.Event()
            wait = self.room.watch_wake.wait

            def tick(seconds):
                # Suppress the ordinary poll. A wake is the only path
                # to a tick; the test timeout instead shuts down.
                waiting.set()
                if not wait(2):
                    self.room.closed.set()

            with patch.object(self.room.watch_wake, "wait", side_effect=tick):
                watcher = threading.Thread(target=self.room._watch, daemon=True,
                                           args=("room", "run", float("inf")))
                watcher.start()
                try:
                    self.assertTrue(waiting.wait(1))
                    self.assertTrue(self.turn())
                    self.assertFalse(other.watch_wake.is_set())
                finally:
                    self.room.closed.set()
                    self.room.watch_wake.set()
                    watcher.join(3)
                self.assertFalse(watcher.is_alive())
            self.assertTrue(self.room.attach_done.is_set())
            store.confirm_join.assert_called_once_with("claim", "room", "run")
        self.assertEqual(self.actions, [("unmute", True), ("mute", True)])

    def test_confirmation_after_contention_budget_never_opens(self):
        self.room.attempt, self.room.confirmed = "pending", None

        def late(timeout):
            self.room.confirmed, self.room.attempt = self.room.attempt, None
            return True

        with patch("synthetics.floorzoom.time") as clock, patch.object(
                self.room.attach_done, "wait", side_effect=late) as wait:
            clock.monotonic.side_effect = [1., 1., 1., 1.201]
            self.assertFalse(self.turn())
            wait.assert_called_once()
            self.assertAlmostEqual(wait.call_args.args[0], .2)
        self.ensure.assert_not_called()
