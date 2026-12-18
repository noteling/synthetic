"""Offline managed entry → Stand control → Floor pipes → worker speech socket."""
import json
import os
from pathlib import Path
import queue
import socket
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from synthetics import floor, floorsay, saybridge, stand_transport, zoom_launch as zoom, zoom_link
from synthetics.noteling_audio import _Audio
from synthetics.store import Store
from tests import test_mtg_f2_attach as fixture
from tests.humans_fixture import write_host_humans
from tests.test_noteling_mic import BASE, NUMBER, success


class Managed(unittest.TestCase):
    def setUp(self):
        fixture.AttachMeetingTest.setUp(self)
        write_host_humans(self.home)
        with Store(self.home) as db:
            self.target = db.run_begin(executor="claude")["id"]
        self.audio = _Audio(NUMBER, "/fixture")
        self.audio.baseline = BASE
        self.entry = success("not_joined", "muted", audio_state="joined")
        self.trace = []
        self.audio._call = Mock(side_effect=self.helper)
        self.binding = dict(number=NUMBER, session=BASE, mode="verified number",
                            continuous=True, exclusive=True, unique=True)
        self.observe = Mock(return_value=dict(self.binding, before=0, after=1,
                            own_launch=True, prompt=True, unique_new=True))
        self.fail_mute = False
        for name, value in [("launch_zoom", "dispatched"), ("audio_session", self.audio)]:
            p = patch.object(zoom, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def helper(self, op, **kwargs):
        if op == "audio":
            return dict(pressed=False, audio_state="not_joined")
        if op == "audio_joined":
            self.trace.append("entry")
            return self.entry
        if op == "left":
            self.trace.append("leave")
            return dict(pressed=True, state_after="left")
        raise TimeoutError("private")

    def native(self, args, digits, deadline):
        target = args[1]
        self.trace.append(target)
        if target == "unmuted":
            return success(), self.binding
        return success("unmuted", "muted"), dict(self.binding, continuous=not self.fail_mute)

    def join(self, meeting):
        return zoom.guarded_join(self.home, self.target, "ab" * 16, "2026-12-17T15:00:00Z",
                                 NUMBER, None, meeting=meeting)

    def arm(self, audio):
        self.assertIs(audio, self.audio)
        zoom.launch_zoom.assert_not_called()
        return self.observe

    def test_no_silent_dispatch(self):
        for observer, run in ((None, None), (self.arm, None), (None, self.native),
                              (lambda audio: None, self.native), (Mock(side_effect=OSError), self.native)):
            with self.subTest(observer=observer, run=run):
                worker = zoom.Meeting(Mock(), speech_observer=observer, mic_run=run)
                with patch.object(worker, "_attend", return_value=False):
                    self.assertEqual(self.join(worker), "refused")
                zoom.launch_zoom.assert_not_called()
                worker.send.assert_not_called()
        with Store(self.home) as db:
            self.assertEqual(db._all("join_attempts"), [])

    def test_worker_checks_scope_again_at_join(self):
        with Store(self.home) as db, patch.object(stand_transport.sys, "platform", "darwin"), \
                patch.object(stand_transport, "_WINDOWS", (self.home / "cg", "a" * 64)), \
                patch.object(stand_transport, "_RUNNER", (self.home.resolve(), db.identity()["id"])):
            with patch.object(zoom, "audio_pinned", return_value=True):
                worker = stand_transport.worker(db)
            self.assertTrue(callable(worker.send))
            with patch.object(Store, "identity", return_value={"id": "other"}):
                self.assertEqual(self.join(worker), "refused")
                zoom.audio_session.assert_not_called()
            with patch.object(zoom, "audio_pinned", return_value=True), \
                    patch.object(zoom, "pinned_binary", return_value=False) as pin:
                self.assertEqual(self.join(worker), "refused")
                pin.assert_called_once_with(*stand_transport._WINDOWS)
            zoom.launch_zoom.assert_not_called()

    def test_default_off(self):
        with Store(self.home) as db, patch.object(zoom_link, "listen") as listen:
            self.assertIsNone(stand_transport._RUNNER)
            worker = stand_transport.worker(db)
            self.assertEqual(self.join(worker), "refused")
            listen.assert_not_called()
            zoom.launch_zoom.assert_not_called()

    def rejected(self):
        worker = zoom.Meeting(Mock(), speech_observer=self.arm, mic_run=self.native)
        with patch.object(zoom_link, "listen") as listen, self.assertLogs(zoom.__name__, "WARNING") as log:
            self.assertEqual(self.join(worker), "uncertain")
            listen.assert_not_called()
        self.assertNotIn("private", str(log.output))
        self.assertNotIn("attend", str(worker.send.mock_calls))
        return str(log.output)

    def test_unknown_entry(self):
        self.entry = {}
        self.assertIn("entry_unverified", self.rejected())
        self.observe.assert_not_called()

    def test_mute_raises(self):
        self.entry["state_after"] = "unmuted"
        self.assertIn("entry_unverified", self.rejected())
        self.observe.assert_not_called()

    def test_unverified_mute(self):
        self.entry["pressed"] = False
        self.assertIn("entry_unverified", self.rejected())
        self.observe.assert_not_called()

    def test_attend_refused_closes_listener(self):
        worker = zoom.Meeting(Mock(return_value=False), speech_observer=self.arm, mic_run=self.native)
        self.assertEqual(self.join(worker), "uncertain")
        worker.listener.join(3)
        self.assertFalse(worker.listener.is_alive())
        self.assertFalse(zoom_link._directory(self.home, worker.room).exists())
        self.assertEqual(self.trace, ["entry", "leave"])

    def test_stale_launch(self):
        self.observe.return_value["continuous"] = False
        self.assertIn("binding_failed", self.rejected())

    def test_played(self):
        self.exchange("played")

    def test_cut(self):
        self.exchange("cut")

    def test_refused(self):
        self.exchange("refused")

    def test_failed(self):
        self.exchange("failed")

    def test_timeout(self):
        self.exchange("timeout")

    def test_no_mute_receipt(self):
        self.fail_mute = True
        self.exchange("played")

    def test_no_accepts(self):
        with self.assertLogs(floor.__name__, "WARNING") as log:
            self.exchange(None)
        self.assertIn("say_not_advertised", str(log.output))

    def test_public_worker_exchange(self):
        self.public_exchange("played")

    def test_end_during_say(self):
        self.public_exchange("cancelled")

    def public_exchange(self, outcome):
        from synthetics import zoom_observer
        identity = dict(pid=4, pid_started=567, window_id=10)
        # _call is stubbed; supply the initial read and joined identities.
        self.audio.entry_ids = [identity, identity]

        def native(argv, **kwargs):
            self.assertEqual(argv[0], "/fixture")
            report, _ = self.native(argv[1:], kwargs["input"], None)
            return Mock(returncode=0, stdout=json.dumps(dict(report, **identity)))

        with Store(self.home) as db, patch.object(stand_transport.sys, "platform", "darwin"), \
                patch.object(stand_transport, "_WINDOWS", (self.home / "cg", "a" * 64)), \
                patch.object(stand_transport, "_RUNNER", (self.home.resolve(), db.identity()["id"])), \
                patch.object(zoom, "audio_pinned", return_value=True), \
                patch.object(zoom_observer, "subprocess") as child, \
                patch.object(zoom_observer, "snapshot", side_effect=[[4, 567, 8]] +
                             [[4, 567, 8, 10]] * 5) as windows:
            child.run.side_effect = native
            self.exchange(outcome, db)
            self.assertEqual(windows.call_count, 6)
            self.assertEqual(child.run.call_count, 2)

    def exchange(self, outcome, db=None):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        if db is not None:
            with patch.object(Path, "home", return_value=root):
                worker = stand_transport.worker(db)
            root = root / ".stand-ipc"
            root.mkdir(mode=0o700)
        control = socket.socket(socket.AF_UNIX)
        self.addCleanup(control.close)
        path = str(root / "control.sock")
        control.bind(path)
        os.chmod(path, 0o600)
        control.listen(2)
        control.settimeout(6)
        sender = stand_transport.Sender(root, str(self.home.resolve()))
        confirmed = threading.Event()

        def observe_room(audio):
            confirmed.set()
            return False

        if db is None:
            worker = zoom.Meeting(sender, speech_observer=self.arm, mic_run=self.native)
        worker.room_ended = observe_room
        self.addCleanup(worker.shutdown)
        actions = []
        room = queue.Queue()

        def stand():
            for _ in range(2):
                peer, _ = control.accept()
                with peer:
                    peer.settimeout(2)
                    with peer.makefile("r") as stream:
                        command = json.load(stream)
                    actions.append(command["action"])
                    peer.sendall(b"accepted\n")
                    room.put(command["meeting"])

        def start(fn):
            thread = threading.Thread(target=fn, daemon=True)
            thread.start()
            return thread

        server = start(stand)
        joined = []
        joining = start(lambda: joined.append(self.join(worker)))
        name = room.get(timeout=5)
        endpoint = zoom_link._directory(self.home, name)
        self.assertEqual(endpoint.stat().st_mode & 0o777, 0o700)
        self.assertTrue((endpoint / "s").is_socket())
        self.assertTrue(self.audio.entry_muted)
        if db is None:
            self.observe.assert_called_once_with(self.audio)
        # Stand advertises on the attach input, NOT the attend control frame.
        stand_in, floor_in = socket.socketpair()
        self.addCleanup(stand_in.close)
        self.addCleanup(floor_in.close)
        r, w = os.pipe()
        frames = queue.Queue()
        rc = []

        def send(**data):
            stand_in.sendall((json.dumps(dict(v=1, **data)) + "\n").encode())

        def attach():
            with floor_in.makefile("r") as stdin, os.fdopen(w, "w") as stdout:
                rc.append(floor.attach(self.home, self.key_file, stdin=stdin, stdout=stdout,
                                       session_factory=fixture.FakeSession, cap_seconds=12))

        def drain():
            with os.fdopen(r) as reader:
                for line in reader:
                    frames.put(json.loads(line))

        reader = start(drain)
        session = start(attach)
        send(type="begin", meeting=name, goal="status", **({"accepts": ["say"]} if outcome else {}))
        self.assertEqual(frames.get(timeout=4)["type"], "waiting")
        joining.join(4)
        self.assertEqual(joined, ["dispatched"])
        with Store(self.home) as db:
            db.run_finish(self.target, "yield")
        self.assertEqual(frames.get(timeout=5)["type"], "ready")
        # ready is flushed BEFORE the hold is marked and the watcher
        # confirms dispatch. Model an ordinary lookup after confirmation.
        self.assertTrue(confirmed.wait(4))
        bridge = getattr(fixture.FakeSession.instances[-1], "speech", None)
        if outcome:
            self.assertIsNotNone(bridge)
            result = []
            ticket = bridge.issue()
            wait = bridge.lane._closed.wait

            def settle(seconds):
                self.trace.append(("settle", seconds))
                return wait(seconds)

            bridge.lane._closed.wait = settle
            with patch.object(floorsay, "timeout", return_value=1):
                client = start(lambda: result.append(saybridge.request(bridge.path, ticket, "hello")))
                frame = frames.get(timeout=4)
                self.assertEqual(frame["type"], "say")
                self.assertEqual(self.trace, ["entry", "unmuted"])
                if outcome == "cancelled":
                    send(type="end")
                elif outcome != "timeout":
                    extra = dict(played_s=.2) if outcome == "played" else dict(reason="fixture")
                    if outcome == "cut":
                        extra["cut_at"] = .1
                    send(type="say_done", id=frame["id"], outcome=outcome, **extra)
                client.join(5)
            expected = (dict(outcome="cleanup_failed", playback="played", mic="unknown")
                        if self.fail_mute else dict(outcome=outcome, mic="muted"))
            self.assertEqual(result, [expected])
            self.assertIsNone(bridge.ticket)
            if not self.fail_mute and outcome not in ("timeout", "cancelled"):
                self.assertTrue(bridge.issue())  # unused grant must be revoked on End
        else:
            self.assertIsNone(bridge)
        if self.fail_mute or outcome == "timeout":
            self.assertEqual(room.get(timeout=4), name)  # watcher must initiate cleanup
        if outcome != "cancelled":
            send(type="end")
        stand_in.shutdown(socket.SHUT_WR)
        session.join(5)
        reader.join(2)
        server.join(3)
        worker.watcher.join(3)
        worker.listener.join(3)
        self.assertEqual(rc, [2 if self.fail_mute else 0])
        self.assertEqual(actions, ["attend", "end"])
        settle_trace = [("settle", .6)] if outcome == "played" else []
        turn = ["unmuted"] + settle_trace + ["muted"] if outcome else []
        self.assertEqual(self.trace, ["entry"] + turn + ["leave"])
        self.assertFalse(endpoint.exists())
        with Store(self.home) as db:
            audit = json.dumps(db.audit_list())
        self.assertIn("floor.say" if outcome else "say_not_advertised", audit)
        if self.fail_mute:
            self.assertIn("cleanup_failed", audit)
        if bridge:
            self.assertIsNone(bridge.ticket)
            self.assertFalse(Path(bridge.path).exists())
