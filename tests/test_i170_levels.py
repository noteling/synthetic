"""#170 message levels: urgent | normal (default) | background (Codex GO event-23178683, scope pm-8bbb2823).

background = the r0 FYI: stored and delivered like any input, but it starts no session of its own until it is
BACKGROUND_MAX_DELAY_SECONDS old; every session takes pending background inputs along, after urgent and normal ones.
r1 GO (event-bc974057): an answer, to an open or a late (closed) question, is stored urgent with level_sent and an
audit row; runtime failure/refusal/revert and engine pause/stop notices are urgent; only the applied receipt is
background.
"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from synthetics import contextbudget, lookout, runtime, sharedstatus
from synthetics import store as store_module
from synthetics.cli import main
from synthetics.engine import Engine
from synthetics.mcp import METHODS
from synthetics.store import Store

KEY = b"k" * 32


class Brain:
    def __init__(self, action=None):
        self.action = action
        self.contexts = []

    def run(self, context):
        self.contexts.append(context)
        if self.action:
            self.action(context)
        return SimpleNamespace(summary="Work session ended.", cost=0.01)


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        with Store(self.home) as store:
            self.me = store.initialize("Vesper", "maintainer")["id"]
            store.entity_put("david", "David", "person")
            store.channel_register("test-chan", Store.credential_hash(KEY), ["manual"], "test")

    def feed(self, body, level=None, sender="codex-manager", **kw):
        with Store(self.home) as store:
            return store.feed(sender, body, level=level, **kw)

    def age(self, event_id, seconds):
        """Make an input older (recipient receipt time) without waiting."""
        with Store(self.home) as store:
            row = store.db.execute("SELECT data FROM events WHERE id=?", (event_id,)).fetchone()
            data = json.loads(row["data"])
            then = datetime.now(timezone.utc) - timedelta(seconds=seconds)
            data["created_at"] = then.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            store.db.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(data), event_id))
            store.db.commit()

    def step(self, brain=None):
        brain = brain or Brain()
        result = Engine(self.home, brain)._step()
        return brain, result

    def last_run(self):
        with Store(self.home) as store:
            return store.run_list(1)[0]


class T1Send(Base):
    def test_level_on_outbox_row_default_absent_conflict_and_refusal(self):
        with Store(self.home) as store:
            plain = store.message_send("codex-manager", "hi", key="a")
            self.assertNotIn("level", plain)
            back = store.message_send("codex-manager", "fyi", key="b", level="background")
            self.assertEqual(back["level"], "background")
            urgent = store.message_send("codex-manager", "broken", key="c", level="urgent")
            self.assertEqual(urgent["level"], "urgent")
            same = store.message_send("codex-manager", "hi", key="a", level="normal")  # normal == absent
            self.assertEqual(same["id"], plain["id"])
            self.assertEqual(store.message_send("codex-manager", "fyi", key="b", level="background")["id"], back["id"])
            with self.assertRaises(ValueError):
                store.message_send("codex-manager", "fyi", key="b")  # same key, other level: conflict
            with self.assertRaisesRegex(ValueError, "level must be"):
                store.message_send("codex-manager", "x", key="d", level="low")
            with self.assertRaisesRegex(ValueError, "messages only"):
                store._send("codex-manager", "q?", None, "e", True, level="background")
            rows = {m["id"]: m for m in store.outbox_list()}
            self.assertEqual(rows[back["id"]]["level"], "background")
            self.assertNotIn("level", rows[plain["id"]])

    def test_mcp_schema_and_cli_level(self):
        schema = METHODS["message_send"]["inputSchema"]["properties"]["level"]
        self.assertEqual(schema["enum"], ["urgent", "normal", "background"])
        self.assertNotIn("level", METHODS["question_ask"]["inputSchema"]["properties"])
        out = io.StringIO()
        with redirect_stdout(out):
            main(["--home", str(self.home), "send", "codex-manager", "note", "--key", "cli1", "--level", "background"])
        self.assertEqual(json.loads(out.getvalue())["level"], "background")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = main(["--home", str(self.home), "send", "codex-manager", "q", "--key", "cli2", "--question",
                         "--level", "urgent"])
        self.assertNotEqual(code, 0)
        self.assertIn("--level applies to messages only", err.getvalue())


class T2Admission(Base):
    def test_background_alone_starts_no_session_and_is_stored(self):
        event = self.feed("receipt", level="background")
        self.assertEqual(event["level"], "background")
        brain, result = self.step()
        self.assertIsNone(result)
        self.assertEqual(brain.contexts, [])
        with Store(self.home) as store:
            self.assertEqual([e["id"] for e in store.event_pending()], [event["id"]])  # never dropped
            self.assertEqual(store.background_pending()["count"], 1)

    def test_feed_level_is_validated_and_in_the_idempotency_payload(self):
        with Store(self.home) as store:
            with self.assertRaisesRegex(ValueError, "level must be"):
                store.feed("codex-manager", "x", level="loud")
            first = store.feed("codex-manager", "x", external_id="m1", level="background")
            self.assertEqual(store.feed("codex-manager", "x", external_id="m1", level="background")["id"], first["id"])
            with self.assertRaises(ValueError):
                store.feed("codex-manager", "x", external_id="m1")
            plain = store.feed("codex-manager", "y", external_id="m2", level="normal")
            self.assertNotIn("level", plain)


class T3T4Order(Base):
    def test_one_session_carries_all_urgent_first_then_normal_then_background(self):
        back = self.feed("status", level="background")
        normal = self.feed("please look")
        urgent = self.feed("build failed", level="urgent")
        brain, result = self.step()
        self.assertIsNotNone(result)
        events = brain.contexts[0]["events"]
        self.assertEqual([e["id"] for e in events], [urgent["id"], normal["id"], back["id"]])
        run = self.last_run()
        self.assertEqual(run["levels"], {"urgent": 1, "normal": 1, "background": 1})
        self.assertEqual(run["woke_by"], "urgent")
        self.assertEqual(brain.contexts[0]["background"]["in_this_session"], 1)

    def test_background_never_pushes_waking_inputs_out_of_the_batch(self):
        backs = [self.feed("b%d" % i, level="background") for i in range(60)]
        normals = [self.feed("n%d" % i) for i in range(10)]
        urgent = self.feed("u", level="urgent")
        brain, _ = self.step()
        ids = [e["id"] for e in brain.contexts[0]["events"]]
        self.assertEqual(len(ids), 50)
        self.assertEqual(ids[0], urgent["id"])
        self.assertEqual(ids[1:11], [e["id"] for e in normals])
        self.assertEqual(ids[11:], [e["id"] for e in backs[:39]])
        block = brain.contexts[0]["background"]
        self.assertEqual((block["in_this_session"], block["still_pending"], block["max_delay_minutes"]), (39, 21, 240))
        self.assertIsNotNone(block["oldest_pending_at"])
        self.assertEqual(self.last_run()["woke_by"], "urgent")

    def test_named_event_ids_are_captured_urgent_first(self):
        normal = self.feed("n")
        urgent = self.feed("u", level="urgent")
        with Store(self.home) as store:
            run = store.run_begin(event_ids=[normal["id"], urgent["id"]])
        self.assertEqual(run["event_ids"], [urgent["id"], normal["id"]])

    def test_no_background_block_when_none(self):
        self.feed("hello")
        brain, _ = self.step()
        self.assertNotIn("background", brain.contexts[0])
        self.assertEqual(self.last_run()["woke_by"], "normal")


class T5MaxDelay(Base):
    def test_aged_background_starts_a_session_that_takes_every_pending_one(self):
        old = self.feed("old", level="background")
        young = self.feed("young", level="background")
        self.age(old["id"], store_module.BACKGROUND_MAX_DELAY_SECONDS - 60)
        self.assertIsNone(self.step()[1])
        self.age(old["id"], store_module.BACKGROUND_MAX_DELAY_SECONDS)
        brain, result = self.step()
        self.assertIsNotNone(result)
        self.assertEqual([e["id"] for e in brain.contexts[0]["events"]], [old["id"], young["id"]])
        self.assertEqual(self.last_run()["woke_by"], "background")
        self.assertEqual(store_module.BACKGROUND_MAX_DELAY_SECONDS, 4 * 3600)


class T6Answers(Base):
    """T14 (r1 U1): an answer is urgent whatever the sender chose; level_sent and event.level_upgraded keep the
    sender's choice. Late answers too (Store.feed late_answer, CLI feed, Telegram)."""

    def ask(self, key="q1", to="codex-manager"):
        with Store(self.home) as store:
            work = store.work_put("needs an answer")
            question = store.question_ask(to, "Which?", work_id=work["id"], key=key)
            store.question_routed(question["id"], to, "test")
            return question

    def upgrades(self):
        with Store(self.home) as store:
            return [r for r in store.audit_list(100) if r["action"] == "event.level_upgraded"]

    def test_background_answer_is_stored_urgent_audited_and_wakes(self):
        question = self.ask()
        event = self.feed("This one.", level="background", reply_to=question["id"])
        self.assertEqual((event["level"], event["level_sent"]), ("urgent", "background"))
        with Store(self.home) as store:
            self.assertEqual(store.question_list()[0]["status"], "answered")
        audit = self.upgrades()
        self.assertEqual(audit[0]["record_id"], event["id"])
        self.assertEqual(audit[0]["data"], {"from": "background", "to": "urgent", "reason": "answer",
                                            "question": question["id"]})
        brain, result = self.step()
        self.assertIsNotNone(result)
        self.assertEqual(self.last_run()["woke_by"], "urgent")

    def test_normal_answer_is_urgent_and_an_urgent_one_is_not_rewritten(self):
        first = self.feed("Yes.", reply_to=self.ask("q1")["id"])
        self.assertEqual((first["level"], first["level_sent"]), ("urgent", "normal"))
        second = self.feed("No.", level="urgent", reply_to=self.ask("q2")["id"])
        self.assertEqual(second["level"], "urgent")
        self.assertNotIn("level_sent", second)
        self.assertEqual([r["record_id"] for r in self.upgrades()], [first["id"]])

    def test_late_answer_is_urgent_only_when_store_confirms_it(self):
        question = self.ask()
        with Store(self.home) as store:
            store.question_close(question["id"], "not needed")
        late = self.feed("Late yes.", level="background", late_answer=question["id"], external_id="l1")
        self.assertEqual((late["level"], late["level_sent"]), ("urgent", "background"))
        self.assertEqual(self.upgrades()[0]["data"]["reason"], "late_answer")
        # someone else's "late answer" is not one: the sender's level stands, nothing audited
        other = self.feed("Not mine.", level="background", sender="rowan", late_answer=question["id"],
                          external_id="l2")
        self.assertEqual(other["level"], "background")
        self.assertNotIn("level_sent", other)
        self.assertEqual(len(self.upgrades()), 1)

    def test_cli_feed_late_reply_is_urgent(self):
        question = self.ask(to="david")
        with Store(self.home) as store:
            store.question_close(question["id"], "not needed")
        out = io.StringIO()
        with redirect_stdout(out):
            main(["--home", str(self.home), "feed", "late words", "--from", "david", "--reply-to", question["id"]])
        event = json.loads(out.getvalue())
        self.assertEqual((event["level"], event["level_sent"]), ("urgent", "normal"))
        self.assertEqual(event["late_reply"]["question_id"], question["id"])

    def test_telegram_late_reply_is_urgent(self):
        from synthetics.telegram import TelegramChannelState, UpdateProcessor
        question = self.ask(to="david")
        with Store(self.home) as store:
            store.question_close(question["id"], "not needed")
            state = TelegramChannelState(self.home / "telegram.state.json")
            state.bot_id, state.paired, state.bound_user_id, state.bound_chat_id = 7, True, 42, 42
            state.add_question_mapping(301, question["id"])
            m = dict(message_id=501, date=1764600001, chat=dict(id=42, type="private"), text="late yes",
                     reply_to_message=dict(message_id=301), **{"from": dict(id=42, is_bot=False)})
            result = UpdateProcessor(state, "david").process(dict(update_id=1, message=m), store)
            event = store._get("events", result["event_id"])
        self.assertEqual(result["late_question"], question["id"])
        self.assertEqual((event["level"], event["level_sent"]), ("urgent", "normal"))


