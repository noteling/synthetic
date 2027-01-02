"""#392: Restart, Raise today's limit and Start connection from Desk. Disposable homes; launchd is always fake."""
import json
import os
import sqlite3
import subprocess
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from synthetics import answer_desk as desk, desk_contract, desk_fix, engine, install, service, sharedstatus
from synthetics.store import Store
from tests import test_desk_upload_http as fixture

DEAD = 2 ** 22 + 12345  # above macOS and Linux default PID ranges


class Base(unittest.TestCase):
    request = fixture.Upload.request

    def setUp(self):
        fixture.Upload.setUp(self)
        user = self.root / "user"
        env = patch.dict(os.environ, {"HOME": str(user)})
        env.start()
        self.addCleanup(env.stop)
        self.launchctl = []
        self.job = 0  # launchctl print: 0 loaded, 113 not loaded
        self.sessions = ""
        self.starts = True
        for mock in (patch.object(subprocess, "run", self.run_command),
                     patch.object(service, "_launchctl", self.control),
                     patch.object(desk_fix, "START_WAIT", 0.3),
                     # In this process, so the fakes above hold. test_child covers the real one.
                     patch.object(desk.ChatBinding, "call", self.call)):
            mock.start()
            self.addCleanup(mock.stop)
        self.label = install.worker_label({"id": self.employee})
        self.plist = service.write_launch_agent(self.label, ["/usr/bin/false", "--home", str(self.home)], self.root,
                                                self.home / "services")
        self.assertTrue(str(self.plist).startswith(str(user)))
        self.down()

    def call(self, _key, action, request=None, *, session=None, payload=None):
        return self.execute(action, request)

    def execute(self, action, request):
        try:
            return desk_contract.execute(dict(self.args, action=action, request=request))
        except desk_contract.ChannelError as exc:
            return dict(error=dict(code=exc.code))

    def run_command(self, args, **kwargs):
        if args[0] == "/bin/ps":
            return subprocess.CompletedProcess(args, 0, self.sessions, "")
        self.assertEqual(args[:2], ["/bin/launchctl", "print"])
        return subprocess.CompletedProcess(args, self.job, "state = not running", "")

    def control(self, args):
        self.launchctl.append(args)
        if self.starts is True:
            self.live()
        elif self.starts:
            raise self.starts

    def down(self):
        (self.home / "worker.lock").write_text(str(DEAD))
        self.runtime(DEAD)

    def live(self):
        (self.home / "worker.lock").write_text(str(os.getpid()))
        self.runtime(os.getpid())

    def runtime(self, pid, limit=10.0):
        (self.home / "runtime.state.json").write_text(json.dumps(dict(
            pid=pid, label=self.label, started_at="2020-01-01T00:00:00Z", policy={},
            effective=dict(daily_limit=limit))))

    def limit(self, spent=10.4, limit=10.0):
        """A live worker that has reached its limit."""
        self.live()
        self.runtime(os.getpid(), limit)
        with Store(self.home) as store:
            if spent:
                store.run_finish(store.run_begin()["id"], "test", cost=spent)
            total = store.usage()["today"]["cost_usd"]
            sharedstatus.write(store, paused=dict(reason="daily_limit", day=engine.utc_day(), limit_usd=limit,
                                                  cost_usd=total))

    def api(self, method, action, expected=200, data=None, **kwargs):
        if data is not None:
            kwargs.update(raw=json.dumps(data),
                          headers=dict(kwargs.get("headers", {}), **{"Content-Type": "application/json"}))
        kwargs.setdefault("cookie", self.cookie)
        status, _, body = self.request(method, "/api/v1/fix/%s/%s" % (self.employee, action), **kwargs)
        self.assertEqual(status, expected, body)
        return json.loads(body)

    def press(self, action, expected=200, shown=None):
        shown = shown or self.api("GET", action)
        return self.api("POST", action, expected, {k: shown[k] for k in ("nonce", "token", "seen")})

    def fixes(self):
        _, _, body = self.request("GET", "/api/v1/inbox", cookie=self.cookie)
        row, = json.loads(body)["team"]
        return row["health"], [f["action"] for f in row.get("fixes", [])]

    def log(self, action="desk.fix"):
        with Store(self.home) as store:
            return [json.loads(r["data"]) for r in store.db.execute(
                "SELECT data FROM audit WHERE action=? ORDER BY seq", (action,))]


