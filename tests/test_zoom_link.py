"""Offline worker/attach protocol, including disconnect at open mic."""
import socket
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from synthetics import zoom_link
from synthetics.floorzoom import BoundZoom


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.actions = []
        launch = dict(before=0, after=1, own_launch=True, prompt=True, unique_new=True,
                      continuous=True, exclusive=True, session="private",
                      number="123456789", mode="verified number")

        def ensure(number, session, action, deadline):
            self.actions.append(action)
            return dict(launch, unique=True, verified=True, state=BoundZoom.targets[action])

        mic = BoundZoom.from_launch("123456789", launch, ensure)
        self.audio = SimpleNamespace(speech_mic=mic)
        self.room = SimpleNamespace(lock=threading.Lock(), closed=threading.Event(),
                                    speech_failed=threading.Event(), room="room",
                                    attempt=None, confirmed="claim", audio=self.audio)
        self.hold = dict(token="secret", floor_run="floor", yield_run="yield", ready_run="floor")
        self.store = Mock()
        self.store.speech_hold.side_effect = lambda *a: dict(self.hold)
        self.left, self.right = socket.socketpair()
        self.errors = []
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)

    def serve(self):
        with self.left:
            try:
                zoom_link.serve(self.left, self.store, self.room, "room", self.audio, "yield")
            except (OSError, ValueError):
                pass
            except Exception as exc:
                self.errors.append(exc)

    def stop(self):
        self.right.close()
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.errors, [])

    def connect(self, token="secret"):
        return zoom_link.Remote(self.right, "room", "yield", "floor", token)

    def test_repeat_requires_fresh_lease(self):
        mic = self.connect()
        self.assertEqual(mic.mode, "verified number")
        for _ in range(2):
            self.assertTrue(mic("unmute"))
            self.assertTrue(mic("mute"))
        self.hold["ready_run"] = "other"
        self.assertFalse(mic("unmute"))
        self.assertEqual(self.actions, ["unmute", "mute"] * 2)

    def test_handshake_before_ready_not_permission(self):
        del self.hold["ready_run"]
        mic = self.connect()
        self.assertFalse(mic("unmute"))
        self.assertEqual(self.actions, [])

    def test_wrong_token(self):
        with self.assertRaises((OSError, ValueError)):
            self.connect("wrong")
        self.assertEqual(self.actions, [])

    def test_disconnect(self):
        mic = self.connect()
        self.assertTrue(mic("unmute"))
        self.right.close()
        self.assertTrue(self.room.speech_failed.wait(2))
        self.assertEqual(self.actions, ["unmute", "mute"])
        self.assertFalse(mic("leave"))

    def test_disconnected_during_lease_check(self):
        mic = self.connect()

        def check(*args):
            self.right.close()
            return self.hold

        self.store.speech_hold.side_effect = check
        mic.stream.send(b"S")
        self.thread.join(2)
        self.assertEqual(self.actions, [])

    def test_stale_request_after_lease_check(self):
        from unittest.mock import patch
        mic = self.connect()
        with patch("synthetics.zoom_link.time.time_ns", return_value=100) as clock:
            def check(*args):
                clock.return_value += 2_000_000_000
                return self.hold

            self.store.speech_hold.side_effect = check
            self.assertFalse(mic("unmute"))
        self.assertEqual(self.actions, [])

    def test_stale_grant_cannot_write(self):
        from unittest.mock import patch
        from synthetics.floorsay import Speech
        mic = self.connect()
        written = []

        def send(obj):
            with patch("synthetics.zoom_link.time.time_ns", return_value=1):
                lane.write_pending(obj["id"], lambda: written.append(obj))
            raise OSError

        lane = Speech("room", mic, send)
        self.assertEqual(lane.say("x " * 101), {"outcome": "invalid"})
        self.assertEqual(self.actions, [])
        self.assertEqual(lane.say("hello"), dict(outcome="write_failed", mic="muted"))
        self.assertEqual(written, [])
        self.assertTrue(self.room.speech_failed.is_set())

    def test_busy_before_unmute(self):
        import sqlite3
        mic = self.connect()
        self.store.speech_hold.side_effect = sqlite3.OperationalError("busy")
        self.assertFalse(mic("unmute"))
        self.assertEqual(self.actions, [])

    def test_lost_lease_interrupts_open_mic(self):
        mic = self.connect()
        self.assertTrue(mic("unmute"))
        self.hold["ready_run"] = "other"
        self.assertTrue(self.room.speech_failed.wait(2))
        self.assertEqual(self.actions, ["unmute", "mute"])

    def test_short_monitor_read_does_not_destroy_speech_lane(self):
        mic = self.connect()
        lock = self.room.lock
        lock.acquire()
        self.room.lock = Mock(wraps=lock)

        def contend(*args, **kwargs):
            threading.Timer(.02, lock.release).start()
            return lock.acquire(*args, **kwargs)

        self.room.lock.acquire.side_effect = contend
        self.assertTrue(mic("unmute"))
        self.assertTrue(mic("mute"))
        self.assertEqual(self.actions, ["unmute", "mute"])

    def test_separate_attach_process(self):
        # Python 3.9 on macOS has a process-relative monotonic_ns origin.
        import subprocess
        import sys
        child = """
import socket, sys
from synthetics.zoom_link import Remote
with socket.socket(fileno=int(sys.argv[1])) as peer:
    mic = Remote(peer, "room", "yield", "floor", "secret")
    if not (mic("unmute") and mic.can_write() and mic("mute")):
        sys.exit(1)
"""
        fd = self.right.fileno()
        subprocess.run([sys.executable, "-B", "-c", child, str(fd)],
                       pass_fds=(fd,), timeout=10, check=True)
        self.assertEqual(self.actions, ["unmute", "mute"])