class T7WorkRef(Base):
    def waiting(self):
        with Store(self.home) as store:
            return store.work_put("waits", status="waiting", waiting_for="Codex's PR")

    def test_authenticated_background_ref_wakes_its_work(self):
        work = self.waiting()
        self.feed("PR merged", level="background", recipient_work_id=work["id"], credential=KEY, source="manual")
        brain, result = self.step()
        self.assertIsNotNone(result)
        self.assertEqual(len(brain.contexts[0]["events"]), 1)
        self.assertEqual(self.last_run()["woke_by"], "work")

    def test_unauthenticated_background_ref_starts_nothing(self):
        work = self.waiting()
        self.feed("PR merged", level="background", recipient_work_id=work["id"])
        self.assertIsNone(self.step()[1])


class T8Receipts(Base):
    def notify(self, status):
        fake = SimpleNamespace(effective={"limit_notify": "codex-manager"}, _send=runtime.Controller._send)
        record = {"id": "runtime-%s" % status, "origin": "delegated", "requested_by": "codex-manager"}
        with Store(self.home) as store:
            store.routed_by = lambda to: ["test-chan"]  # a routed address, so the notice is queued
            runtime.Controller._notify(fake, store, record, status, "Runtime request %s." % status,
                                       requester_only=status == "applied")
            return [m for m in store.outbox_list() if m["body"] == "Runtime request %s." % status]

    def test_applied_is_background_every_failure_is_urgent(self):
        applied = self.notify("applied")
        self.assertEqual([m.get("level") for m in applied], ["background"])
        failed = self.notify("failed")
        self.assertEqual([m.get("level") for m in failed], ["urgent"])  # limit_notify == requester: one notice


