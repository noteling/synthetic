"""#138: an expired Claude sign-in (401 / authentication_error) pauses like quota instead of tripping the
three-failure stop, tells the owner plainly that a person must sign in again (once, plus one escalation at 12 h),
and fails an open runtime probation. Fail-first on 9173a46. The 401 shape is SYNTHETIC (isought's sample on the
issue); no 401 was observed on this host."""

import shlex
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from synthetics import brain as brainmod, runtime
from synthetics.brain import BrainError, ClaudeBrain, ProviderUnavailable
from synthetics.engine import PROVIDER_IDLE, ProviderStep, failure_streak
from synthetics.store import Store
from tests.test_i98_engine import OBSERVED, Base, FakeCli, Seq, baseline, iso, quota

# SYNTHETIC: isought's repro row 1 on #138, shaped like the observed 429 result line.
AUTH_SYNTHETIC = {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "duration_ms": 120,
                  "total_cost_usd": 0, "terminal_reason": "api_error", "api_error_status": 401,
                  "api_error_type": "authentication_error", "result": "Invalid API key · Please run /login"}
# OBSERVED 2027-01-01: the result line of Claude Code 2.1.358 (--print, stream-json, an empty home), exit status 1.
NOT_SIGNED_IN = {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "total_cost_usd": 0,
                 "terminal_reason": "api_error", "api_error_status": None, "api_error": "no_credential",
                 "result": "Not logged in · Please run /login"}
