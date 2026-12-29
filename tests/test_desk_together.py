"""Desk asks every employee at once. One slow home costs its own time, not everyone's."""
import hashlib
import json
import subprocess
import sqlite3
import sys
import threading
import time
import unittest
from unittest.mock import patch

from synthetics import answer_desk as desk
from tests import test_enrolled_http as fixture  # the module: an imported test class runs again here


class Together(fixture.EnrolledHTTP):
    # Only the shared fixture is wanted here, not its tests again.
    for _name in [n for n in dir(fixture.EnrolledHTTP) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def meeting(self, action):
        """Each read waits until all of them have started: in turn, the first would wait alone."""
        real, barrier = desk.ChatBinding.call, threading.Barrier(len(self.members))

        def call(binding, key, name, *args, **kwargs):
            if name == action:
                try:
                    barrier.wait(5)
                except threading.BrokenBarrierError:
                    raise desk.Refused(503, "read in turn")
            return real(binding, key, name, *args, **kwargs)
        return patch.object(desk.ChatBinding, "call", call)

    def test_people(self):
        before = self.api(self.index)
        with self.meeting("history"):
            self.assertEqual(self.api(self.index), before)
        self.assertEqual({r["id"] for r in before["rows"]}, {m["employee"] for m in self.members})

    def test_inbox(self):
        self.grant()
        before = self.api("/api/v1/inbox")
        with self.meeting("questions"):
            data = self.api("/api/v1/inbox")
        for key in ("needs_you", "you_could", "questions_incomplete"):
            self.assertEqual(data[key], before[key])
        self.assertEqual([(r["employee_id"], r["questions_state"], r.get("needs_count")) for r in data["team"]],
                         [(self.members[0]["employee"], "ok", 1), (self.members[1]["employee"], "ok", 0)])

    def swapped(self, action, answer):
        """The second employee's read returns `answer`; the first one's is real."""
        real, second = desk.ChatBinding.call, self.members[1]["employee"]

        def call(binding, key, name, *args, **kwargs):
            if name == action and binding.employee == second:
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return real(binding, key, name, *args, **kwargs)
        return patch.object(desk.ChatBinding, "call", call)

    def test_one_failure_stays_with_its_employee(self):
        self.grant()
        for answer, state in ((desk.Refused(503, "Chat unavailable."), "error"),
                              (dict(error=dict(code="not_routed")), "refused"),
                              # A reply for someone else is never filed under this name.
                              (dict(human="david", employee=self.members[0]["employee"], rows=[]), "refused")):
            with self.swapped("questions", answer):
                data = self.api("/api/v1/inbox")
            self.assertEqual([r["questions_state"] for r in data["team"]], ["ok", state])
            self.assertTrue(data["questions_incomplete"])
            self.assertEqual(len(data["needs_you"]), 1)

    def test_people_failures(self):
        told = []
        pin = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
        more = {"report": lambda *args: told.append(args)} if "report" in desk.make_handler.__kwdefaults__ else {}
        self.server.RequestHandlerClass = desk.make_handler(self.root, self.key, manifest=pin, **more)
        first, second = (member["employee"] for member in self.members)
        for answer, code in ((desk.Refused(503, "Chat unavailable."), "no_response"),
                             (dict(error=dict(code="unknown")), "unknown")):
            with self.subTest(code), self.swapped("history", answer):
                self.assertEqual({r["id"]: r.get("unavailable") for r in self.api(self.index)["rows"]},
                                 {first: None, second: True})
                self.assertEqual(told, [("fern", code)])
            told.clear()
        for answer, code in ((dict(error=dict(code="not_routed")), "not_routed"),
                             (dict(human="david", employee=first), "wrong_identity"),
                             (dict(human="x", employee="y"), "wrong_identity")):
            with self.subTest(code), self.swapped("history", answer):
                self.assertEqual([r["id"] for r in self.api(self.index)["rows"]], [first])
                self.assertEqual(told, [("fern", code)])
            told.clear()

    def test_a_home_that_hangs_does_not_hold_up_the_list(self):
        """Its database is held by another program. The app gives up on the list after 15 seconds."""
        other = sqlite3.connect(str(self.root / "fern" / "state.sqlite3"), isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        with patch.object(desk, "PEOPLE_LIMIT", 4, create=True):
            started = time.monotonic()
            rows = self.api(self.index)["rows"]
            took = time.monotonic() - started
            self.assertEqual({r["name"]: r.get("unavailable", False) for r in rows}, {"Rowan": False, "fern": True})
            self.assertLess(took, 9)
            other.execute("ROLLBACK")
            self.assertEqual([r.get("unavailable") for r in self.api(self.index)["rows"]], [None, None])
        self.assertLess(getattr(desk, "PEOPLE_LIMIT", 60), 15 - 3)

    def test_a_home_that_hangs_does_not_hold_up_the_inbox(self):
        self.grant()
        other = sqlite3.connect(str(self.root / "fern" / "state.sqlite3"), isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        with patch.object(desk, "PEOPLE_LIMIT", 4, create=True):
            started = time.monotonic()
            data = self.api("/api/v1/inbox")
            took = time.monotonic() - started
            self.assertEqual({r["employee"]: r["questions_state"] for r in data["team"]},
                             {"Rowan": "ok", "fern": "error"})
            self.assertIs(data["questions_incomplete"], True)
            self.assertEqual(len(data["needs_you"]), 1)
            self.assertLess(took, 9)
            other.execute("ROLLBACK")
            data = self.api("/api/v1/inbox")
            self.assertEqual([r["questions_state"] for r in data["team"]], ["ok", "ok"])
            self.assertIs(data["questions_incomplete"], False)

    def test_the_inbox_limit_is_shared_by_all_reads(self):
        self.grant()
        real, limits = desk.ChatBinding.call, []

        def call(*args, **kwargs):
            limits.append(kwargs.get("timeout"))
            time.sleep(.3)
            if (limits[-1] or 60) < .3:  # as the real one, which ends its process
                raise desk.Refused(503, "Chat unavailable.")
            return real(*args, **kwargs)
        with patch.object(desk.ChatBinding, "call", call), patch.object(desk.desk_feed, "READERS", 1):
            self.api("/api/v1/inbox")
            self.assertEqual(len(limits), 2)
            self.assertTrue(all(limits), limits)
            self.assertLess(limits[1], limits[0] - .25)
            limits.clear()
            with patch.object(desk, "PEOPLE_LIMIT", .1, create=True):  # no time left for the second one
                data = self.api("/api/v1/inbox")
            self.assertEqual([r["questions_state"] for r in data["team"]], ["error", "error"])
            self.assertEqual(len(limits), 1)

    def test_the_limit_is_for_the_whole_list_and_only_for_it(self):
        real, limits = desk.ChatBinding.call, []

        def call(*args, **kwargs):
            limits.append(kwargs.get("timeout"))
            time.sleep(.3)
            if (limits[-1] or 60) < .3:  # as the real one, which ends its process
                raise desk.Refused(503, "Chat unavailable.")
            return real(*args, **kwargs)
        with patch.object(desk.ChatBinding, "call", call), patch.object(desk.desk_feed, "READERS", 1):
            self.api(self.index)
            self.assertEqual(len(limits), 2)
            self.assertTrue(all(limits), limits)
            self.assertLess(limits[1], limits[0] - .25)
            limits.clear()
            with patch.object(desk, "PEOPLE_LIMIT", .1, create=True):  # no time left for the second one
                self.assertEqual([r.get("unavailable") for r in self.api(self.index)["rows"]], [True, True])
            self.assertEqual(len(limits), 1)
            limits.clear()
            self.api("/api/v1/chat/%s/timeline" % self.members[0]["employee"])
            self.assertEqual(limits, [None])

    def test_access_removed_during_the_reads(self):
        real = desk.ChatBinding.call

        def call(binding, *args, **kwargs):
            result = real(binding, *args, **kwargs)
            desk.logout_all(self.root)
            return result
        with patch.object(desk.ChatBinding, "call", call):
            self.api(self.index, status=401)

    def test_a_chat_read_loads_no_team_code(self):
        out = subprocess.run([sys.executable, "-c", "import json, sys, synthetics.desk_contract\n"
                              "print(json.dumps(sorted(m for m in sys.modules if m.startswith('synthetics.'))))"],
                             capture_output=True, text=True, check=True)
        loaded = json.loads(out.stdout)
        self.assertIn("synthetics.chat_history", loaded)
        self.assertNotIn("synthetics.desk_feed", loaded)


if __name__ == "__main__":
    unittest.main()
