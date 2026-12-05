"""Now v2, telemetry S6b: engine failure_kind and Lantern contract 2 (employee.health, run.ended failure).

Design: reviews/telemetry/nowv2/P0.md r0 (Vesper), Codex GO event-5c1f82b1 (Q2 limits, Q3 engine field, Q6 config
gate; F1 Lantern half: an empty or non-numeric pid is alive=null). Temp homes only. Lines are validated with the
telemetry server's v2 contract module (tests/fixtures/telemetry_contract_v2.py, pinned by sha256 from the S6a
build of noteling/synthetics-telemetry PR #6, head 745af05f).
"""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

from synthetics import lantern
from synthetics.brain import BrainError, ClaudeBrain, ProviderUnavailable
from synthetics.codexbrain import CodexBrain
from synthetics.engine import Engine, WorkerLock
from synthetics import store as store_module
from synthetics.store import Store
from tests.test_lantern import CODEX, NOW, Base, FakeIngest

FIXTURE2 = Path(__file__).resolve().parent / "fixtures" / "telemetry_contract_v2.py"
CONTRACT2_SHA256 = "a83e5cb40ce89be2735b8db9dd2fefb7932ad23cc87ba859dfa910ebfd9663ba"


def load_contract2():
    data = FIXTURE2.read_bytes()
    if hashlib.sha256(data).hexdigest() != CONTRACT2_SHA256:
        raise AssertionError("pinned telemetry v2 contract changed: %s" % FIXTURE2)
    spec = importlib.util.spec_from_file_location("telemetry_contract_v2", str(FIXTURE2))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


contract2 = load_contract2()
TS = "2026-12-04T11:50:00Z"


# ---------------------------------------------------------------------------------------------------------
# E1: the engine records a closed failure class, never matched from text