SIGNED_IN = {"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0}
SIGN_IN = "sign in again"
NO_ACTION = "No action needed"


def auth(text="Invalid API key · Please run /login"):
    """What ClaudeBrain raises for the 401 result line: the classified refusal, or (unclassified, as before #138)
    the exit-status BrainError."""
    return (brainmod.classify_provider(dict(AUTH_SYNTHETIC, result=text))
            or BrainError("Claude CLI exited with status 1. See stderr."))


class T1Classify(unittest.TestCase):
    def test_t1_401_with_authentication_error_is_auth(self):
        error = brainmod.classify_provider(AUTH_SYNTHETIC)
        self.assertIsInstance(error, ProviderUnavailable)
        self.assertEqual(error.kind, "auth")
        self.assertIsNone(error.reset_at)
        self.assertEqual(error.provider(), {"kind": "auth", "status": 401, "api_error": None, "reset_at": None})
        self.assertIn("Invalid API key", str(error))

    def test_t1_type_only_and_status_only(self):
        only_type = dict(AUTH_SYNTHETIC)
        only_type.pop("api_error_status")
        only_status = dict(AUTH_SYNTHETIC)
        only_status.pop("api_error_type")
        for raw in (only_type, only_status):
            with self.subTest(raw=sorted(raw)):
                self.assertEqual(brainmod.classify_provider(raw).kind, "auth")

    def test_nobody_signed_in_is_auth(self):
        error = brainmod.classify_provider(NOT_SIGNED_IN)
        self.assertIsInstance(error, ProviderUnavailable)
        self.assertEqual((error.kind, error.api_error, error.status), ("auth", "no_credential", None))
        self.assertIsNone(brainmod.classify_provider(dict(NOT_SIGNED_IN, terminal_reason="completed")))

    def test_t1_control_403_permission_error_stays_a_failure(self):
        raw = dict(AUTH_SYNTHETIC, api_error_status=403, api_error_type="permission_error")
        self.assertIsNone(brainmod.classify_provider(raw))

    def test_t1_text_alone_never_classifies(self):
        raw = {"type": "result", "terminal_reason": "api_error", "is_error": True,
               "result": "authentication_error 401 Invalid API key · Please run /login"}
        self.assertIsNone(brainmod.classify_provider(raw))

    def test_t2_auth_is_checked_before_quota(self):
        raw = dict(AUTH_SYNTHETIC, api_error="usage_limit_reached")
        self.assertEqual(brainmod.classify_provider(raw).kind, "auth")
        raw = dict(OBSERVED, api_error_type="authentication_error")  # 429 status, auth type
        self.assertEqual(brainmod.classify_provider(raw).kind, "auth")


class LedgerShape(unittest.TestCase):
    """Codex Q5 (event-d19a3ecb): no live sample, so whoever sees the first real 401 must be able to confirm its
    shape from what the ledger already keeps, also when we don't classify it (e.g. a wrapper's own fields)."""

    def fact(self, data):
        from synthetics import ledgerline
        reducer = ledgerline.StreamReducer.__new__(ledgerline.StreamReducer)
        (fact,) = list(reducer.facts(data))
        return fact

    def test_auth_result_fact_keeps_the_classifying_fields(self):
        fact = self.fact(AUTH_SYNTHETIC)
        self.assertEqual((fact["terminal_reason"], fact["api_error_status"], fact["api_error_type"]),
                         ("api_error", 401, "authentication_error"))
        self.assertEqual(fact["api_error_text"], "Invalid API key · Please run /login")

    def test_unclassified_api_error_still_shows_its_fields(self):
        raw = {"type": "result", "subtype": "success", "is_error": True, "terminal_reason": "api_error",
               "api_error_status": 419, "api_error_type": "token_expired_error", "api_error": "oauth_expired",
               "result": "OAuth token has expired · Please run /login"}
        self.assertIsNone(brainmod.classify_provider(raw))  # not ours to guess: stays a failure
        fact = self.fact(raw)
        self.assertEqual((fact["api_error_status"], fact["api_error_type"], fact["api_error"]),
                         (419, "token_expired_error", "oauth_expired"))
        self.assertIn("OAuth token has expired", fact["api_error_text"])


class CliPath(Base):
    def test_t1_cli_exit1_with_401_result_raises_provider_unavailable_in_both_modes(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                fake = FakeCli(Path(self.temp.name), [{"result": AUTH_SYNTHETIC, "exit": 1}])
                if fake.counter.exists():
                    fake.counter.unlink()
                brain = ClaudeBrain(self.home, executable=str(fake.path), timeout=60, stream_output=stream)
                with self.assertRaises(ProviderUnavailable) as caught:
                    brain.run({"run": {"id": "run-a%d" % stream, "profile": None}})
                self.assertEqual(caught.exception.kind, "auth")


class T3Serve(Base):
    def test_t3_three_401_sessions_do_not_stop_serve_and_tell_the_owner_once(self):
        self.feed()
        stop = threading.Event()
        brain = Seq([auth(), auth(), auth(), None], stop=stop)
        engine = self.engine(brain)
        engine.provider_backoff = (0.0,) * 5
        guard = threading.Timer(30, stop.set)  # bounded: a wrong path must fail, not hang
        guard.start()
        self.addCleanup(guard.cancel)
        engine.serve(poll_seconds=0.01, retry_seconds=0.01, stop=stop)  # today: WorkerStopped after 3
        self.assertEqual(len(brain.contexts), 4)
        self.assertIsNone(failure_streak(self.runs()))
        auth_runs = [r for r in self.runs() if (r.get("provider") or {}).get("kind") == "auth"]
        self.assertEqual(len(auth_runs), 3)
        entry = self.outbox(SIGN_IN)
        self.assertEqual(len(entry), 1)
        body = entry[0]["body"]
        self.assertNotIn(NO_ACTION, body)
        self.assertIn("the Claude sign-in on this Mac has expired; all employees here are paused. Someone needs to "
                      "sign in again.", body)  # #144 A1: host wording
        self.assertIn("Work resumes by itself within an hour after that.", body)
        lines = body.split("\n")
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[1], 'Provider said (quoted): "Invalid API key · Please run /login"')
        self.assertTrue(lines[2].startswith("Optional, "))
        self.assertIn("limit resume", lines[2])
        self.assertNotIn("limit resume", lines[0])
        self.assertEqual(entry[0]["to"], "codex-manager")

    def test_nobody_signed_in_pauses_says_so_once_and_answers_after_signing_in(self):
        """A newcomer who skipped the sign-in: before, three failures stopped the worker for good."""
        self.feed()
        fake = FakeCli(Path(self.temp.name), [{"result": NOT_SIGNED_IN, "exit": 1}] * 4 + [{"result": SIGNED_IN, "exit": 0}])
        stop = threading.Event()
        engine = self.engine(ClaudeBrain(self.home, executable=str(fake.path), timeout=60))
        engine.provider_backoff = (0.0,) * 5
        engine.on_update = lambda update: stop.set() if update["type"] == "finished" else None
        guard = threading.Timer(60, stop.set)
        guard.start()
        self.addCleanup(guard.cancel)
        engine.serve(poll_seconds=0.01, retry_seconds=0.01, stop=stop)
        self.assertEqual([r["status"] for r in self.runs()][0], "finished")
        told = self.outbox("nobody is signed in to Claude on this Mac")
        self.assertEqual(len(told), 1)
        self.assertIn("run `claude` and sign in", told[0]["body"])
        self.assertNotIn("has expired", told[0]["body"])

    def test_t3_pause_row_and_lookout_kind_auth(self):
        self.feed()
        engine = self.engine(Seq([auth()]))
        self.assertIsInstance(engine._step(), ProviderStep)
        row = self.pause_row(engine)
        self.assertEqual(row["kind"], "auth")
        self.assertTrue(row["auth_told"])
        self.assertIs(engine._step(), PROVIDER_IDLE)
        self.assertEqual(self.pause(engine)["kind"], "auth")

    def test_t3_entry_key_is_the_pause_key(self):
        self.feed()
        engine = self.engine(Seq([auth()]))
        engine._step()
        row = self.pause_row(engine)
        with Store(self.home) as store:  # the key is taken: a different body under it is refused
            with self.assertRaises(ValueError):
                store.message_send("codex-manager", "other", key="provider-pause-%s" % row["run_id"])
            store.message_send("codex-manager", "free", key="provider-auth-%s" % row["run_id"])

    def test_t3_quota_pause_that_turns_into_auth_still_says_sign_in_once(self):
        self.feed()
        engine = self.engine(Seq([quota(), auth(), auth()]))
        for _ in range(3):
            self.assertIsInstance(engine._step(), ProviderStep)
            self.age_pause(engine)
        self.assertEqual(len(self.outbox("refused a session")), 1)  # the quota entry, as before
        self.assertEqual(len(self.outbox(SIGN_IN)), 1)

    def test_t3_quota_message_unchanged(self):
        self.feed()
        engine = self.engine(Seq([quota()]))
        engine._step()
        self.assertEqual(len(self.outbox(NO_ACTION)), 1)
        self.assertEqual(self.outbox(SIGN_IN), [])


class T4Escalate(Base):
    def back_date(self, engine, hours):
        with Store(self.home) as store:
            row = engine._provider_pause_read(store)
            row["auth_since"] = iso(datetime.now(timezone.utc) - timedelta(hours=hours))
            row["next_try_at"] = iso(datetime.now(timezone.utc) - timedelta(seconds=1))
            engine._provider_pause_write(store, row, "test.aged", {})

    def test_t4_one_escalation_after_12h_then_silence(self):
        self.feed()
        engine = self.engine(Seq([auth()] * 5))
        engine._step()
        self.back_date(engine, 11.9)
        engine._step()
        self.assertEqual(self.outbox("still not been renewed"), [])
        self.back_date(engine, 12.1)
        engine._step()
        escalations = self.outbox("still not been renewed")
        self.assertEqual(len(escalations), 1)
        self.assertNotIn(NO_ACTION, escalations[0]["body"])
        self.assertIn(SIGN_IN, escalations[0]["body"])
        for _ in range(2):
            self.back_date(engine, 30)
            engine._step()
        self.assertEqual(len(self.outbox("still not been renewed")), 1)
        self.assertEqual(len(self.outbox("has expired")), 1)
        self.assertEqual(self.pause_row(engine)["attempts"], 5)


    def test_t4_escalation_when_nobody_ever_signed_in(self):
        self.feed()
        engine = self.engine(Seq([brainmod.classify_provider(NOT_SIGNED_IN) for _ in range(2)]))
        engine._step()
        self.back_date(engine, 12.1)
        engine._step()
        (told,) = self.outbox("after 12 hours")
        self.assertIn("there is still nobody signed in to Claude on this Mac", told["body"])
        self.assertIn("run `claude` and sign in. Work resumes by itself", told["body"])
        for wrong in ("renewed", "sign in again"):
            self.assertNotIn(wrong, told["body"])

    def check_command(self, refusal):
        """A newcomer has no `synthetics` in PATH, and `python3` can be another Python than the worker's."""
        self.feed()
        engine = self.engine(Seq([brainmod.classify_provider(refusal)]))
        engine._step()
        (told,) = self.outbox("limit resume")
        self.assertIn(": %s -m synthetics --home %s limit resume"
                      % (shlex.quote(sys.executable), shlex.quote(str(engine.home))), told["body"])

    def test_the_expired_sign_in_message_names_a_command_that_runs_as_pasted(self):
        self.check_command(AUTH_SYNTHETIC)

    def test_the_not_signed_in_message_names_a_command_that_runs_as_pasted(self):
        self.check_command(NOT_SIGNED_IN)

    def test_the_quota_message_names_a_command_that_runs_as_pasted(self):
        self.check_command(OBSERVED)


class T5Probation(Base):
    def controller(self):
        self.pid = getattr(self, "pid", 6000) + 1
        controller = runtime.Controller(self.home, baseline(), label="com.synthetics.worker.i138test",
                                        restarter=lambda label: None, mode="kickstart",
                                        argv=["synthetics", "serve"], pid=self.pid, clock=lambda: 1000.0)
        with Store(self.home) as store:
            controller.start(store)
        return controller

    def request(self):
        with Store(self.home) as store:
            run = store.run_begin(event_ids=[])
        try:
            with Store(self.home, run_id=run["id"]) as store:
                return store.runtime_restart("i138 probation", "k-i138", settings={"timeout": 300})
        finally:
            with Store(self.home) as store:
                store.run_finish(run["id"], "requested")

    def status(self, request_id):
        with Store(self.home) as store:
            return {r["id"]: r for r in store.runtime_requests(20)}[request_id]["status"]

    def test_t5_auth_during_probation_fails_it_and_does_not_pause(self):
        first = self.controller()
        request = self.request()
        with Store(self.home) as store:
            first.idle(store, failure_paused=False)
        second = self.controller()
        self.assertEqual(second.probation, request["id"])
        self.feed()
        engine = self.engine(Seq([auth()]), runtime=second)
        with self.assertRaises(ProviderUnavailable):
            engine._step()
        self.assertEqual(self.status(request["id"]), "failed")
        self.assertIsNone(self.pause_row(engine))
        self.assertEqual(self.outbox(SIGN_IN), [])
        self.assertIsNone(self.runs()[0].get("provider"))  # counted as an ordinary failure

    def test_t5_quota_during_probation_still_pauses(self):
        first = self.controller()
        request = self.request()
        with Store(self.home) as store:
            first.idle(store, failure_paused=False)
        second = self.controller()
        self.feed()
        engine = self.engine(Seq([quota()]), runtime=second)
        self.assertIsInstance(engine._step(), ProviderStep)
        self.assertEqual(self.status(request["id"]), "applied_unconfirmed")

    def test_t5_auth_in_probation_does_not_claim_the_provider_is_back(self):
        """A quota pause in force, then the try gets 401 under the probation: the probation fails, but the
        provider refused, so the pause is not ended and no "without a provider refusal" message goes out."""
        first = self.controller()
        request = self.request()
        with Store(self.home) as store:
            first.idle(store, failure_paused=False)
        second = self.controller()
        self.feed()
        engine = self.engine(Seq([quota(), auth()]), runtime=second)
        self.assertIsInstance(engine._step(), ProviderStep)
        self.age_pause(engine)
        with self.assertRaises(ProviderUnavailable):
            engine._step()
        self.assertEqual(self.status(request["id"]), "failed")
        self.assertIsNotNone(self.pause_row(engine))
        self.assertEqual(self.outbox("without a provider refusal"), [])

    def test_t5_auth_without_probation_pauses(self):
        controller = self.controller()
        self.assertIsNone(controller.probation)
        self.feed()
        engine = self.engine(Seq([auth()]), runtime=controller)
        self.assertIsInstance(engine._step(), ProviderStep)
        self.assertEqual(self.pause_row(engine)["kind"], "auth")


class T6Resume(Base):
    def test_t6_401_401_success_clears_pause_and_sends_one_resume(self):
        event = self.feed()
        engine = self.engine(Seq([auth(), auth(), None]))
        for _ in range(2):
            self.assertIsInstance(engine._step(), ProviderStep)
            self.age_pause(engine)
        finished = engine._step()
        self.assertEqual(finished["status"], "finished")
        self.assertIsNone(self.pause_row(engine))
        self.assertEqual(len(self.outbox("accepted sessions again")), 1)
        self.assertEqual(len(self.outbox(SIGN_IN)), 1)
        with Store(self.home) as store:
            self.assertEqual(store.event_pending(), [])


if __name__ == "__main__":
    unittest.main()