class Fix(Base):
    def test_offered(self):
        self.assertEqual(self.fixes(), ("down", ["restart"]))
        _, _, body = self.request("GET", "/api/v1/inbox", cookie=self.cookie)
        self.assertEqual(json.loads(body)["team"][0]["fixes"],
                         [dict(action="restart", label="Restart", text="Fern isn’t running")])
        self.limit()
        self.assertEqual(self.fixes(), ("limit", ["raise_limit"]))
        engine.write_limit_override(self.home, date=engine.utc_day(), limit_usd=50.0)
        self.assertEqual(self.fixes(), ("limit", []))  # raised already; the light lags
        self.down()
        self.plist.unlink()
        self.assertEqual(self.fixes(), ("down", []))  # nothing here could start it

    def test_other_home(self):
        self.plist.unlink()
        service.write_launch_agent(self.label, ["/usr/bin/false", "--home", str(self.root)], self.root,
                                   self.home / "services")
        self.assertEqual(self.fixes(), ("down", []))

    def test_restart(self):
        for job, command in ((0, "kickstart"), (113, "bootstrap")):
            with self.subTest(command=command):
                self.job = job
                self.launchctl.clear()
                self.down()
                shown = self.api("GET", "restart")
                self.assertEqual((shown["title"], shown["confirm"]), ("Restart Fern?", "Restart"))
                self.assertEqual(self.launchctl, [])
                self.assertEqual(self.press("restart", shown=shown), dict(receipt="done", text="Fern is running again."))
                self.assertEqual([c[0] for c in self.launchctl], [command])
                self.assertNotIn("-k", self.launchctl[0])
                # A lost reply: the same click again finds it running.
                self.assertEqual(self.press("restart", shown=shown)["receipt"], "done")
                self.assertEqual(len(self.launchctl), 1)
        self.assertEqual([(r["stage"], r.get("outcome"), r["by"]) for r in self.log()],
                         [("requested", None, "human"), ("outcome", "confirmed", "human")] * 2)
        self.assertEqual([r["action"] for r in self.log("authority.owner")], ["worker.manage"] * 2)

    def test_restart_waits_for_a_session(self):
        with Store(self.home) as store:
            run = store.run_begin()["id"]
        shown = self.api("GET", "restart")  # the worker died and its session with it
        self.sessions = "claude --mcp-config {--run-id %s}" % run
        self.assertEqual(self.press("restart", 409, shown)["error"], "busy")
        self.assertEqual(self.api("GET", "restart", 409)["error"], "busy")
        self.assertEqual((self.launchctl, self.log()), ([], []))
        self.sessions = ""
        with Store(self.home) as store:
            store.run_fail(run, "gone")
            hold = store.worker_hold_acquire(dict(op="install", actor="owner"))
        self.assertEqual(self.press("restart", 409, shown)["error"], "busy")
        with Store(self.home) as store:
            store.worker_hold_release(hold["token"])
        self.assertEqual(self.press("restart", shown=shown)["receipt"], "done")

    def test_restart_says_when_its_python_is_gone(self):
        shown = self.api("GET", "restart")
        gone = str(self.root / "gone/python3")
        service.write_launch_agent(self.label, [gone, "--home", str(self.home)], self.root, self.home / "services")
        for said in (self.press("restart", 503, shown), self.api("GET", "restart", 503)):
            self.assertEqual(said["error"], "failed")
            self.assertIn("the Python it uses is no longer on this Mac: %s. Install that Python again" % gone, said["message"])
        self.assertEqual((self.launchctl, self.log()), ([], []))

    def test_restart_not_confirmed(self):
        self.starts = False
        self.assertEqual(self.press("restart")["receipt"], "unconfirmed")
        self.starts = subprocess.CalledProcessError(5, "launchctl")
        self.assertEqual(self.press("restart", 503)["error"], "failed")
        self.assertEqual([r["outcome"] for r in self.log() if r["stage"] == "outcome"], ["uncertain", "failed"])

    def test_restart_repeated_while_it_starts(self):
        shown = self.api("GET", "restart")
        self.starts = False
        self.press("restart", shown=shown)  # it acted, and its reply was lost
        # A starting worker takes its lock before it publishes its state.
        (self.home / "worker.lock").write_text(str(os.getpid()))
        self.assertEqual(self.press("restart", shown=shown)["receipt"], "unconfirmed")
        self.assertEqual(self.press("restart", 409, dict(shown, nonce="e" * 32, token=desk.csrf(
            self.cookie, "/api/v1/fix/%s/restart\n" % self.employee, "e" * 32)))["error"], "changed")
        self.live()
        self.assertEqual(self.press("restart", shown=shown)["receipt"], "done")
        self.assertEqual((len(self.launchctl), len(self.log())), (1, 2))

    def test_back_by_itself(self):
        shown = self.api("GET", "restart")
        self.live()
        self.assertEqual(self.press("restart", shown=shown), dict(receipt="done", text="Fern is running."))
        self.assertEqual((self.launchctl, self.log()), ([], []))

    def test_failed_start_repeated(self):
        shown = self.api("GET", "restart")
        self.starts = subprocess.CalledProcessError(5, "launchctl")
        for _ in range(2):
            self.assertEqual(self.press("restart", 503, shown)["error"], "failed")
        self.assertEqual(len(self.launchctl), 1)

    def test_raise_repeated_after_another_raise(self):
        self.limit()
        shown = self.api("GET", "raise_limit")
        self.press("raise_limit", shown=shown)
        engine.write_limit_override(self.home, date=engine.utc_day(), limit_usd=40.0)
        self.assertEqual(self.press("raise_limit", shown=shown), dict(
            receipt="done", text="This raised Fern’s limit to $16. The limit has changed again since then."))
        self.assertEqual(engine.read_limit_override(self.home)["limit_usd"], 40.0)

    def test_raise_repeated_while_the_first_finishes(self):
        self.limit()
        shown = self.api("GET", "raise_limit")
        plan = desk_fix._plan_raise

        def first_finishes(store, name):
            with patch.object(desk_fix, "_plan_raise", plan):
                desk_fix._raise(store, "human", shown["nonce"], shown["seen"])
            return plan(store, name)
        with patch.object(desk_fix, "_plan_raise", first_finishes):
            self.assertEqual(self.press("raise_limit", shown=shown)["receipt"], "done")
        self.assertEqual(len(self.log()), 2)

    def test_raise(self):
        self.limit()
        shown = self.api("GET", "raise_limit")
        self.assertEqual(shown["confirm"], "Raise to $16")  # 10.40 spent, plus half of 10, rounded up
        self.assertIn("Today’s limit is $10, and about $10.40 is used.", shown["text"])
        # The way Desk writes times everywhere else: 7:00 PM, never 19:00 or 07:00 PM.
        self.assertRegex(shown["text"], r"for today only\. It goes back to \$10 at (1[0-2]|[1-9]):[0-5][0-9] [AP]M\.$")
        self.assertEqual(engine.read_limit_override(self.home), {})
        for _ in range(2):  # and the same click after a lost reply
            self.assertEqual(self.press("raise_limit", shown=shown), dict(receipt="done", text="Fern’s limit is $16 for today."))
        saved = engine.read_limit_override(self.home)
        self.assertEqual((saved["date"], saved["limit_usd"], saved["set_by"]), (engine.utc_day(), 16.0, "human"))
        row = dict(action="raise_limit", by="human", day=engine.utc_day(), from_usd=10.0, to_usd=16.0)
        self.assertEqual(self.log(), [dict(row, stage="requested"), dict(row, stage="outcome", outcome="confirmed")])
        self.assertEqual([r["action"] for r in self.log("authority.owner")], ["limit.raise"])
        self.api("GET", "raise_limit", 409)  # no longer at the limit
        self.limit(6)
        self.assertEqual(self.api("GET", "raise_limit")["confirm"], "Raise to $22")  # 16.40 + 5

    def test_raise_only_what_was_shown(self):
        self.limit()
        shown = self.api("GET", "raise_limit")
        engine.write_limit_override(self.home, date=engine.utc_day(), limit_usd=10.2)
        self.assertEqual(self.press("raise_limit", 409, shown)["error"], "changed")
        (self.home / "usage_limit.json").unlink()
        with patch.object(desk_fix, "utc_day", return_value="2099-01-01"):
            self.press("raise_limit", 409, shown)
        self.api("POST", "raise_limit", 403, dict(nonce=shown["nonce"], token=shown["token"],
                                                 seen=shown["seen"].replace("16.0", "99.0")))
        # Shown yesterday, clicked today, and today's limit is used up as well.
        path, seen = "/api/v1/fix/%s/raise_limit" % self.employee, "2020-01-01 10.0 16.0"
        self.press("raise_limit", 409, dict(nonce=shown["nonce"], seen=seen,
                                            token=desk.csrf(self.cookie, path + "\n" + seen, shown["nonce"])))
        self.assertEqual((engine.read_limit_override(self.home), self.log()), ({}, []))
        # Two windows show the same raise. Only one of them counts.
        self.press("raise_limit", shown=shown)
        other = "e" * 32
        self.press("raise_limit", 409, dict(shown, nonce=other, token=desk.csrf(
            self.cookie, path + "\n" + shown["seen"], other)))
        self.assertEqual([r["stage"] for r in self.log()], ["requested", "outcome"])

    def test_yesterdays_raise_has_ended(self):
        self.limit()
        engine.write_limit_override(self.home, date="2020-01-01", limit_usd=50.0)
        self.assertEqual(self.fixes(), ("limit", ["raise_limit"]))

    def test_no_change_without_its_log(self):
        self.limit()
        shown = self.api("GET", "raise_limit")
        with patch.object(Store, "_audit", side_effect=OSError):
            self.press("raise_limit", 500, shown)
        self.assertEqual(engine.read_limit_override(self.home), {})
        saved = []

        def other_connection(*_args, **_kwargs):
            db = sqlite3.connect(str(self.home / "state.sqlite3"))
            saved.extend(json.loads(r[0]) for r in db.execute("SELECT data FROM audit WHERE action='desk.fix'"))
            db.close()
        with patch.object(desk_fix, "write_limit_override", other_connection):
            self.api("POST", "raise_limit", 200, {k: shown[k] for k in ("nonce", "token", "seen")})
        self.assertEqual([r["stage"] for r in saved], ["requested"])  # already safe before the limit changes
        self.down()
        shown = self.api("GET", "restart")
        with patch.object(Store, "audit_note", side_effect=OSError):
            self.press("restart", 500, shown)
        self.assertEqual(self.launchctl, [])

    def test_owner_only(self):
        shown = self.api("GET", "restart")
        good = {k: shown[k] for k in ("nonce", "token", "seen")}
        self.api("GET", "restart", 401, cookie=None)
        self.api("POST", "restart", 401, good, cookie="f" * 64)
        self.api("POST", "restart", 403, good, headers={"Origin": "http://evil.example"})
        self.api("POST", "restart", 403, dict(good, token="0" * 64))
        self.api("POST", "restart", 403, dict(good, seen="é"))
        self.api("POST", "raise_limit", 403, good)  # a token is for one button
        self.api("POST", "restart", 400, dict(good, extra="x"))
        self.api("GET", "remove", 404)
        path = "/api/v1/fix/employee-%s/restart" % ("0" * 32)
        self.assertEqual(self.request("GET", path, cookie=self.cookie)[0], 404)
        policy = self.home / "desk-chat.json"
        desk._write_private(policy, dict(json.loads(policy.read_bytes()), human="other"))
        self.api("POST", "restart", 403, good)
        self.assertEqual((self.launchctl, self.log()), ([], []))


