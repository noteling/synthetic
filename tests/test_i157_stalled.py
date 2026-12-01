"""#157: a message pending on a ROUTED channel that never drains was never flagged.

Origin: Codex event-0b3e8d98 (12-01): his home had 7 messages pending 34-35 h on codex-desktop plus 112 over 48 h,
all grey. P0 (reviews/i157/P0) found two more gaps: only the newest Store.STUCK_ITEMS rows were exported and
judged, so older problems behind 5 newer messages vanished; and an unrouted message stopped being a problem at
48 h. Rulings (Codex event-dca6db37): problems counted over every row at any age; stalled = pending on a routed
channel for the operator-only runtime key stuck_flag_hours (default 24 h, the same for every channel, neutral
wording); visibility only, no resend, no state change.
"""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from synthetics import doctor, lookout, runtime, sharedstatus
from synthetics.store import Store
from tests import test_lookout as TL

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
CH = [{"id": "codex-desktop", "routes": ["codex-desktop"]}, {"id": "fieldpost", "routes": ["codex-manager"]}]


def _row(n, to, hours, uncertain=False):
    row = {"id": "message-%032x" % n, "to": to, "kind": "message", "deliveries": [],
           "created_at": (NOW - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    if uncertain:
        row["channel_states"] = {"fieldpost": {"state": "uncertain"}}
    return row


def _manager_like():
    rows = [_row(i, "codex-desktop", 34 + i / 7) for i in range(7)]            # 7 pending 34-35 h, routed pull
    rows += [_row(100 + i, "codex-manager", 0.3 + i / 60) for i in range(5)]   # 5 newer, routed, ~20 min
    rows += [_row(200 + i, "codex-desktop", 49 + i) for i in range(111)]       # 111 routed > 48 h
    rows += [_row(999, "nobody", 60)]                                          # 1 unrouted > 48 h
    return rows


class StoreProblemTests(unittest.TestCase):
    def test_T1_problems_count_every_row_not_only_the_newest_five(self):
        r = Store.outbox_stuck_from(_manager_like(), CH, NOW)
        self.assertEqual((r["count"], r["older_than_48h"], len(r["items"])), (12, 112, 5))  # listing unchanged
        p = r["problems"]
        self.assertEqual((p["stalled"], p["no_route"], p["uncertain"]), (7 + 111, 1, 0))
        self.assertEqual(p["stalled_after_hours"], 24.0)
        self.assertEqual(p["oldest"]["id"], "message-%032x" % 310)  # 159 h, the oldest problem row
        self.assertEqual(p["oldest_minutes"], 159 * 60)
        self.assertEqual([i["problem"] for i in r["items"]], [None] * 5)  # 20-min routed rows just wait
        self.assertEqual(len(r["problem_rows"]), 119)

    def test_T2_unrouted_and_uncertain_are_problems_at_any_age(self):
        uncertain = _row(5, "codex-manager", 70, uncertain=True)
        r = Store.outbox_stuck_from([_row(1, "nobody", 60), uncertain], CH, NOW)
        self.assertEqual((r["count"], r["older_than_48h"]), (0, 2))
        self.assertEqual((r["problems"]["no_route"], r["problems"]["uncertain"], r["problems"]["stalled"]), (1, 1, 0))

    def test_T3_threshold_boundary_23h_waits_24h_is_stalled(self):
        r = Store.outbox_stuck_from([_row(1, "codex-desktop", 23.9), _row(2, "codex-desktop", 24)], CH, NOW)
        self.assertEqual({i["id"][-1]: i["problem"] for i in r["items"]}, {"1": None, "2": "stalled"})
        self.assertEqual(r["problems"]["stalled"], 1)
        r = Store.outbox_stuck_from([_row(3, "codex-desktop", 3)], CH, NOW, flag_hours=2)
        self.assertEqual(r["problems"]["stalled"], 1)


class SettingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_T4_operator_key_is_honoured_and_a_bad_value_never_hides_the_flag(self):
        self.assertEqual(runtime.stuck_flag_hours(self.home), 24.0)
        (self.home / runtime.CONFIG_FILE).write_text(json.dumps({"stuck_flag_hours": 2}))
        self.assertEqual(runtime.stuck_flag_hours(self.home), 2.0)
        (self.home / runtime.STATE_FILE).write_text(json.dumps({"policy": {}, "effective": {"stuck_flag_hours": 6}}))
        self.assertEqual(runtime.stuck_flag_hours(self.home), 6.0)  # the running worker's effective value wins
        for bad in (0.5, 5000, "x", True):
            (self.home / runtime.STATE_FILE).write_text(json.dumps({"policy": {}, "effective": {"stuck_flag_hours": bad}}))
            self.assertEqual(runtime.stuck_flag_hours(self.home), 24.0, bad)
        store = Store(self.home / "h")
        try:
            store.initialize("Me", "tester")
            (store.home / runtime.CONFIG_FILE).write_text(json.dumps({"stuck_flag_hours": 1}))
            store.message_send("someone", "x", key="m")
            later = datetime.now(timezone.utc) + timedelta(hours=2)
            self.assertEqual(store.outbox_stuck(now=later)["problems"]["stalled_after_hours"], 1.0)
        finally:
            store.close()

    def test_T5_key_is_operator_only_never_self_service(self):
        self.assertNotIn("stuck_flag_hours", runtime.SELF_SERVICE)
        self.assertEqual(runtime.parse_assignments(["stuck_flag_hours=12"]), {"stuck_flag_hours": 12.0})
        with self.assertRaises(ValueError):
            runtime.check_self_service({"stuck_flag_hours": 720.0}, {"budget": 1.0, "daily_limit": 0.0}, {"budget": 1.0})
        with self.assertRaises(ValueError):
            runtime._optional("stuck_flag_hours", 0)
        prompt = (Path(runtime.__file__).parent / "prompts" / "employee.md").read_text(encoding="utf-8")
        self.assertIn("including `stalled` ones a routed channel has not picked up", prompt)  # P4: report once
        self.assertIn("rather than resending it", prompt)


class ExportAndStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.store = Store(self.home)
        self.store.initialize("Me", "tester")
        self.store.channel_register("fieldpost", Store.credential_hash("k" * 40), ["fieldpost"], "test",
                                    routes=["boss"])

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_T6_status_export_carries_problems_and_oldest_without_body(self):
        self.store.message_send("boss", "STALLED-BODY-SENTINEL", key="m1")
        later = datetime.now(timezone.utc) + timedelta(hours=30)
        value = sharedstatus.build(self.store, now=later)
        stuck = value["outbox_stuck"]
        self.assertEqual((stuck["problems"]["stalled"], stuck["problems"]["no_route"]), (1, 0))
        self.assertEqual(set(stuck["problems"]["oldest"]), set(sharedstatus.STUCK_KEYS))
        self.assertEqual(stuck["items"][0]["problem"], "stalled")
        self.assertNotIn("STALLED-BODY-SENTINEL", json.dumps(value))
        snapshot = self.store.outbox_stuck(now=later)
        self.assertNotIn("problem_rows", snapshot)
        self.assertEqual(snapshot["problems"]["stalled"], 1)

    def _rows(self):
        db = sqlite3.connect(str(self.home / "state.sqlite3"))
        try:
            return [tuple(r) for r in db.execute("SELECT * FROM messages ORDER BY rowid")]
        finally:
            db.close()

    def test_T9_visibility_only_rows_byte_identical_and_nothing_queued(self):
        self.store.message_send("boss", "a", key="m1")
        self.store.message_send("nobody", "b", key="m2")
        before = self._rows()
        later = datetime.now(timezone.utc) + timedelta(hours=60)
        self.store.outbox_stuck(now=later)
        self.store.context()
        sharedstatus.build(self.store, now=later)
        doctor.diagnose(self.home, launchd=lambda label: (False, None), now=later)
        self.assertEqual(self._rows(), before)
        self.assertEqual(len(self.store.outbox_list()), 2)

    def test_T10_doctor_warns_stalled_and_unroutable_past_48h(self):
        self.store.message_send("boss", "a", key="m1")
        self.store.message_send("nobody", "b", key="m2")
        report = doctor.diagnose(self.home, launchd=lambda label: (False, None),
                                 now=datetime.now(timezone.utc) + timedelta(hours=60))
        codes = {f["code"]: f for f in report["findings"] if f["level"] == "warning"}
        self.assertIn("outbox_stalled", codes)
        self.assertIn("after 24 h", codes["outbox_stalled"]["detail"])
        self.assertIn("nobody", codes["outbox_unroutable"]["detail"])
        self.assertEqual((report["outbox"]["problems"]["stalled"], report["outbox"]["problems"]["no_route"]), (1, 1))


class LookoutStalledTests(TL.OverviewTests):
    def _write(self, rows):
        r = Store.outbox_stuck_from(rows, CH, NOW)
        value = dict(count=r["count"], older_than_48h=r["older_than_48h"],
                     items=[{k: i.get(k) for k in sharedstatus.STUCK_KEYS} for i in r["items"]],
                     problems=sharedstatus._problems(r["problems"]))
        self.write_manager(outbox_stuck=value)

    def test_T7_stalled_and_hidden_problems_reach_overview_and_details(self):
        self._write(_manager_like())
        overview, details = self.get("/")[1], self.get("/e/manager")[1]
        self.assertIn("<h2>Problems</h2>", overview)
        self.assertIn("<a href='/e/manager#outbox'>Codex has 118 messages that a channel has not picked up yet "
                      "after 24 h (oldest 6d 15h).</a>", overview)
        self.assertIn("<a href='/e/manager#outbox'>Codex has 1 message that no channel can deliver.</a>", overview)
        self.assertNotIn("at least", overview)
        self.assertIn("<p id='outbox' class='bad'>Outbox: 1 with no channel for the address; 118 not picked up yet "
                      "after 24 h (oldest 6d 15h). Visibility only: nothing is resent.</p>", details)
        self.assertIn("message-%032x" % 310, details)  # oldest problem row in the drill-down
        self.assertIn("(oldest problem)", details)
        self.assertIn("included in the problem counts", details)
        # an uncertain row behind 5 newer messages (previously never exported, so never judged)
        rows = [_row(100 + i, "codex-manager", 0.3 + i / 60) for i in range(5)]
        rows.append(_row(7, "codex-manager", 2, uncertain=True))
        self._write(rows)
        self.assertIn("Codex has 1 message whose delivery was not confirmed.", self.get("/")[1])

    def test_T8_young_routed_waits_stay_muted_and_old_status_keeps_old_lines(self):
        self._write([_row(1, "codex-desktop", 20)])
        overview, details = self.get("/")[1], self.get("/e/manager")[1]
        self.assertNotIn("<h2>Problems</h2>", overview)
        self.assertIn("<p id='outbox' class='muted'>Outbox: 1 message(s) waiting on a routed channel, none for "
                      "24 h yet.</p>", details)
        # status.json written before #157 (no `problems`): today's lines, no crash, no stalled line
        self.stuck({"routed_by": ["codex-desktop"], "age_minutes": 34 * 60})
        overview, details = self.get("/")[1], self.get("/e/manager")[1]
        self.assertNotIn("<h2>Problems</h2>", overview)
        self.assertIn("<p id='outbox' class='muted'>Outbox: 1 message(s) stuck over 10 minutes; 0 of the newest 1",
                      details)


def load_tests(loader, tests, pattern):
    """Only this module's own tests (LookoutStalledTests reuses test_lookout's fixture, not its tests)."""
    suite = unittest.TestSuite()
    for cls in (StoreProblemTests, SettingTests, ExportAndStateTests, LookoutStalledTests):
        for name in sorted(n for n in vars(cls) if n.startswith("test_")):
            suite.addTest(cls(name))
    return suite


if __name__ == "__main__":
    unittest.main()