class T15Notices(Base):
    """r1 U2: the engine's own pause and stop notices are urgent (the runtime sets it; no sender chooses)."""

    def levels(self):
        with Store(self.home) as store:
            return [m.get("level") for m in store.outbox_list()]

    def test_daily_limit_and_failure_pauses_are_urgent(self):
        engine = Engine(self.home, Brain(), limit_notify="codex-manager")
        with Store(self.home) as store:
            engine._notify_pause(store, {"reason": "daily_limit", "day": "2026-12-02", "limit_usd": 1.0,
                                         "cost_usd": 2.0, "unknown_cost_runs": 0})
            engine._notify_pause(store, {"reason": "failures", "run_id": "run-" + "a" * 32})
        self.assertEqual(self.levels(), ["urgent", "urgent"])

    def test_worker_stop_alert_is_urgent(self):
        from synthetics import cli
        with redirect_stderr(io.StringIO()):
            cli._queue_stop_alert(self.home, "boom", 3, "codex-manager")
        self.assertEqual(self.levels(), ["urgent"])


class T13Capture(Base):
    """T13 (r1, with Codex's addition): an aged background input that is the only input wakes the home, woke_by
    background; a young one does not."""

    def test_aged_background_alone_wakes_with_woke_by_background(self):
        event = self.feed("fyi", level="background")
        self.assertIsNone(self.step()[1])
        self.age(event["id"], store_module.BACKGROUND_MAX_DELAY_SECONDS)
        brain, result = self.step()
        self.assertIsNotNone(result)
        self.assertEqual([e["id"] for e in brain.contexts[0]["events"]], [event["id"]])
        run = self.last_run()
        self.assertEqual(run["woke_by"], "background")
        self.assertEqual(run["levels"], {"urgent": 0, "normal": 0, "background": 1})