class Diagnostics(unittest.TestCase):
    def test_collision_keeps_existing_path_private(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        room = SimpleNamespace(home="private", room="private", audio=None)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(zoom_link, "_directory", return_value=Path(tmp)):
                with self.assertLogs(zoom_link.__name__) as logs, self.assertRaises(FileExistsError):
                    zoom_link.listen(room, "private")
            self.assertTrue(Path(tmp).is_dir())
            self.assertEqual([r.getMessage() for r in logs.records],
                             ["speech worker: endpoint_exists"])

    def test_floor_connection_error_private(self):
        from unittest.mock import patch
        with patch.object(socket.socket, "connect", side_effect=OSError("private")):
            with self.assertLogs(zoom_link.__name__) as logs:
                self.assertIsNone(zoom_link.connect(".", "private",
                                  dict(channel="stand", yield_run="private"), "private"))
        self.assertEqual([r.getMessage() for r in logs.records], ["speech floor: connect_io"])

    def test_missing_or_stale_listener(self):
        from unittest.mock import patch
        for error in (FileNotFoundError, ConnectionRefusedError):
            with self.subTest(error=error), patch.object(
                    socket.socket, "connect", side_effect=error("private")):
                with self.assertLogs(zoom_link.__name__) as logs:
                    self.assertIsNone(zoom_link.connect(".", "private",
                                      dict(channel="stand", yield_run="private"), "private"))
                self.assertEqual([r.getMessage() for r in logs.records],
                                 ["speech floor: connect_no_listener"])

    def test_worker_disconnect_during_handshake(self):
        from unittest.mock import patch
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            room = SimpleNamespace(home=tmp, room="private", audio=object(), closed=threading.Event())
            with patch("synthetics.store.Store"), self.assertLogs(zoom_link.__name__) as logs:
                thread = zoom_link.listen(room, "private")
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(str(zoom_link._directory(tmp, room.room) / "s"))
                thread.join(3)
                self.assertFalse(thread.is_alive())
            self.assertEqual([r.getMessage() for r in logs.records], ["speech worker: peer_closed"])
