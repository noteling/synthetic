"""Calendar's worker checks the local Floor lease, not just a Stand reply."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics.store import Store


class SessionProof(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = s = self.enter_store(Path(temp.name) / "employee")
        self.other = self.enter_store(Path(temp.name) / "other")
        s.meeting_begin("room", "stand")
        self.hold = s.meeting_attach("room")
        self.run = s.meeting_run_begin("room", self.hold["token"])["id"]

    def enter_store(self, home):
        store = Store(home)
        self.addCleanup(store.close)
        store.initialize("Employee", "test")
        return store

    def test_exact_home_meeting_and_run(self):
        check = self.store.stand_session_matches
        self.assertTrue(check("room", self.run))
        self.assertFalse(self.other.stand_session_matches("room", self.run))
        self.assertFalse(check("another", self.run))
        self.assertFalse(check("room", self.run[:16]))
        self.assertFalse(check("room", None))
        self.store.run_finish(self.run, "ended")
        self.assertFalse(check("room", self.run))

    def test_renewal_preserves_binding_expiry_revokes_it(self):
        self.store.meeting_renew(self.hold["token"])
        self.assertTrue(self.store.stand_session_matches("room", self.run))
        with mock.patch("synthetics.store.timestamp", return_value="9999-01-01T00:00:00Z"):
            self.assertFalse(self.store.stand_session_matches("room", self.run))

    def test_lost_hold_even_before_run_finishes(self):
        self.store.meeting_end("room", self.hold["token"])
        self.assertFalse(self.store.stand_session_matches("room", self.run))

    def test_pending_and_reused_meeting_id_do_not_match_old_run(self):
        s = self.store
        s.meeting_end("room", self.hold["token"])
        s.meeting_begin("room", "stand")
        self.assertFalse(s.stand_session_matches("room", self.run))
        s.run_finish(self.run, "ended")
        hold = s.meeting_attach("room")
        self.assertFalse(s.stand_session_matches("room", None))
        second = s.meeting_run_begin("room", hold["token"])["id"]
        self.assertFalse(s.stand_session_matches("room", self.run))
        self.assertTrue(s.stand_session_matches("room", second))

    def test_not_a_stand_channel(self):
        s = self.other
        s.meeting_begin("room", "other")
        hold = s.meeting_attach("room")
        run = s.meeting_run_begin("room", hold["token"])
        self.assertFalse(s.stand_session_matches("room", run["id"]))