class T15ProviderNotices(__import__("tests.test_i98_engine", fromlist=["Base"]).Base):
    """r1 U2: the provider pause notice and the sign-in notice are urgent."""

    def levels(self):
        with Store(self.home) as store:
            return [("refused a session" in m["body"], m.get("level")) for m in store.outbox_list()]

    def test_quota_pause_notice_is_urgent(self):
        from tests.test_i98_engine import Seq, quota
        self.feed()
        self.engine(Seq([quota()]))._step()
        self.assertEqual(self.levels(), [(True, "urgent")])

    def test_sign_in_notice_is_urgent(self):
        from tests.test_i98_engine import Seq
        from tests.test_i138_auth import auth
        self.feed()
        self.engine(Seq([auth()]))._step()
        self.assertEqual([level for _, level in self.levels()], ["urgent"])


class T9Visibility(Base):
    def test_status_json_lookout_words_and_idle_rewrite_on_change(self):
        engine = Engine(self.home, Brain())
        self.assertIsNone(engine._step())
        self.assertEqual(sharedstatus.read(self.home)["background_pending"], {"count": 0, "oldest_at": None})
        before = (self.home / "shared" / "status.json").stat().st_mtime_ns
        self.assertIsNone(engine._step())  # unchanged count: no rewrite
        self.assertEqual((self.home / "shared" / "status.json").stat().st_mtime_ns, before)
        event = self.feed("fyi", level="background")
        self.assertIsNone(engine._step())
        status = sharedstatus.read(self.home)
        self.assertEqual(status["background_pending"], {"count": 1, "oldest_at": event["created_at"]})
        now = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00")) + timedelta(minutes=75)
        self.assertEqual(lookout._background_words(status, now), " — Background unread 1 (oldest 1h 15m)")
        self.assertEqual(lookout._background_words({"background_pending": {"count": 0}}, now), "")
        self.assertEqual(lookout._background_words({}, now), "")


