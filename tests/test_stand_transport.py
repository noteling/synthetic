import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from synthetics import stand_transport as ipc


class Transport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.path = self.directory / "control.sock"
        self.request = dict(action="attend", home="/test/é",
                            meeting="stand-aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(self.listener.close)
        self.listener.bind(str(self.path))
        self.path.chmod(0o600)
        self.listener.listen()
        self.listener.settimeout(2)

    def test_off(self):
        with patch.object(Path, "home", side_effect=AssertionError):
            self.assertIsNone(ipc.worker(Mock()).send)

    def test_controller_wiring(self):
        from synthetics.browser_session import BrowserSessions
        with patch.object(ipc, "_RUNNER", (self.directory, "runner")), patch.object(ipc.sys, "platform", "darwin"), \
                patch.object(Path, "home", return_value=self.directory), \
                patch("synthetics.capture.humans", return_value={}), patch("synthetics.sqlro.connect_ro"):
            store = Mock(home=self.directory)
            store.identity.return_value = {"id": "other"}
            self.assertIsNone(BrowserSessions(store, None).meeting.send)
            store.identity.return_value = {"id": "runner"}
            store.home = self.directory / "copy"
            self.assertIsNone(BrowserSessions(store, None).meeting.send)
            store.home = self.directory
            with patch.object(ipc, "_WINDOWS", None):
                self.assertIsNone(BrowserSessions(store, None).meeting.send)
            with patch.object(ipc, "_WINDOWS", (self.directory / "cg", "a" * 64)):
                alias = self.directory / "alias"
                alias.symlink_to(self.directory)
                with patch.object(ipc, "_RUNNER", (alias, "runner")):
                    store.home = alias
                    self.assertIsNone(BrowserSessions(store, None).meeting.send)
                store.home = self.directory
                worker = BrowserSessions(store, None).meeting
                self.assertIs(worker.speech_observer.__self__, worker.mic_run.__self__)
                sender = worker.send
            self.assertEqual(sender.home, str(store.home))
            self.assertEqual(sender.directory, self.directory / ".stand-ipc")

    def test_refuse_before_connect(self):
        with patch.object(socket, "socket", side_effect=AssertionError):
            send = ipc.Sender(self.directory, self.request["home"])
            for action in ("attend", "end"):
                self.assertFalse(send(dict(self.request, action=action, home="/other")))
            for malformed in (None, [], 3, "attend"):
                self.assertFalse(send(malformed))
            self.assertFalse(send(dict(self.request, meeting="x" * 4096)))
            self.assertFalse(send(dict(self.request, extra="x")))
            self.path.chmod(0o660)
            self.assertFalse(send(self.request))
            self.path.chmod(0o600)
            self.directory.chmod(0o750)
            self.assertFalse(send(self.request))

    def exchange(self, chunks, expected, stall=False):
        received = []
        release = threading.Event()

        def serve():
            with self.listener.accept()[0] as peer:
                peer.settimeout(2)
                with peer.makefile("rb") as stream:
                    received.append(json.loads(stream.read()))
                for chunk in chunks:
                    peer.sendall(chunk)
                if stall:
                    release.wait(2)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with patch.object(ipc, "_TIMEOUT", .2 if stall else 1):
                send = ipc.Sender(self.directory, self.request["home"])
                self.assertIs(send(self.request), expected)
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(received, [self.request])

    def test_protocol(self):
        self.exchange([b"acc", b"epted\n"], True)
        self.request["action"] = "end"
        self.exchange([b"accepted\n"], True)
        for reply in (b"busy\n", b"accepted", b"accepted\nx", b""):
            self.exchange([reply], False)
        self.exchange([b"accepted\n"], False, stall=True)
