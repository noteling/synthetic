"""Claude can't be reached from this Mac. Before, three such sessions (about ten minutes) stopped the worker for good."""

import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from synthetics import brain as brainmod
from synthetics.brain import BrainError, ClaudeBrain, ProviderUnavailable
from synthetics.engine import ProviderStep, owner_command
from synthetics.group_turns import executor_boundary
from tests.test_i98_engine import OBSERVED, Base, FakeCli, Seq, quota
from tests.test_i138_auth import NOT_SIGNED_IN, auth
from tests.test_i142_slept import slept

TEXT = "API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)"
# OBSERVED 2027-01-01: the result line of Claude Code 2.1.358 with the connection blocked, exit status 1. Shortened.
OFFLINE = {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "total_cost_usd": 0,
           "terminal_reason": "api_error", "api_error_status": None, "api_error": "connection_failed", "result": TEXT}
DONE = {"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0}
TOLD = "can't be reached from this Mac"


def offline():
    """What ClaudeBrain raises: the classified refusal or, as before, the exit-status failure."""
    return brainmod.classify_provider(OFFLINE) or BrainError("Claude CLI exited with status 1. See stderr.")


class Classify(unittest.TestCase):
    def test_no_connection_is_an_outage(self):
        error = brainmod.classify_provider(OFFLINE)
        self.assertIsInstance(error, ProviderUnavailable)
        self.assertEqual((error.kind, error.api_error, error.text), ("outage", "connection_failed", TEXT))

    def test_an_answer_from_the_provider_wins(self):
        self.assertIsNone(brainmod.classify_provider(dict(OFFLINE, api_error_status=403)))
        self.assertIsNone(brainmod.classify_provider(dict(OFFLINE, api_error_type="permission_error")))
        self.assertEqual(brainmod.classify_provider(dict(OFFLINE, api_error_status=401)).kind, "auth")
        self.assertEqual(brainmod.classify_provider(dict(OFFLINE, api_error_status=429)).kind, "quota")

    def test_only_when_the_session_ended_on_it(self):
        self.assertIsNone(brainmod.classify_provider(dict(OFFLINE, terminal_reason="completed")))

    def test_group_turns_keep_the_reason_but_no_text(self):
        for raw, reason in ((OFFLINE, "connection_failed"), (NOT_SIGNED_IN, "no_credential"),
                            (OBSERVED, None)):
            with self.subTest(reason):
                with self.assertRaises(BrainError) as caught, executor_boundary():
                    raise brainmod.classify_provider(raw) or BrainError("unclassified")
                self.assertEqual(getattr(caught.exception, "api_error", "unclassified"), reason)
                self.assertEqual(caught.exception.text, "Group session refused.")


class Worker(Base):
    def test_it_keeps_trying_tells_the_owner_once_and_goes_on(self):
        for stream in (True, False):
            with self.subTest(stream=stream):
                self.feed()
                Path(self.temp.name, "fake-count").unlink(missing_ok=True)
                before = len(self.outbox())
                fake = FakeCli(Path(self.temp.name), [{"result": OFFLINE, "exit": 1}] * 5 + [{"result": DONE, "exit": 0}])
                stop = threading.Event()
                engine = self.engine(ClaudeBrain(self.home, executable=str(fake.path), timeout=60, stream_output=stream))
                engine.offline_backoff = (0.0,)
                engine.on_update = lambda update: stop.set() if update["type"] == "finished" else None
                guard = threading.Timer(60, stop.set)
                guard.start()
                self.addCleanup(guard.cancel)
                try:
                    engine.serve(poll_seconds=0.01, retry_seconds=0.01, stop=stop)
                except Exception as error:  # noqa: BLE001 - before: WorkerStopped after three
                    self.fail("the worker stopped after %d sessions: %s" % (fake.calls(), error))
                self.assertEqual(self.runs()[0]["status"], "finished")
                self.assertEqual(len(self.outbox()) - before, 1)
                self.assertEqual(len(self.outbox(TOLD)) - before, 1)

    def steps(self, script):
        """Plays the script, each try as soon as it is due; returns the engine and the waits before each next try."""
        self.feed()
        engine, waits = self.engine(Seq(script)), []
        for _ in script:
            started = datetime.now(timezone.utc)
            if isinstance(engine._step(), ProviderStep):
                due = datetime.fromisoformat(self.pause_row(engine)["next_try_at"].replace("Z", "+00:00"))
                waits.append((due - started).total_seconds())
                self.age_pause(engine)
        return engine, waits

    def test_the_message_says_what_may_be_wrong(self):
        engine, _ = self.steps([offline()])
        (told,) = self.outbox(TOLD)
        first, quoted, command = told["body"].split("\n")
        for words in ("internet connection, a firewall or a proxy", "goes on by itself", "at most about 15 minutes",
                      str(engine.home), self.pause_row(engine)["since"]):
            self.assertIn(words, first)
        self.assertEqual(quoted, 'Claude said (quoted): "%s"' % TEXT)
        self.assertIn(": %s limit resume" % owner_command(engine.home), command)
        self.assertNotIn("refused a session", told["body"])

    def test_nobody_waits_longer_than_15_minutes(self):
        _, waits = self.steps([offline() for _ in range(8)])
        self.assertEqual([round(wait / 60) for wait in waits], [1, 5, 10, 15, 15, 15, 15, 15])

    def test_a_try_cut_by_sleep_does_not_wait_longer(self):
        _, waits = self.steps([offline(), offline(), offline(), slept(), slept(), offline()])
        self.assertEqual([round(wait / 60) for wait in waits], [1, 5, 10, 15, 15, 15])

    def test_after_another_refusal_sleep_keeps_the_usual_waits(self):
        _, waits = self.steps([offline(), offline(), quota(), slept(), slept()])
        self.assertEqual([round(wait / 60) for wait in waits], [1, 5, 20, 40, 60])

    def test_an_ordinary_failure_afterwards_ends_the_pause_quietly(self):
        self.feed()
        engine = self.engine(Seq([offline(), BrainError("boom")]))
        self.assertIsInstance(engine._step(), ProviderStep)
        self.age_pause(engine)
        with self.assertRaises(BrainError):
            engine._step()
        self.assertIsNone(self.pause_row(engine))
        self.assertEqual(len(self.outbox()), 1)

    def test_after_a_sleep_it_is_still_told_once(self):
        self.steps([slept(), offline(), offline(), None])
        self.assertEqual(len(self.outbox()), 1)
        self.assertEqual(len(self.outbox(TOLD)), 1)

    def test_during_a_usage_limit_nothing_is_added(self):
        self.steps([quota(), offline(), None])
        self.assertEqual(self.outbox(TOLD), [])
        self.assertEqual(len(self.outbox("refused a session")), 1)
        self.assertEqual(len(self.outbox("accepted sessions again")), 1)

    def test_a_refused_sign_in_afterwards_is_told_too(self):
        self.steps([offline(), auth(), None])
        self.assertEqual(len(self.outbox(TOLD)), 1)
        self.assertEqual(len(self.outbox("sign in again")), 1)
        self.assertEqual(len(self.outbox("sign-in on this Mac works again")), 1)

    def test_a_new_outage_is_told_again(self):
        self.steps([offline(), None])
        self.steps([offline(), None])
        self.assertEqual(len(self.outbox(TOLD)), 2)


if __name__ == "__main__":
    unittest.main()
