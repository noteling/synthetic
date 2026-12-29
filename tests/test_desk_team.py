import json
import os
import unittest
from unittest.mock import patch

from synthetics import capture, sharedstatus
from synthetics.store import Store
from tests import test_desk_upload_http as fixture


class Team(unittest.TestCase):
    setUp = fixture.Upload.setUp
    request = fixture.Upload.request

    def rows(self, **updates):
        status = sharedstatus.read(self.home)
        status.update(updates)
        sharedstatus.path(self.home).write_text(json.dumps(status))
        code, _, body = self.request("GET", "/api/v1/inbox", cookie=self.cookie)
        self.assertEqual(code, 200)
        return json.loads(body).get("team", [])

    def live(self):
        (self.home / "worker.lock").write_text(str(os.getpid()))

    def test_pin(self):
        other = self.root / "other"
        with Store(other) as store:
            store.initialize("Other", "maintainer")
            capture.write_humans(other, dict(default_human="human", senders=["human"]))
            sharedstatus.write(store)
        self.assertEqual([(r["employee_id"], r["employee"]) for r in self.rows()], [(self.employee, "Fern")])
        # A different status may arrive after homes() has selected the pin.
        with patch("synthetics.lookout.liveness", return_value=dict(
                status=dict(employee="employee-substitute", name="Not Fern", session={}))):
            self.assertEqual(self.rows(), [])
        self.assertEqual(self.rows(employee="employee-substitute"), [])

    def test_unknown(self):
        self.live()
        for usage in (None, {"day": "2000-01-01", "runs": 0, "unknown_cost_runs": 0, "cost_usd": 0}):
            self.assertEqual(self.rows(session={}, usage_today=usage), [
                dict(employee_id=self.employee, employee="Fern", state="unknown", reason=None, today=None, health="unknown")])

    def test_next_check(self):
        self.live()
        works = [dict(status="waiting", wake_at=w) for w in (
            "2099-01-02T00:00:00Z", "2098-12-31T20:01:02.123456-05:00", "2001-01-01T00:00:00Z")]
        self.assertEqual(self.rows(works=works)[0].get("next_check"), "2099-01-01T01:01:02.123456Z")
        self.assertNotIn("next_check", self.rows(questions_open=[dict(to="human", id="q")])[0])

    def test_states(self):
        self.live()
        def check(state, reason, **fields):
            self.assertEqual([(r["state"], r["reason"]) for r in self.rows(**fields)], [(state, reason)])
        work = dict(status="waiting", title="work-secret", waiting_for="question-secret")
        check("waiting", None, works=[work])
        check("waiting", "Next check 09:00 UTC", works=[dict(work, wake_at="2099-01-01T09:00:00Z")])
        check("waiting", None, works=[work], questions_open=[dict(to="employee-secret")])
        check("blocked", "Waiting on you", questions_open=[dict(to="human", id="question-secret")])
        check("working", None, session=dict(state="running", paused=None))
        check("blocked", "Daily limit reached", session=dict(state="idle", paused=dict(reason="daily_limit")))
        check("blocked", "Paused", session=dict(state="idle", paused=dict(reason="work-secret")))
        with patch("synthetics.lookout._alive", return_value=False):
            check("blocked", "Worker down", session=dict(state="running"))

    def test_full_day(self):
        with Store(self.home) as store:
            for i in range(12):
                store.run_finish(store.run_begin()["id"], "test", cost=None if i else 1.5)
            sharedstatus.write(store)
            today = store.usage()["today"]
        self.assertEqual([r["today"] for r in self.rows()], [dict(
            runs=12, unknown_cost_runs=11, cost_usd=1.5, window_start=today["day"]+"T00:00:00Z")])

    def test_health(self):
        company = self.home.parent / "company"
        company.mkdir(exist_ok=True)
        log = company / "log.jsonl"

        def record(n, kind):
            with log.open("a") as f:
                print(json.dumps(dict(seq=n, id=str(n), kind=kind, at="now", author="operator",
                                      body=dict(id=self.employee, kind="employee"))), file=f)

        def check(expected, **changes):
            with self.subTest(expected=expected, changes=changes):
                self.assertEqual(self.rows(**changes)[0].get("health"), expected)

        check("unknown")
        self.live()
        runtime = self.home / "runtime.state.json"
        record(1, "person")
        check("unknown")
        runtime.write_text(json.dumps(dict(pid=os.getpid(), started_at="2020-01-01T00:00:00Z")))
        original = sharedstatus.read(self.home)
        check("up")
        check("up", session=dict(state="running", paused=None))
        for date in (None, "2001-01-01T00:00:00Z", "2099-01-01T00:00:00Z"):
            check("unknown", written_at=date)
        check("unknown", written_at=original["written_at"], works=None)
        check("unknown", works=[], outbox_stuck={})
        for problem in ("no_route", "uncertain", "stalled"):
            counts = dict(no_route=0, uncertain=0, stalled=0)
            counts[problem] = 1
            check("route", outbox_stuck=dict(problems=counts))
        check("quarantine", works=[dict(routine=dict(quarantined=True))])
        check("paused", session=dict(state="running", paused=dict(reason="manual")))
        check("limit", session=dict(state="idle", paused=dict(reason="daily_limit")))
        with patch("synthetics.lookout._alive", return_value=False):
            check("down")
            record(2, "retire")
            check("retired")
        runtime.write_text(json.dumps(dict(pid=os.getpid(), started_at="2020-01-01")))
        check("retired")  # Even a broken worker timestamp cannot hide retirement.

    def test_health_without_roster_entry(self):
        """A plain `setup` lists nobody in the company roster (Desk newcomer trial, 2026-12-29)."""
        log = self.home.parent / "company" / "log.jsonl"
        self.live()
        (self.home / "runtime.state.json").write_text(json.dumps(dict(pid=os.getpid(), started_at="2020-01-01T00:00:00Z")))

        def row(n, event, **body):
            return json.dumps(dict(seq=n, id=str(n), kind=event, at="now", author="operator", body=body)) + "\n"

        def check(expected, data=None):
            with self.subTest(expected=expected, data=data):
                if data is not None:
                    log.write_bytes(data if isinstance(data, bytes) else data.encode())
                self.assertEqual(self.rows()[0].get("health"), expected)

        self.assertFalse(log.exists())
        check("up")
        with patch("synthetics.lookout._alive", return_value=False):
            check("down")
        log.parent.mkdir(exist_ok=True)
        check("up")
        check("up", "")
        other, me = row(1, "person", id="employee-other", kind="employee"), row(2, "person", id=self.employee, kind="employee")
        check("up", other)
        check("unknown", row(1, "person", id=self.employee, kind="system"))
        check("retired", me + row(3, "retire", id=self.employee))
        # A damaged log may hide this person, or that they are retired. Whoever it still lists keeps their state.
        for damage in ("{broken\n", "[]\n", "3\n", "{}\n", row(3, "person"), b"\xff\n"):
            check("unknown", other.encode() + (damage if isinstance(damage, bytes) else damage.encode()))
        check("up", me + "{broken\n")
        check("retired", me + row(3, "retire", id=self.employee) + "{broken\n")
        log.unlink()
        log.mkdir()  # There, but it can't be read.
        check("unknown")
        log.rmdir()
        check("up")
        with patch("synthetics.remoteproject.is_company", return_value=True):
            check("unknown")  # Its roster is on the server.