class E1Brains(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "employee"
        self.home.mkdir()

    def script(self, name, body, header="#!/usr/bin/env python3\n"):
        path = Path(self.tmp.name) / name
        path.write_text(header + body)
        path.chmod(0o700)
        return str(path)

    def test_e1_claude_timeout_is_timeout_on_both_output_paths(self):
        sleeper = self.script("fake-claude", "import sys, time\nsys.stdin.read()\ntime.sleep(10)\n")
        for stream in (False, True):
            with self.subTest(stream_output=stream):
                with self.assertRaises(BrainError) as raised:
                    ClaudeBrain(self.home, executable=sleeper, timeout=0.3, stream_output=stream).run({})
                self.assertIn("exceeded", str(raised.exception))
                self.assertEqual(raised.exception.failure_kind, "timeout")

    def test_e1_codex_timeout_is_timeout(self):
        fake = self.script("fake-codex", "import json,os,sys\n"
                           "if sys.argv[-2:] == ['login', 'status']:\n"
                           " print('Logged in using ChatGPT'); raise SystemExit(0)\n"
                           "sys.stdin.read()\nimport time\ntime.sleep(10)\n", header="#!" + sys.executable + "\n")
        with self.assertRaises(BrainError) as raised:
            CodexBrain(self.home, executable=fake, timeout=0.3).run({})
        self.assertIn("exceeded", str(raised.exception))
        self.assertEqual(raised.exception.failure_kind, "timeout")

    def test_e1_other_failures_have_no_kind(self):
        bad = self.script("fake-claude", "print('{\"result\": \"x\", \"is_error\": true}')\n")
        with self.assertRaises(BrainError) as raised:
            ClaudeBrain(self.home, executable=bad).run({})
        self.assertIsNone(raised.exception.failure_kind)
        self.assertIsNone(ProviderUnavailable("refused", kind="quota").failure_kind)
        self.assertIsNone(BrainError("exceeded 60.0 seconds").failure_kind)  # text never makes a class


class E1Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        with Store(self.home) as store:
            store.initialize("Rowan", "Maintainer")

    def fail(self, **kw):
        with Store(self.home) as store:
            run = store.run_begin()
            return store.run_fail(run["id"], "boom", **kw)

    def test_e1_run_fail_stores_only_known_kinds(self):
        self.assertEqual(getattr(store_module, "RUN_FAILURE_KINDS", None), ("timeout", "slept"))  # gap 12-05
        self.assertEqual(self.fail(failure_kind="timeout")["failure_kind"], "timeout")
        for value in (None, "bogus", "", 3, ["timeout"]):
            with self.subTest(value=value):
                self.assertNotIn("failure_kind", self.fail(failure_kind=value))
        self.assertNotIn("failure_kind", self.fail())

    def engine_run(self, error):
        class Raising:
            def run(self, context):
                raise error
        with Store(self.home) as store:
            store.feed("david", "hello")
        try:
            Engine(self.home, Raising()).run(max_turns=1)
        except BrainError:
            pass
        with Store(self.home) as store:
            return [r for r in store._all("runs") if r.get("status") == "failed"][-1]

    def test_e1_engine_stores_the_brain_failure_kind(self):
        run = self.engine_run(BrainError("Claude session exceeded 1.0 seconds", failure_kind="timeout"))
        self.assertEqual(run["failure_kind"], "timeout")

    def test_e1_engine_other_error_stores_none(self):
        run = self.engine_run(BrainError("Claude session exceeded 1.0 seconds"))
        self.assertNotIn("failure_kind", run)


# ---------------------------------------------------------------------------------------------------------
# Lantern contract 2

class V2(Base):
    def setUp(self):
        super().setUp()
        self.ingest = FakeIngest(contract2)

    def config2(self, **over):
        self.write_config(contract=2, **over)

    def health(self):
        return sorted(self.ingest.of_type("employee.health"), key=lambda e: e["id"])


class L1Allowlist(V2):
    def test_l1_allowlists_match_the_v2_contract(self):
        self.assertEqual(set(lantern.OUTPUT_ALLOWLIST_V2), set(contract2.DATA_SCHEMAS_V2))
        for etype, keys in lantern.OUTPUT_ALLOWLIST_V2.items():
            missing = set(contract2.DATA_SCHEMAS_V2[etype]) - keys
            self.assertTrue(keys <= set(contract2.DATA_SCHEMAS_V2[etype]), etype)
            self.assertEqual(missing, {"assigned_by"} if etype == "work.upsert" else set(), etype)
        self.assertEqual(lantern.PAUSED_KEYS, set(contract2.PAUSED))
        self.assertEqual(lantern.OUTPUT_ALLOWLIST, lantern.ALLOWLISTS[1])  # v1 unchanged

    def test_l1_health_envelope_keys_and_no_text(self):
        store, emp = self.make_home()
        self.config2()
        self.once()
        (event,) = self.health()
        self.assertEqual(event["v"], 2)
        self.assertEqual(set(event["data"]), lantern.OUTPUT_ALLOWLIST_V2["employee.health"])
        self.assertEqual(self.state(emp)["rejected_total"], 0)
        for key, value in event["data"].items():  # counts, enums, booleans and times only
            if isinstance(value, str):
                self.assertTrue(lantern.TS_RE.match(value) or value in ("pid", "none"), (key, value))


class L2Liveness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve() / "home"
        self.home.mkdir()

    def lock(self, text):
        (self.home / "worker.lock").write_text(text)

    def spawn(self, *argv):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"] + list(argv))
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and "time.sleep" not in lantern._ps_command(proc.pid):
            time.sleep(0.05)
        return proc

    def test_l2_no_lock_file_is_false(self):
        self.assertEqual(lantern.liveness(self.home), (False, "none"))

    def test_l2_f1_empty_or_non_numeric_pid_is_null(self):
        for text in ("", "  \n", "abc", "12x", "-5", "0", "99999999999"):
            with self.subTest(text=text):
                self.lock(text)
                self.assertEqual(lantern.liveness(self.home), (None, "none"))

    def test_l2_dead_pid_is_false(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        self.lock(str(proc.pid))
        self.assertEqual(lantern.liveness(self.home), (False, "pid"))

    def test_l2_foreign_command_is_false(self):
        proc = self.spawn("-m", "synthetics", "--home", str(self.home) + "-other", "serve")
        self.lock(str(proc.pid))
        self.assertEqual(lantern.liveness(self.home), (False, "pid"))
        proc2 = self.spawn("-m", "synthetics", "--home", str(self.home), "status")
        self.lock(str(proc2.pid))
        self.assertEqual(lantern.liveness(self.home), (False, "pid"))

    def test_l2_matching_worker_command_is_true(self):
        proc = self.spawn("-m", "synthetics", "--home", str(self.home), "serve", "--poll", "2")
        self.lock("%d" % proc.pid)
        self.assertEqual(lantern.liveness(self.home), (True, "pid"))

    def test_l2_eperm_or_ps_failure_is_null(self):
        self.lock("4242")
        self.assertEqual(lantern.liveness(self.home, kill=mock.Mock(side_effect=PermissionError())), (None, "pid"))
        boom = mock.Mock(side_effect=subprocess.TimeoutExpired("ps", 5))
        self.assertEqual(lantern.liveness(self.home, kill=mock.Mock(), ps=boom), (None, "pid"))
        # the pid ended between kill(0) and ps: no command line -> not alive
        self.assertEqual(lantern.liveness(self.home, kill=mock.Mock(), ps=lambda pid: ""), (False, "pid"))

    def test_l2_probe_never_locks(self):
        self.lock(str(os.getpid()))
        taken = []

        def ps(pid):  # while Lantern is probing, a starting worker must still get its lock
            lock = WorkerLock(self.home)
            lock.__enter__()
            taken.append(True)
            lock.__exit__(None, None, None)
            return "python -m synthetics --home %s serve" % self.home
        self.assertEqual(lantern.liveness(self.home, ps=ps), (True, "pid"))
        self.assertEqual(taken, [True])


class L3Inbox(V2):
    def pending(self, store, now=NOW):
        # parity with the engine's start gate (store.event_waking): admissible and waking at ``now``
        rows = [json.loads(r[0]) for r in store.db.execute("SELECT data FROM events WHERE processed_run IS NULL")]
        return [e for e in rows if not store.admission_held(e) and store.event_wakes(e, now)]

    def inbox_sql(self, emp, now=NOW):
        conn = lantern.sqlro.connect_ro(Path(self.homes[emp]["home"]) / "state.sqlite3")
        self.addCleanup(conn.close)
        return conn.execute(lantern.QUERIES["inbox"], (lantern.background_cutoff(now),)).fetchone()

    def background_at(self, store, eid, created):
        store.db.execute("INSERT INTO events(id, data) VALUES (?, ?)", (eid, json.dumps({
            "id": eid, "kind": "message", "level": "background", "created_at": store_module.timestamp(created)})))
        store.db.commit()

    def test_l3_aged_background_counts_past_the_delay(self):
        # Codex flag c ruling (12-04): a background input older than BACKGROUND_MAX_DELAY_SECONDS wakes a
        # session, so it is pending; one younger than that is not.
        delay = timedelta(seconds=store_module.BACKGROUND_MAX_DELAY_SECONDS)
        self.assertEqual(lantern.BACKGROUND_MAX_DELAY_SECONDS, store_module.BACKGROUND_MAX_DELAY_SECONDS)
        store, emp = self.make_home()
        old = NOW - delay - timedelta(minutes=1)
        self.background_at(store, "event-bg-old", old)
        self.background_at(store, "event-bg-young", NOW - delay + timedelta(minutes=1))
        expected = self.pending(store)
        self.assertEqual([e["id"] for e in expected], ["event-bg-old"])
        count, oldest = self.inbox_sql(emp)
        self.assertEqual((count, oldest), (1, store_module.timestamp(old)))
        self.config2()
        self.once()
        data = self.health()[0]["data"]
        self.assertEqual((data["inbox_pending"], data["inbox_oldest_at"]), (1, lantern._ts(oldest)))

    def test_l3_background_without_stamp_counts(self):
        # store.event_wakes: an unreadable stamp never parks an input
        store, emp = self.make_home()
        store.db.execute("INSERT INTO events(id, data) VALUES (?, ?)", ("event-bg-nostamp", json.dumps({
            "id": "event-bg-nostamp", "kind": "message", "level": "background"})))
        store.db.commit()
        self.assertEqual([e["id"] for e in self.pending(store)], ["event-bg-nostamp"])
        self.assertEqual(self.inbox_sql(emp), (1, None))

    def test_l3_background_boundary_matches_event_wakes(self):
        # exactly at the delay the engine wakes (age >= delay); a microsecond younger it does not
        delay = timedelta(seconds=store_module.BACKGROUND_MAX_DELAY_SECONDS)
        store, emp = self.make_home()
        self.background_at(store, "event-bg-edge", NOW - delay)
        self.background_at(store, "event-bg-under", NOW - delay + timedelta(microseconds=1))
        self.assertEqual([e["id"] for e in self.pending(store)], ["event-bg-edge"])
        self.assertEqual(self.inbox_sql(emp)[0], 1)

    def test_l3_counts_waking_inputs_only(self):
        store, emp = self.make_home()
        store.feed(CODEX, "normal one", external_id="n1")
        store.feed(CODEX, "urgent one", external_id="u1", level="urgent")
        # a fresh background input (younger than the delay at NOW) is not pending; store.feed would stamp the
        # wall clock, so the stamp is set relative to the test's NOW
        self.background_at(store, "event-bg-fresh", NOW - timedelta(minutes=1))
        # a routine that is quarantined and one that is waiting: their work_due inputs are held
        for wid, status, quarantine in (("work-held1", "ready", {"at": TS}), ("work-held2", "waiting", None),
                                        ("work-live", "ready", None)):
            store.db.execute("INSERT INTO works(id, data) VALUES (?, ?)", (wid, json.dumps({
                "id": wid, "title": wid, "status": status, "routine": {"kind": "dream", "quarantine": quarantine}})))
            store.db.execute("INSERT INTO events(id, data) VALUES (?, ?)", ("event-due-" + wid, json.dumps({
                "id": "event-due-" + wid, "kind": "work_due", "work_id": wid, "created_at": store_module.timestamp(NOW - timedelta(hours=1))})))
        store.db.execute("INSERT INTO events(id, data, processed_run) VALUES (?, ?, ?)", ("event-done", json.dumps({
            "id": "event-done", "kind": "message", "created_at": "2026-12-01T00:00:00Z"}), "run-x"))
        store.db.commit()
        expected = self.pending(store)
        self.assertEqual(len(expected), 3)  # normal, urgent, work-live's work_due
        count, oldest = self.inbox_sql(emp)
        self.assertEqual(count, 3)
        self.assertEqual(oldest, min(e["created_at"] for e in expected))
        self.config2()
        self.once()
        data = self.health()[0]["data"]
        self.assertEqual((data["inbox_pending"], data["inbox_oldest_at"]), (3, lantern._ts(oldest)))

    def test_l3_empty_inbox(self):
        store, emp = self.make_home()
        self.config2()
        self.once()
        data = self.health()[0]["data"]
        self.assertEqual((data["inbox_pending"], data["inbox_oldest_at"]), (0, None))

    def test_l3_query_reads_only_count_and_oldest(self):
        sql = lantern.QUERIES["inbox"]
        self.assertTrue(sql.startswith("SELECT COUNT(*), MIN(json_extract(e.data, '$.created_at')) FROM events"))
        self.assertNotIn("body", sql)


class L4Status(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        (self.home / "shared").mkdir()

    def status(self, paused, raw=None):
        (self.home / "shared" / "status.json").write_text(raw if raw is not None else json.dumps(
            {"session": {"state": "idle", "paused": paused}, "works": [{"title": "BODY-CANARY"}]}))
        return lantern.paused_of(self.home)

    def test_l4_only_reason_kind_until(self):
        got = self.status({"reason": "provider_unavailable", "kind": "quota", "next_try_at": TS, "run_id": "run-1",
                           "attempts": 2, "cost_usd": 3.5, "day": "2026-12-04"})
        self.assertEqual(got, {"reason": "provider", "kind": "quota", "until": TS})
        self.assertEqual(self.status({"reason": "daily_limit", "day": "2026-12-04", "limit_usd": 5, "cost_usd": 6}),
                         {"reason": "daily_limit", "kind": None, "until": None})
        self.assertEqual(self.status({"reason": "recent_failures", "run_id": "run-2"}),
                         {"reason": "recent_failures", "kind": None, "until": None})
        self.assertEqual(self.status({"reason": "host_slept", "kind": "slept", "next_try_at": "not a time"}),
                         {"reason": "host_slept", "kind": "slept", "until": None})

    def test_l4_unknown_reason_is_other_and_unknown_kind_dropped(self):
        self.assertEqual(self.status({"reason": "SECRET-REASON", "kind": "SECRET-KIND"}),
                         {"reason": "other", "kind": None, "until": None})

    def test_l4_no_pause_missing_or_bad_file_is_null(self):
        self.assertIsNone(self.status(None))
        self.assertIsNone(self.status({"reason": ""}))
        self.assertIsNone(self.status(None, raw="{not json"))
        self.assertIsNone(self.status(None, raw="[]"))
        (self.home / "shared" / "status.json").unlink()
        self.assertIsNone(lantern.paused_of(self.home))

    def test_l4_pause_reaches_the_envelope(self):
        case = V2("run")
        case.setUp()
        self.addCleanup(case.doCleanups)
        store, emp = case.make_home()
        home = Path(case.homes[emp]["home"])
        (home / "shared").mkdir(exist_ok=True)
        (home / "shared" / "status.json").write_text(json.dumps({"session": {"paused": {
            "reason": "provider_unavailable", "kind": "outage", "next_try_at": TS}}}))
        case.config2()
        case.once()
        paused = case.health()[0]["data"]["paused"]
        self.assertEqual(paused, {"reason": "provider", "kind": "outage", "until": contract2.normalize_ts(TS)})


class L5Failure(V2):
    def test_l5_mapping(self):
        f = lantern.failure_class
        self.assertIsNone(f("finished", None, None))
        self.assertIsNone(f("interrupted", None, "timeout"))
        self.assertEqual(f("failed", "quota", None), "provider_quota")
        self.assertEqual(f("failed", "outage", None), "provider_outage")
        self.assertEqual(f("failed", "auth", None), "provider_auth")
        self.assertEqual(f("failed", "slept", None), "host_slept")
        self.assertEqual(f("failed", "mystery", "timeout"), "error")
        self.assertEqual(f("failed", None, "timeout"), "timeout")
        self.assertEqual(f("failed", None, None), "error")
        self.assertEqual(f("failed", None, "bogus"), "error")
        self.assertEqual(set(lantern.PROVIDER_FAILURES.values()) | set(lantern.RUN_FAILURES.values()) | {"error"},
                         set(contract2.FAILURES))

    def test_l5_runs_end_to_end(self):
        store, emp = self.make_home()
        runs = {}
        for name, kw in (("quota", {"provider": {"kind": "quota", "status": 429}}),
                         ("timeout", {"failure_kind": "timeout"}), ("plain", {})):
            run = store.run_begin()
            store.run_fail(run["id"], "ERROR-TEXT-CANARY", **kw)
            runs[run["id"]] = name
        ok = store.run_begin()
        store.run_finish(ok["id"], "done", cost=0.1)
        runs[ok["id"]] = "finished"
        self.config2()
        self.once()
        got = {e["data"]["run_id"]: e["data"]["failure"] for e in self.ingest.of_type("run.ended")}
        self.assertEqual({runs[k]: v for k, v in got.items()},
                         {"quota": "provider_quota", "timeout": "timeout", "plain": "error", "finished": None})
        self.assertEqual(self.state(emp)["rejected_total"], 0)
        self.assertNotIn(b"ERROR-TEXT-CANARY", self.ingest.sent_bytes())


class L6Cadence(V2):
    def ids(self):
        return [e["id"] for e in self.health()]

    def test_l6_on_change_or_every_two_minutes(self):
        store, emp = self.make_home()
        self.config2()
        self.once(NOW)
        self.assertEqual(len(self.ids()), 1)
        self.once(NOW + timedelta(seconds=30))                  # same minute: never twice
        self.once(NOW + timedelta(minutes=1))                   # unchanged, under 2 min
        self.assertEqual(len(self.ids()), 1)
        self.once(NOW + timedelta(minutes=2))                   # unchanged, 2 min since the last one
        self.assertEqual(len(self.ids()), 2)
        store.feed(CODEX, "new input", external_id="c1")
        self.once(NOW + timedelta(minutes=2, seconds=40))       # changed but the same minute as the last one
        self.assertEqual(len(self.ids()), 2)
        self.once(NOW + timedelta(minutes=3))                   # changed, new minute
        self.assertEqual(len(self.ids()), 3)
        self.assertEqual(self.health()[-1]["data"]["inbox_pending"], 1)
        self.assertEqual(self.state(emp)["rejected_total"], 0)

    def test_l6_same_minute_same_id_and_payload(self):
        store, emp = self.make_home()
        conn = lantern.sqlro.connect_ro(Path(self.homes[emp]["home"]) / "state.sqlite3")
        self.addCleanup(conn.close)
        exporter = lantern.Exporter(conn, emp, self.root, contract=2)
        a = exporter.health(self.homes[emp]["home"], NOW + timedelta(seconds=1))
        b = exporter.health(self.homes[emp]["home"], NOW + timedelta(seconds=59))
        self.assertEqual(a, b)
        self.assertEqual(a["id"], "%s:health:2026-12-04T12:00Z" % emp)

    def test_l6_failed_send_is_not_marked_sent(self):
        store, emp = self.make_home()
        self.config2()
        self.ingest.script = ["down"]
        self.once(NOW)
        self.assertIsNone(self.state(emp)["last_health"])
        self.once(NOW + timedelta(minutes=5))
        self.assertEqual(len(self.ids()), 1)
        self.assertEqual(self.state(emp)["last_health"]["minute"], "2026-12-04T12:05Z")


class L7Gate(V2):
    def build(self):
        store, emp = self.make_home()
        run = store.run_begin()
        store.run_fail(run["id"], "boom", failure_kind="timeout")
        return store, emp

    def test_l7_default_contract_1_sends_no_v2(self):
        store, emp = self.build()
        self.write_config()
        self.once()
        events = list(self.ingest.events.values())
        self.assertTrue(events)
        self.assertEqual({e["v"] for e in events}, {1})
        self.assertEqual(self.health(), [])
        self.assertNotIn(b'"failure"', self.ingest.sent_bytes())
        self.assertNotIn(b"employee.health", self.ingest.sent_bytes())

    def test_l7_contract_2_sends_v2_for_every_type(self):
        store, emp = self.build()
        self.config2()
        self.once()
        events = list(self.ingest.events.values())
        self.assertEqual({e["v"] for e in events}, {2})
        self.assertEqual({e["type"] for e in events}, {"employee.seen", "run.started", "run.ended",
                                                      "employee.health"})
        self.assertEqual(self.ingest.of_type("run.ended")[0]["data"]["failure"], "timeout")
        self.assertEqual(self.state(emp)["rejected_total"], 0)

    def test_l7_bad_contract_value_is_refused(self):
        self.make_home()
        for value in (3, 0, True, "2", None):
            with self.subTest(value=value):
                self.write_config(contract=value)
                with self.assertRaises(lantern.LanternError) as raised:
                    lantern.load_config(self.root)
                self.assertEqual(raised.exception.code, "config_invalid")

    def test_l7_v1_server_rejects_v2_lines(self):
        from tests.test_lantern import contract as contract1
        self.ingest = FakeIngest(contract1)
        store, emp = self.build()
        self.config2()
        self.once()
        self.assertEqual(self.ingest.events, {})
        self.assertGreater(self.state(emp)["rejected_total"], 0)


if __name__ == "__main__":
    unittest.main()
