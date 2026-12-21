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
                dict(employee_id=self.employee, employee="Fern", state="unknown", reason=None, today=None)])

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
