"""Desk asks every employee at once. One slow home costs its own time, not everyone's."""
import json
import subprocess
import sys
import threading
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
        with self.swapped("history", desk.Refused(503, "Chat unavailable.")):
            self.api(self.index, status=503)
        first = self.members[0]["employee"]
        for answer in (dict(error=dict(code="not_routed")), dict(human="david", employee=first), dict(human="x", employee="y")):
            with self.swapped("history", answer):
                self.assertEqual([r["id"] for r in self.api(self.index)["rows"]], [first])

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