class Stopped(Base):
    """Three failed sessions stop an employee. Only the owner's click lets it try again, and only after those three."""

    def failed(self, times=3, error="Claude CLI exited with status 1."):
        with Store(self.home) as store:
            for _ in range(times):
                run = store.run_begin()["id"]
                store.run_fail(run, error)
        return run

    def paused(self, run, reason="recent_failures"):
        """Its worker runs again, for example after the Mac restarted, and says why it does nothing."""
        self.live()
        with Store(self.home) as store:
            sharedstatus.write(store, paused=dict(reason=reason, run_id=run))

    def saved(self):
        return engine.read_limit_override(self.home)

    def stages(self):
        return [(r["action"], r["stage"], r.get("outcome"), r.get("cleared_run")) for r in self.log()]

    def serve(self, *errors):
        """The real worker loop, until its pause or the last of these sessions. Returns (sessions, pause reasons)."""
        brain, pauses, stop, answers = SimpleNamespace(sessions=0), [], threading.Event(), list(errors)

        def run(_context):
            brain.sessions += 1
            error = answers.pop(0)
            if not answers:
                stop.set()
            if error:
                raise engine.BrainError(error)
            return SimpleNamespace(summary="ok", cost=0.0)
        brain.run = run

        def update(value):
            if value["type"] == "paused":
                pauses.append(value["reason"])
                stop.set()
        for made_up in ("worker.lock", "runtime.state.json"):
            (self.home / made_up).unlink()
        with Store(self.home) as store:
            store.feed("human", "Are you there?")
        guard = threading.Timer(30, stop.set)
        guard.start()
        try:
            engine.Engine(self.home, brain, on_update=update, daily_limit=0).serve(0.01, 0.01, stop=stop)
        except engine.WorkerStopped:
            pauses.append("stopped")
        finally:
            guard.cancel()
            self.down()
        return brain.sessions, pauses

    def test_restart_lets_it_try_again(self):
        run = self.failed()
        shown = self.api("GET", "restart")
        self.assertEqual(shown["seen"], run)
        self.assertIn("Fern stopped because the last 3 sessions failed or were cut off. The last one said: “Claude CLI "
                      "exited with status 1.”", shown["text"])
        self.assertIn("If sessions keep failing, Fern stops again.", shown["text"])
        self.assertEqual(self.saved(), {})
        for _ in range(2):  # and the same click after a lost reply
            self.assertEqual(self.press("restart", shown=shown)["receipt"], "done")
        self.assertEqual(len(self.launchctl), 1)
        saved = self.saved()
        self.assertEqual((saved["resume_after_run"], saved["resumed_by"]), (run, "human"))
        self.assertNotIn("provider_resume_at", saved)  # a sign-in or quota pause keeps its own time
        self.assertEqual(self.stages(), [("restart", "requested", None, None), ("restart", "cleared", None, run),
                                         ("restart", "outcome", "confirmed", None)])
        self.assertEqual([r["action"] for r in self.log("authority.owner")], ["worker.manage", "limit.resume"])
        self.assertEqual(self.serve(None), (1, []))

    def test_only_a_click_ends_the_stop(self):
        self.failed()
        for _ in range(2):  # a crash, a Mac restart or a start in Terminal
            self.assertEqual(self.serve(None), (0, ["recent_failures"]))
        self.down()
        self.press("restart")
        self.assertEqual(self.serve("a", "b", "c"), (3, ["stopped"]))
        self.assertEqual(self.serve(None), (0, ["recent_failures"]))
        self.down()
        self.assertNotEqual(self.api("GET", "restart")["seen"], "")

    def test_resume_when_the_worker_runs_but_is_paused(self):
        run = self.failed()
        self.paused(run)
        self.assertEqual(self.fixes(), ("paused", ["try_again"]))
        _, _, body = self.request("GET", "/api/v1/inbox", cookie=self.cookie)
        self.assertEqual(json.loads(body)["team"][0]["fixes"],
                         [dict(action="try_again", label="Resume", text="Fern is paused after failed sessions")])
        shown = self.api("GET", "try_again")
        self.assertEqual((shown["title"], shown["confirm"], shown["seen"]), ("Let Fern try again?", "Resume", run))
        for _ in range(2):
            self.assertEqual(self.press("try_again", shown=shown), dict(receipt="done", text="Fern can try again."))
        self.assertEqual(self.saved()["resume_after_run"], run)
        self.assertNotIn("provider_resume_at", self.saved())
        self.assertEqual(self.stages(), [("try_again", "requested", None, None),
                                         ("try_again", "outcome", "confirmed", run)])
        self.assertEqual([r["action"] for r in self.log("authority.owner")], ["limit.resume"])
        self.assertEqual(self.launchctl, [])
        # The worker reads it at its next poll. Until then it still says "paused".
        self.assertEqual(self.fixes(), ("paused", []))
        self.assertEqual(self.api("GET", "try_again", 409)["error"], "changed")
        # It failed again since: the same old click must not say that all is well.
        self.paused(self.failed())
        self.assertEqual(self.press("try_again", shown=shown)["receipt"], "unconfirmed")
        self.assertEqual(self.saved()["resume_after_run"], run)

    def test_resume_only_for_this_pause(self):
        run = self.failed()
        for reason, named in (("provider_unavailable", run), ("host_slept", run), ("recent_failures", "run-" + "0" * 32)):
            with self.subTest(reason=reason):
                self.paused(named, reason)
                self.assertEqual(self.fixes(), ("paused", []))
                self.api("GET", "try_again", 409)
        self.paused(run)
        with Store(self.home) as store:
            store.run_finish(store.run_begin()["id"], "fine again", cost=0)
            sharedstatus.write(store, paused=dict(reason="recent_failures", run_id=run))
        self.assertEqual(self.fixes(), ("paused", []))
        self.assertEqual(self.saved(), {})

    def test_it_comes_back_while_the_question_is_open(self):
        run = self.failed()
        shown = self.api("GET", "restart")
        self.paused(run)
        for _ in range(2):
            answer = self.press("restart", shown=shown)
            self.assertEqual(answer["receipt"], "done")
        self.assertEqual(self.saved()["resume_after_run"], run)
        self.assertEqual(self.launchctl, [])
        self.assertEqual(self.stages()[-1], ("restart", "outcome", "confirmed", run))

    def test_it_comes_back_and_answers_honestly(self):
        self.failed()
        shown = self.api("GET", "restart")
        self.paused(shown["seen"])
        self.assertEqual(self.press("restart", shown=shown), dict(receipt="done", text="Fern can try again."))

    def test_another_stop_than_the_one_shown(self):
        nothing = self.api("GET", "restart")
        self.assertEqual(nothing["seen"], "")
        first = self.failed()
        self.assertEqual(self.press("restart", 409, nothing)["error"], "changed")  # it stopped after the question
        self.paused(first)
        self.assertEqual(self.press("restart", 409, nothing)["error"], "changed")
        resume = self.api("GET", "try_again")
        self.down()
        restart = self.api("GET", "restart")
        second = self.failed(1)
        self.assertEqual(self.press("restart", 409, restart)["error"], "changed")
        self.paused(second)
        self.assertEqual(self.press("try_again", 409, resume)["error"], "changed")
        self.assertEqual((self.saved(), self.log(), self.launchctl), ({}, [], []))

    def test_same_click_after_it_broke_off_before_the_write(self):
        run = self.failed()
        for action in ("restart", "try_again"):
            with self.subTest(action=action):
                if action == "try_again":
                    run = self.failed()
                    self.paused(run)
                before = self.saved().get("resume_after_run")
                shown = self.api("GET", action)
                with patch.object(desk_fix, "write_limit_override", side_effect=OSError):
                    self.press(action, 500, shown)
                self.assertEqual(self.saved().get("resume_after_run"), before)
                self.assertEqual(self.log()[-1]["stage"], "requested")
                self.assertEqual(self.press(action, shown=shown)["receipt"], "done")
                self.assertEqual(self.saved()["resume_after_run"], run)
        self.assertEqual(len(self.launchctl), 1)

    def cut_after_the_write(self, action, shown):
        """The stop is cleared on disk, but the log's row about it is rolled back."""
        write = desk_fix.write_limit_override

        def cut(*args, **kwargs):
            write(*args, **kwargs)
            raise OSError
        with patch.object(desk_fix, "write_limit_override", cut):
            self.press(action, 500, shown)
        self.assertEqual(self.saved()["resume_after_run"], shown["seen"])
        self.assertEqual([s[1] for s in self.stages()], ["requested"])

    def test_restart_cut_off_after_the_write(self):
        self.failed()
        shown = self.api("GET", "restart")
        self.cut_after_the_write("restart", shown)
        for _ in range(2):
            self.assertEqual(self.press("restart", shown=shown)["receipt"], "done")
        self.assertEqual(len(self.launchctl), 1)
        self.assertEqual(self.stages()[1:], [("restart", "outcome", "confirmed", None)])

    def test_restart_cut_off_before_the_start(self):
        for failures in (3, 0):  # and a plain restart, without a stop
            with self.subTest(failures=failures):
                self.down()
                if failures:
                    self.failed(failures)
                shown = self.api("GET", "restart")
                self.assertEqual(bool(shown["seen"]), bool(failures))
                self.launchctl.clear()
                with patch.object(install, "start_if_needed", side_effect=KeyError("cut")):
                    self.press("restart", 500, shown)
                for _ in range(2):
                    self.assertEqual(self.press("restart", shown=shown)["receipt"], "done")
                self.assertEqual(len(self.launchctl), 1)
                self.assertEqual(self.stages()[-1], ("restart", "outcome", "confirmed", None))

    def test_restart_cut_off_then_stopped_again(self):
        self.failed()
        shown = self.api("GET", "restart")
        with patch.object(install, "start_if_needed", side_effect=KeyError("cut")):
            self.press("restart", 500, shown)
        allowed = self.log("authority.owner")
        self.failed()  # started some other way: the old click covers only the failures it showed
        self.assertEqual(self.press("restart", shown=shown)["receipt"], "unconfirmed")
        self.assertEqual((self.saved()["resume_after_run"], self.launchctl), (shown["seen"], []))
        self.assertEqual(self.log("authority.owner"), allowed)

    def test_restart_cut_off_while_it_starts_some_other_way(self):
        self.failed()
        shown = self.api("GET", "restart")
        with patch.object(install, "start_if_needed", side_effect=KeyError("cut")):
            self.press("restart", 500, shown)
        # A starting worker takes its lock before it publishes its state.
        (self.home / "worker.lock").write_text(str(os.getpid()))
        self.assertEqual(self.press("restart", shown=shown)["receipt"], "unconfirmed")
        self.assertEqual(self.launchctl, [])

    def test_resume_cut_off_after_the_write(self):
        run = self.failed()
        self.paused(run)
        shown = self.api("GET", "try_again")
        self.cut_after_the_write("try_again", shown)
        for _ in range(2):
            self.assertEqual(self.press("try_again", shown=shown), dict(receipt="done", text="Fern can try again."))
        self.assertEqual(self.stages()[1:], [("try_again", "outcome", "confirmed", None)])
        self.paused(self.failed())
        self.assertEqual(self.press("try_again", shown=shown)["receipt"], "unconfirmed")
        self.assertEqual(self.saved()["resume_after_run"], run)

    def test_refused_without_a_trace_when_resumed_elsewhere(self):
        run = self.failed()
        shown = self.api("GET", "restart")
        engine.write_limit_override(self.home, resume_after_run=run)
        self.failed()
        self.assertEqual(self.press("restart", 409, shown)["error"], "changed")
        self.assertEqual((self.log(), self.launchctl), ([], []))

    def test_broke_off_and_failed_once_more(self):
        self.failed()
        shown = self.api("GET", "restart")
        with patch.object(desk_fix, "write_limit_override", side_effect=OSError):
            self.press("restart", 500, shown)
        self.failed(1)
        self.assertEqual(self.press("restart", 409, shown)["error"], "changed")
        self.assertEqual((self.saved(), self.launchctl), ({}, []))

    def test_it_fails_again_between_the_check_and_the_write(self):
        allow = desk_fix._allow_clear

        def another_failure(*args):
            self.failed(1)
            allow(*args)
        for action in ("restart", "try_again"):
            with self.subTest(action=action):
                run = self.failed()
                if action == "try_again":
                    self.paused(run)
                shown = self.api("GET", action)
                with patch.object(desk_fix, "_allow_clear", another_failure):
                    self.assertEqual(self.press(action, 409, shown)["error"], "changed")
                self.assertEqual(self.press(action, 409, shown)["error"], "changed")  # and the same click again
        self.assertEqual((self.saved(), self.launchctl), ({}, []))

    def test_two_windows(self):
        run = self.failed()
        shown = self.api("GET", "restart")
        self.press("restart", shown=shown)
        self.down()
        other = dict(shown, nonce="e" * 32, token=desk.csrf(
            self.cookie, "/api/v1/fix/%s/restart\n%s" % (self.employee, run), "e" * 32))
        self.assertEqual(self.press("restart", shown=other)["receipt"], "done")  # only the start is left to do
        self.assertEqual([s[1] for s in self.stages()].count("cleared"), 1)

    def test_start_refused_by_the_mac(self):
        run = self.failed()
        self.starts = subprocess.CalledProcessError(5, "launchctl")
        self.assertEqual(self.press("restart", 503)["error"], "failed")
        self.assertEqual(self.saved()["resume_after_run"], run)
        self.starts = True
        self.assertNotIn("stopped because", self.api("GET", "restart")["text"])
        self.assertEqual(self.press("restart")["receipt"], "done")

    def test_the_limit_and_this_keep_each_other(self):
        run = self.failed()
        self.paused(run)
        self.press("try_again")
        self.limit()
        self.press("raise_limit")
        self.assertEqual((self.saved()["resume_after_run"], self.saved()["limit_usd"]), (run, 16.0))
        run = self.failed()
        self.paused(run)
        self.press("try_again")
        self.assertEqual((self.saved()["resume_after_run"], self.saved()["limit_usd"]), (run, 16.0))

    def test_other_pauses_stay(self):
        self.failed()
        later = "2099-01-01T00:00:00Z"
        with Store(self.home) as store:
            store.db.execute("CREATE TABLE IF NOT EXISTS capture_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            store.db.execute("INSERT INTO capture_meta(k,v) VALUES (?,?)", (engine.PROVIDER_KEY, json.dumps(dict(
                kind="auth", run_id="run-x", next_try_at=later, updated_at="2020-01-01T00:00:00Z", attempts=1))))
            store.db.commit()
        self.press("restart")
        worker = engine.Engine(self.home, None, daily_limit=0)
        with Store(self.home) as store:
            pause = worker.pause_state(store)
        self.assertEqual((pause["reason"], pause["next_try_at"]), ("provider_unavailable", later))

    def test_hold_stays(self):
        self.failed()
        shown = self.api("GET", "restart")
        with Store(self.home) as store:
            store.worker_hold_acquire(dict(op="install", actor="owner"))
        self.assertEqual(self.press("restart", 409, shown)["error"], "busy")
        self.assertEqual((self.saved(), self.launchctl), ({}, []))

    def test_what_the_last_one_said_is_plain_text(self):
        self.failed(error="one\ntwo \u202ethree” \x07" + "x" * 300)
        text = self.api("GET", "restart")["text"].split("\n\n")[0]
        self.assertIn("The last one said: “one two three' xxx", text)
        self.assertTrue(text.endswith("x…”"))
        self.assertLess(len(text), 320)
        self.failed(error=" ")
        self.assertTrue(self.api("GET", "restart")["text"].split("\n\n")[0].endswith("or were cut off."))

    def test_owner_only(self):
        self.paused(self.failed())
        shown = self.api("GET", "try_again")
        good = {k: shown[k] for k in ("nonce", "token", "seen")}
        self.api("POST", "try_again", 401, good, cookie="f" * 64)
        self.api("POST", "try_again", 403, dict(good, token="0" * 64))
        self.api("POST", "restart", 403, good)
        self.assertEqual((self.saved(), self.log()), ({}, []))


