"""A saved Claude login that can't be renewed: the result line names no reason, only the message before it does.
Before, three of those sessions stopped the worker for good; now it pauses like any refused sign-in (#138)."""

import json
import threading
import unittest
from pathlib import Path

from synthetics.brain import BrainError, ClaudeBrain, ProviderUnavailable
from tests.test_i98_engine import Base, FakeCli

TEXT = "Failed to authenticate: OAuth session expired and could not be refreshed"
# OBSERVED 2027-01-01, Claude Code 2.1.358 with a made-up saved login whose renewal was refused; exit status 1.
# Shortened: IDs, usage and empty counters left out.
MESSAGE = {"type": "assistant", "parent_tool_use_id": None, "error": "authentication_failed",
           "is_api_error_message": True, "api_error_params": {"login_expired": True},
           "message": {"model": "<synthetic>", "role": "assistant", "type": "message", "stop_reason": "stop_sequence",
                       "content": [{"type": "text", "text": TEXT}]}}
RESULT = {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "total_cost_usd": 0,
          "terminal_reason": "api_error", "api_error_status": None, "result": TEXT}
# OBSERVED the same day with the connection blocked, after about 3 minutes of retries.
OFFLINE_TEXT = "API Error: Connection refused — a firewall or proxy may be blocking it (ECONNREFUSED)"
OFFLINE = dict(RESULT, api_error="connection_failed", result=OFFLINE_TEXT)
NORMAL = {"type": "assistant", "parent_tool_use_id": None,
          "message": {"model": "claude-opus-5-6", "role": "assistant", "type": "message",
                      "content": [{"type": "text", "text": "Working on it."}]}}
DONE = {"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0}


def step(messages, result=RESULT, code=1):
    return {"lines": [json.dumps(m) + "\n" for m in messages], "result": result, "exit": code}


class Classified(Base):
    def kinds(self, steps, stream=True):
        """What one ClaudeBrain makes of each session in turn."""
        fake = FakeCli(Path(self.temp.name), steps)
        brain = ClaudeBrain(self.home, executable=str(fake.path), timeout=60, stream_output=stream)
        seen = []
        for number in range(len(steps)):
            try:
                brain.run({"run": {"id": "run-e%d" % number, "profile": None}})
                seen.append("finished")
            except ProviderUnavailable as error:
                seen.append(error.kind)
            except BrainError:
                seen.append("failure")
        self.assertEqual(fake.calls(), len(steps))
        return seen

    def test_a_login_that_cannot_be_renewed_is_auth(self):
        self.assertEqual(self.kinds([step([MESSAGE])]), ["auth"])

    def test_a_subagents_error_alone_is_not(self):
        sub = dict(MESSAGE, parent_tool_use_id="toolu_1")
        self.assertEqual(self.kinds([step([NORMAL, sub])]), ["failure"])

    def test_a_subagents_message_does_not_hide_the_main_one(self):
        self.assertEqual(self.kinds([step([MESSAGE, dict(NORMAL, parent_tool_use_id="toolu_1")])]), ["auth"])

    def test_an_earlier_error_followed_by_a_normal_message_is_not(self):
        self.assertEqual(self.kinds([step([MESSAGE, NORMAL])]), ["failure"])

    def test_a_result_that_names_its_own_reason_is_judged_by_that(self):
        for name, result in (("403", dict(RESULT, api_error_status=403)),
                             ("type", dict(RESULT, api_error_type="permission_error")),
                             ("api_error", dict(RESULT, api_error="bad_request"))):
            with self.subTest(name):
                Path(self.temp.name, "fake-count").unlink(missing_ok=True)
                self.assertEqual(self.kinds([step([MESSAGE], result)]), ["failure"])

    def test_another_message_error_is_not(self):
        self.assertEqual(self.kinds([step([dict(MESSAGE, error="server_error")])]), ["failure"])

    def test_no_connection_is_not_an_expired_login(self):
        offline = dict(MESSAGE, error="server_error", api_error_params=None)
        self.assertNotIn("auth", self.kinds([step([offline], OFFLINE)]))

    def test_the_next_session_starts_clean(self):
        self.assertEqual(self.kinds([step([MESSAGE]), step([])]), ["auth", "failure"])

    def test_a_session_without_the_stream_does_not_see_the_last_ones_error(self):
        fake = FakeCli(Path(self.temp.name), [step([MESSAGE]), step([])])
        brain = ClaudeBrain(self.home, executable=str(fake.path), timeout=60)
        with self.assertRaises(ProviderUnavailable):
            brain.run({"run": {"id": "run-s", "profile": None}})
        brain.stream_output = False
        with self.assertRaises(BrainError) as caught:
            brain.run({"run": {"id": "run-j", "profile": None}})
        self.assertNotIsInstance(caught.exception, ProviderUnavailable)

    def test_without_the_stream_it_stays_a_failure(self):
        """Known limit: `stream_output: false` has only the sentence, and a sentence never classifies."""
        self.assertEqual(self.kinds([step([MESSAGE])], stream=False), ["failure"])


class Worker(Base):
    def test_it_pauses_tells_the_owner_once_and_goes_on_after_the_sign_in(self):
        self.feed()
        fake = FakeCli(Path(self.temp.name), [step([MESSAGE])] * 4 + [step([NORMAL], DONE, 0)])
        stop = threading.Event()
        engine = self.engine(ClaudeBrain(self.home, executable=str(fake.path), timeout=60))
        engine.provider_backoff = (0.0,) * 5
        engine.on_update = lambda update: stop.set() if update["type"] == "finished" else None
        guard = threading.Timer(60, stop.set)
        guard.start()
        self.addCleanup(guard.cancel)
        try:
            engine.serve(poll_seconds=0.01, retry_seconds=0.01, stop=stop)
        except Exception as error:  # noqa: BLE001 - before: WorkerStopped after three
            self.fail("the worker stopped after %d sessions: %s" % (fake.calls(), error))
        self.assertEqual(self.runs()[0]["status"], "finished")
        (told,) = self.outbox("sign in again")
        self.assertIn("the Claude sign-in on this Mac has expired", told["body"])
        self.assertIn('Provider said (quoted): "%s"' % TEXT, told["body"])
        self.assertEqual(len(self.outbox("accepted sessions again")), 1)


if __name__ == "__main__":
    unittest.main()