class T10Pause(Base):
    def test_aged_background_cannot_bypass_daily_limit(self):
        self.check_waking_background(aged=True)

    def test_unreadable_background_receipt_cannot_bypass_daily_limit(self):
        self.check_waking_background(aged=False)

    def check_waking_background(self, *, aged):
        engine = Engine(self.home, Brain())
        engine.pause_state = lambda store: {"reason": "daily_limit", "day": "2026-12-02", "limit_usd": 1.0,
                                            "cost_usd": 2.0, "unknown_cost_runs": 0}
        # Isolate the level gate from sender authorization.
        engine._admissible_during_limit = lambda event, cfg: True
        back = self.feed("fyi", level="background")
        if aged:
            self.age(back["id"], 14401)
        with Store(self.home) as store:
            if not aged:
                store.db.execute("UPDATE events SET data=? WHERE id=?",
                                 (json.dumps(dict(back, created_at="bad")), back["id"]))
                store.db.commit()
            self.assertTrue(store.event_wakes(store.event_pending()[0]))

        self.assertIsNone(engine._step())
        normal = self.feed("allowed sender")
        engine._step()
        self.assertEqual(self.last_run()["event_ids"], [normal["id"]])
        with Store(self.home) as store:
            pending = store.event_pending()
            self.assertEqual([e["id"] for e in pending], [back["id"]])
            self.assertTrue(store.event_wakes(pending[0]))

    def test_background_never_admitted_during_a_daily_limit_pause(self):
        engine = Engine(self.home, Brain())
        engine.pause_state = lambda store: {"reason": "daily_limit", "day": "2026-12-02", "limit_usd": 1.0,
                                            "cost_usd": 2.0, "unknown_cost_runs": 0}
        engine._admissible_during_limit = lambda event, cfg: True
        back = self.feed("fyi", level="background")
        self.assertIsNone(engine._step())
        normal = self.feed("allowed sender")
        engine._step()
        run = self.last_run()
        self.assertEqual(run["event_ids"], [normal["id"]])
        with Store(self.home) as store:
            self.assertIn(back["id"], [e["id"] for e in store.event_pending()])


def body(n, seed):
    return (seed + " ") * (n // (len(seed) + 1))


class Q3Heads(unittest.TestCase):
    """Codex Q3: over the events cap, background bodies go to the floor first, then normal, urgent last."""

    def full(self):
        events = [dict(id="event-b%d" % i, body=body(8000, "back%d" % i), level="background") for i in range(2)]
        events += [dict(id="event-n%d" % i, body=body(6000, "norm%d" % i)) for i in range(2)]
        events += [dict(id="event-u0", body=body(7000, "urg"), level="urgent")]
        return dict(events=events)

    def test_background_headed_first_then_normal_then_urgent(self):
        full = self.full()
        floor, top = contextbudget.EVENT_HEAD_FLOOR_BYTES, contextbudget.EVENT_BODY_BYTES
        stage1 = {"background": floor, "normal": top, "urgent": top}
        room = contextbudget._events_layer_bytes(full, stage1)
        heads, fit = contextbudget._fit_heads(full, room)
        self.assertEqual(heads, stage1)
        self.assertEqual(fit["heads"], stage1)
        self.assertFalse(fit["at_floor"])
        # Less room: normal bodies shrink, urgent stays whole.
        heads, fit = contextbudget._fit_heads(full, room - 3000)
        self.assertEqual((heads["background"], heads["urgent"]), (floor, top))
        self.assertTrue(floor < heads["normal"] < top)
        # Even less: normal at the floor, urgent shrinks last.
        stage3 = {"background": floor, "normal": floor, "urgent": floor}
        room3 = contextbudget._events_layer_bytes(full, dict(stage3, urgent=4000))
        heads, fit = contextbudget._fit_heads(full, room3)
        self.assertEqual((heads["background"], heads["normal"]), (floor, floor))
        self.assertTrue(4000 <= heads["urgent"] < top)
        # Nothing fits: everything at the floor.
        heads, fit = contextbudget._fit_heads(full, 100)
        self.assertEqual(heads, stage3)
        self.assertTrue(fit["at_floor"])

    def test_normal_only_inputs_keep_the_common_head(self):
        full = dict(events=[dict(id="event-n%d" % i, body=body(9000, "n%d" % i)) for i in range(3)])
        room = contextbudget._events_layer_bytes(full, 4000)
        heads, fit = contextbudget._fit_heads(full, room)
        self.assertIsInstance(heads, int)
        self.assertNotIn("heads", fit)
        self.assertTrue(4000 <= heads < contextbudget.EVENT_BODY_BYTES)


if __name__ == "__main__":
    unittest.main()