class Adapter(Base):
    """Start connection: an adapter installed for this employee alone, stopped. The worker is up throughout."""
    LABEL = "com.synthetics.adapter.pigeon"

    def setUp(self):
        super().setUp()
        self.live()
        self.jobs = {}  # label: "absent", "running", or the state launchd prints without a process
        self.asked = []
        self.after = "running"  # what a start leads to; an exception: launchctl refuses
        self.pids = iter(lambda: 4242, None)
        for name, value in (("STEADY", 0.1), ("START_WAIT", 0.6)):
            mock = patch.object(desk_fix, name, value, create=True)
            mock.start()
            self.addCleanup(mock.stop)
        self.adapter = self.install(self.LABEL, "--home", str(self.home))

    def install(self, label, *argv, state="absent"):
        self.jobs[label] = state
        return install.write_adapter(self.home, label, ["/usr/bin/false", *argv])

    def postern(self, label, *homes, **changes):
        config = self.root / (label + ".json")
        config.write_text(json.dumps(dict(dict(v=1, key_file="k", homes=[str(h) for h in homes], inbox="i",
                                               outbox="o"), **changes)))
        return self.install(label, "-m", "synthetics", "postern", "run", "--config", str(config))

    def run_command(self, args, **kwargs):
        label = args[-1].rsplit("/", 1)[-1]
        if label not in getattr(self, "jobs", {}):
            return super().run_command(args, **kwargs)
        self.assertEqual(args[:2], ["/bin/launchctl", "print"])
        self.asked.append(label)
        state = self.jobs[label]
        if isinstance(state, Exception):
            raise state
        if isinstance(state, int):
            return subprocess.CompletedProcess(args, state, "", "")
        if state == "absent":
            return subprocess.CompletedProcess(args, 113, "", "Could not find service")
        text = "x = {\n\tstate = %s\n" % state + ("\tpid = %d\n" % next(self.pids) if state == "running" else "")
        return subprocess.CompletedProcess(args, 0, text + "}\n", "")

    def control(self, args):
        self.launchctl.append(args)
        if isinstance(self.after, Exception):
            raise self.after
        self.jobs[Path(args[-1]).name.replace(".plist", "")] = self.after

    def start(self, expected=200, shown=None):
        return self.press("start_adapter", expected, shown)

    def test_offered_only_when_clearly_stopped(self):
        row = dict(action="start_adapter", label="Start connection", text="Fern’s message connection isn’t running")
        for state, shown in (("absent", True), ("not running", True), ("running", False), ("spawn scheduled", False),
                             ("exited", False), ("waiting", False), (1, False), (125, False),
                             (OSError("no launchctl"), False), (subprocess.TimeoutExpired("launchctl", 2), False)):
            with self.subTest(state=state):
                self.jobs[self.LABEL] = state
                _, _, body = self.request("GET", "/api/v1/inbox", cookie=self.cookie)
                self.assertEqual(json.loads(body)["team"][0].get("fixes", []), [row] if shown else [])
                self.api("GET", "start_adapter", 200 if shown else 409)
        self.jobs[self.LABEL] = "absent"
        self.adapter.unlink()
        self.assertEqual(self.fixes()[1], [])
        self.assertEqual((self.launchctl, self.log()), ([], []))

    def test_beside_the_other_fixes(self):
        self.down()
        self.assertEqual(self.fixes(), ("down", ["restart", "start_adapter"]))
        self.limit()
        self.assertEqual(self.fixes(), ("limit", ["raise_limit", "start_adapter"]))

    def test_only_this_employees_adapter(self):
        self.adapter.unlink()
        other = self.root / "other"
        name = "com.synthetics.adapter.x%d"
        self.install(name % 1, "--home", str(other))
        self.install(name % 2, "--home", str(self.home), "--home", str(other))
        self.install(name % 3, "--key-file", "/k")
        self.install(name % 4, "--home")
        self.postern(name % 5, other)
        self.postern(name % 6, self.home, other)
        self.postern(name % 7, self.home, v=2)
        self.install(name % 8, "--home", str(self.home), "postern", "run", "--config", str(self.root / "missing"))
        fifo = self.root / "fifo"
        os.mkfifo(str(fifo))
        self.install(name % 9, "postern", "run", "--config", str(fifo))
        # The three adapters on this Mac that have other names, and one this tool didn't write.
        for label in ("com.synthetics.telegram.x", "com.synthetics.fieldpost.x"):
            self.jobs[label] = "absent"
            service.write_launch_agent(label, ["/usr/bin/false", "--home", str(self.home)], self.root,
                                       self.home / "services")
        path = self.install(name % 10, "--home", str(self.home))
        path.write_bytes(path.read_bytes().replace(service.MANAGED_MARKER, b""))
        self.assertEqual(self.fixes()[1], [])
        self.api("GET", "start_adapter", 409)
        self.assertEqual(self.asked, [])
        self.postern(name % 11, self.home)
        self.assertEqual(self.fixes()[1], ["start_adapter"])
        self.assertEqual(self.api("GET", "start_adapter")["seen"], name % 11)

    def test_a_second_home_or_config_written_another_way(self):
        other = str(self.root / "other")
        mine = self.postern("com.synthetics.adapter.own", self.home)
        config = service._managed_plist(mine)["ProgramArguments"][-1]
        mine.unlink()
        self.adapter.unlink()
        home, bridge = ("--home", str(self.home)), ("postern", "run", "--config", config)
        label = "com.synthetics.adapter.y"
        for argv, shown in ((home + ("--host", "h", "--", "-", "=x"), True), (bridge + ("--once",), True),
                            (home + ("--home=" + other,), False), (home + ("--hom", other), False),
                            (home + ("--ho=" + other,), False), (("--home=" + other,) + home, False),
                            (bridge + ("--config=" + other,), False), (bridge + ("--conf", other), False),
                            (bridge + ("--c=" + other,), False)):
            with self.subTest(argv=argv):
                path = self.install(label, *argv)
                self.assertEqual(self.fixes()[1], ["start_adapter"] if shown else [])
                path.unlink()

    def test_start(self):
        for state, command in (("absent", "bootstrap"), ("not running", "kickstart")):
            with self.subTest(command=command):
                self.jobs[self.LABEL] = state
                self.launchctl.clear()
                shown = self.api("GET", "start_adapter")
                self.assertEqual((shown["title"], shown["confirm"], shown["seen"]),
                                 ("Start Fern’s message connection?", "Start connection", self.LABEL))
                self.assertIn("Someone may have stopped it on purpose.", shown["text"])
                self.assertIn("Messages still waiting, even old ones, may be sent once it runs.", shown["text"])
                self.assertIn(self.LABEL, shown["text"])
                self.assertEqual(self.launchctl, [])
                for _ in range(2):  # and the same click after a lost reply
                    self.assertEqual(self.start(shown=shown), dict(
                        receipt="done", text="Fern’s message connection is running again."))
                self.assertEqual([c[0] for c in self.launchctl], [command])
                self.assertNotIn("-k", self.launchctl[0])
        row = dict(action="start_adapter", by="human", label=self.LABEL)
        self.assertEqual(self.log(), [dict(row, stage="requested"),
                                      dict(row, stage="outcome", outcome="confirmed", error=None)] * 2)
        self.assertEqual([(r["action"], r["label"]) for r in self.log("authority.owner")],
                         [("adapter.manage", self.LABEL)] * 2)

    def test_state_changed_since_shown(self):
        shown = self.api("GET", "start_adapter")
        self.jobs[self.LABEL] = "running"
        self.assertEqual(self.start(shown=shown), dict(receipt="done", text="Fern’s message connection is running."))
        self.jobs[self.LABEL] = "spawn scheduled"
        self.assertEqual(self.start(409, shown)["error"], "changed")
        self.jobs[self.LABEL] = "absent"
        self.adapter.unlink()
        self.assertEqual(self.start(409, shown)["error"], "changed")
        self.assertEqual((self.launchctl, self.log()), ([], []))

    def test_label_from_the_app_is_checked(self):
        label = "com.synthetics.adapter.other"
        self.install(label, "--home", str(self.root / "other"))
        shown = self.api("GET", "start_adapter")
        path = "/api/v1/fix/%s/start_adapter" % self.employee
        for seen in (label, self.label, "", "../x"):
            token = desk.csrf(self.cookie, path + "\n" + seen, shown["nonce"])
            self.assertEqual(self.start(409, dict(nonce=shown["nonce"], seen=seen, token=token))["error"], "changed")
        self.assertEqual((self.launchctl, self.log()), ([], []))

    def test_crashes_at_once(self):
        shown = self.api("GET", "start_adapter")
        self.pids = iter(range(5000, 9000))  # a new process at every look
        for _ in range(2):
            self.assertEqual(self.start(shown=shown)["receipt"], "unconfirmed")
        self.assertEqual(len(self.launchctl), 1)
        self.assertEqual([r.get("outcome") for r in self.log()], [None, "uncertain"])

    def test_gone_after_a_moment(self):
        self.pids = iter([5000, 5000] + list(range(6000, 9000)))  # seen twice, but not for STEADY seconds
        with patch.object(desk_fix, "STEADY", 0.5):
            self.assertEqual(self.start()["receipt"], "unconfirmed")

    def test_refused_by_the_mac(self):
        shown = self.api("GET", "start_adapter")
        self.after = subprocess.CalledProcessError(5, "launchctl")
        for _ in range(2):
            self.assertEqual(self.start(503, shown)["error"], "failed")
        self.assertEqual(len(self.launchctl), 1)
        self.assertEqual([r.get("outcome") for r in self.log()], [None, "failed"])

    def test_not_started_without_its_log(self):
        shown = self.api("GET", "start_adapter")
        with patch.object(Store, "audit_note", side_effect=OSError):
            self.start(500, shown)
        self.assertEqual(self.launchctl, [])

    def test_two_stopped(self):
        second = "com.synthetics.adapter.raven"
        self.install(second, "--home", str(self.home))
        self.assertEqual(self.fixes()[1], ["start_adapter"])
        self.start()
        self.assertEqual(self.api("GET", "start_adapter")["seen"], second)
        self.start()
        self.assertEqual(self.fixes()[1], [])

    def test_retired(self):
        shown = self.api("GET", "start_adapter")
        with patch("synthetics.desk_feed._health", return_value="retired"):
            self.assertEqual(self.fixes(), ("retired", []))
            self.api("GET", "start_adapter", 409)
            self.start(409, shown)
        self.assertEqual(self.launchctl, [])

    def test_one_hanging_look_for_the_whole_team(self):
        self.install("com.synthetics.adapter.raven", "--home", str(self.home))
        self.jobs[self.LABEL] = subprocess.TimeoutExpired("launchctl", 2)
        self.assertEqual(self.fixes()[1], [])
        self.assertEqual(self.asked, [self.LABEL])


class Child(unittest.TestCase):
    """The real pinned child, for the fix that never reaches launchd."""
    setUp = fixture.Upload.setUp
    request = fixture.Upload.request
    api, press, limit, live, runtime = Fix.api, Fix.press, Fix.limit, Fix.live, Fix.runtime
    label = "com.synthetics.worker.none"

    def test_child(self):
        self.limit()
        self.assertEqual(self.press("raise_limit")["receipt"], "done")
        self.assertEqual(engine.read_limit_override(self.home)["limit_usd"], 16.0)


if __name__ == "__main__":
    unittest.main()
