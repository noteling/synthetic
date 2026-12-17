import subprocess
from unittest.mock import Mock

from synthetics import brain
from synthetics.engine import Engine
from synthetics.store import Store
from tests.test_rtn_p1r1 import Base


class InactivityTests(Base):
    def test_unbounded_timeouts_rejected(self):
        for invalid in (float("nan"), float("inf"), 1e308):
            with self.assertRaises(ValueError):
                brain.ClaudeBrain(self.home, timeout=invalid)

    def test_wait_rechecks_and_stops_at_cap(self):
        now = [0]
        clock = lambda: now[0]
        deadline = brain.SessionDeadline(10, clock)
        waits = []

        def wait(timeout):
            self.assertLess(len(waits), 5)
            waits.append(timeout)
            now[0] += timeout - 1
            deadline.activity()
            now[0] += 1
            raise subprocess.TimeoutExpired("child", timeout)

        child = Mock()
        child.wait.side_effect = wait
        self.assertEqual(deadline.wait(child), "cap")
        self.assertEqual(waits, [10, 9, 9, 9, 3])

    def test_idle_wins_tie_and_late_output_cannot_revive(self):
        now = [0]
        deadline = brain.SessionDeadline(10, lambda: now[0])
        for t in (8, 16, 24, 30, 40):
            now[0] = t
            deadline.activity()
        self.assertEqual(deadline.wait(Mock()), "idle")

    def test_lingering_reader_is_local(self):
        now = [0]
        old, new = [brain.SessionDeadline(10, lambda: now[0]) for _ in range(2)]
        now[0] = 9
        old.activity()
        now[0] = 10
        self.assertEqual(new.wait(Mock()), "idle")

    def test_verdict_overrides_tool_history(self):
        from tests.test_i325 import CutTests
        class Child:
            def run(_, context):
                if reason == "idle":
                    CutTests.record(self, context["run"]["id"])
                raise brain.SessionTimeout("fixture", reason, 10)
        for reason, expected in (("cap", "cut"), ("idle", "timeout")):
            with Store(self.home) as store:
                store.feed("fixture", reason)
            with self.assertRaises(brain.BrainError):
                Engine(self.home, Child()).run()
            with Store(self.home) as store:
                row = store.run_list(1)[0]
                self.assertEqual(row["failure_kind"], expected)
                self.assertEqual(row["timeout_reason"], reason)

    def test_real_streams_extend_then_finish(self):
        import sys
        from synthetics.codexbrain import CodexBrain
        for cls in (brain.ClaudeBrain, CodexBrain):
            with self.subTest(cls=cls):
                fake = self.home / "fake"
                fake.write_text("#!" + sys.executable + """
import sys, time
if sys.argv[-2:] == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit()
sys.stdin.read()
for _ in range(8):
    print('{"type":"turn.started"}', flush=True)
    time.sleep(.2)
if 'exec' in sys.argv:
    print('{"type":"item.completed","item":{"type":"agent_message","text":"Done"}}')
    print('{"type":"turn.completed","usage":{"input_tokens":2,"output_tokens":1}}')
else:
    print('{"type":"result","result":"Done","is_error":false}')
""")
                fake.chmod(0o700)
                executor = cls(self.home, executable=str(fake), timeout=1)
                self.assertEqual(executor.run({}).summary, "Done")
