"""#178: `synthetics job watch-pr` wakes a work when a pull request changes. A stand-in `gh` on PATH answers from a file;
nothing here reaches GitHub."""

import json
import os
import signal
import sys
import unittest
from pathlib import Path
from unittest import mock

from synthetics import jobs, prwatch
from tests.test_i180_jobs import Base, alive, wait_for

A, B, M = "a" * 40, "b" * 40, "c" * 40
REF = "octo/tools#7"
FAKE = """#!%s
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "calls"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
answer = json.load(open(os.path.join(here, "answer.json")))
sys.stderr.write(answer.get("err", ""))
sys.stdout.write(answer["out"] if "out" in answer else json.dumps(answer.get("pr")))
sys.exit(answer.get("rc", 0))
""" % sys.executable


def run_check(status="COMPLETED", conclusion="SUCCESS"):
    return {"__typename": "CheckRun", "name": "SECRET-CHECK-NAME", "status": status, "conclusion": conclusion}


def review(state="APPROVED", login="ann", at="2026-12-31T01:00:00Z"):
    return {"id": "PRR_x", "state": state, "submittedAt": at, "author": {"login": login}, "body": "SECRET-COMMENT"}


def pr(**kw):
    return dict(dict(state="OPEN", headRefOid=A, mergeCommit=None, reviewDecision="REVIEW_REQUIRED", reviews=[],
                     statusCheckRollup=[run_check("IN_PROGRESS", "")]), **kw)


class Summary(unittest.TestCase):
    def test_names(self):
        self.assertEqual(prwatch.parse_ref("octo/my.tools#12"), ("octo/my.tools", "12"))
        self.assertEqual(prwatch.parse_ref("git.example.com/octo/tools#1"), ("git.example.com/octo/tools", "1"))
        for bad in ("", None, "octo/tools", "octo/tools#0", "octo/tools#x", "--repo/x#1", "-o/x#1", "a/b/c/d#1",
                    "octo/tools#1\n", "https://github.com/octo/tools/pull/1"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                prwatch.parse_ref(bad)

    def test_wants(self):
        self.assertEqual(prwatch.parse_wants("checks, review"), ["review", "checks"])
        for bad in ("", "merge", "review,nope", None):
            with self.assertRaises(ValueError):
                prwatch.parse_wants(bad)

    def test_both_kinds_of_check(self):
        now = prwatch.summary(pr(statusCheckRollup=[
            run_check(), run_check(conclusion="SKIPPED"), run_check(conclusion="FAILURE"), run_check("QUEUED", ""),
            {"__typename": "StatusContext", "context": "x", "state": "PENDING"},
            {"__typename": "StatusContext", "context": "y", "state": "ERROR"}]))
        self.assertEqual(now["checks"], dict(total=6, finished=4, failed=2))
        self.assertFalse(prwatch.checks_done(now))
        self.assertFalse(prwatch.checks_done(prwatch.summary(pr(statusCheckRollup=[]))), "no checks is not finished")

    def test_a_draft_review_is_nobodys_news_and_text_is_dropped(self):
        now = prwatch.summary(pr(reviews=[review(), dict(review("PENDING"), submittedAt=None),
                                          review("<b>odd</b>", "x y\nz", "2026-12-31T02:00:00Z")]))
        self.assertEqual(now["reviews"], [["APPROVED", "ann"], ["OTHER", "someone"]])
        self.assertNotIn("SECRET", json.dumps(now))

    def test_an_odd_answer_is_refused(self):
        for bad in (pr(state="WEIRD"), pr(headRefOid="nope"), {}, None):
            with self.assertRaises((ValueError, KeyError, TypeError)):
                prwatch.summary(bad)


class Waiting(unittest.TestCase):
    """The loop itself with a made-up clock: `steps` are what each look finds."""

    def wait(self, steps, wants=("review", "checks"), before=None, every=300):
        self.now, self.sleeps, self.said, steps = 0.0, [], [], list(steps)

        def sleep(seconds):
            self.sleeps.append(seconds)
            self.now += seconds

        def look(ref):
            step = steps.pop(0)
            if isinstance(step, str):
                raise prwatch.LookError(step)
            return prwatch.summary(step)
        rc = prwatch.wait(REF, list(wants), prwatch.seen(prwatch.summary(before or pr())), every,
                          clock=lambda: self.now, sleep=sleep, say=self.said.append, look=look)
        self.assertEqual(steps, [], "it ended before the change it should report")
        return rc

    def test_nothing_changed_keeps_waiting_then_a_review_ends_it(self):
        self.assertEqual(self.wait([pr(), pr(), pr(reviews=[review("COMMENTED", "bob")])]), 0)
        self.assertEqual(self.sleeps, [300, 300, 300])
        self.assertEqual(len(self.said), 1)
        self.assertIn("new review: COMMENTED by bob", self.said[0])

    def test_an_old_review_is_no_news(self):
        self.wait([pr(reviews=[review()]), pr(reviews=[review(), review("CHANGES_REQUESTED", "bob", "2027")])],
                  before=pr(reviews=[review()]))
        self.assertIn("new review: CHANGES_REQUESTED by bob.", self.said[0])

    def test_a_decision_without_a_new_review(self):
        self.wait([pr(reviewDecision="APPROVED")])
        self.assertIn("review decision changed to APPROVED", self.said[0])

    def test_merge_and_close_always_count(self):
        for wants in (("review",), ("checks",), ("commits",)):
            self.wait([pr(state="MERGED", mergeCommit={"oid": M})], wants)
            self.assertIn("merged as " + M, self.said[0])
            self.wait([pr(state="CLOSED")], wants)
            self.assertIn("closed without a merge", self.said[0])

    def test_only_what_was_asked_for(self):
        self.wait([pr(headRefOid=B), pr(reviews=[review()], headRefOid=B)], ("review",))
        self.wait([pr(reviews=[review()], reviewDecision="APPROVED"), pr(headRefOid=B)], ("commits",))
        self.assertIn("new commits.\nWas: open, head %s, review decision REVIEW_REQUIRED, 0 reviews, checks: 0 of 1 "
                      "finished.\nNow: open, head %s," % (A, B), self.said[0])
        self.wait([pr(statusCheckRollup=[run_check()])] * 3 + [pr(state="CLOSED")], ("review",))

    def test_checks_have_to_be_finished_twice(self):
        one, two = [run_check()], [run_check(), run_check(conclusion="FAILURE")]
        self.wait([pr(statusCheckRollup=one), pr(statusCheckRollup=one + [run_check("QUEUED", "")]),
                   pr(statusCheckRollup=two), pr(statusCheckRollup=two)])
        self.assertEqual(self.sleeps, [300, 60, 300, 60])
        self.assertIn("checks finished: 2, 1 not successful", self.said[0])

    def test_a_check_added_between_the_two_looks_needs_another(self):
        self.wait([pr(statusCheckRollup=[run_check()])] + [pr(statusCheckRollup=[run_check()] * 2)] * 2)
        self.assertIn("checks finished: 2, none failed", self.said[0])

    def test_checks_finished_from_the_start_are_no_news_until_they_run_again(self):
        done = pr(statusCheckRollup=[run_check()])
        self.wait([done, done, pr(), done, done], before=done)
        self.wait([done, done, dict(done, headRefOid=B), dict(done, headRefOid=B)], before=done)
        self.assertIn("head " + B, self.said[0])

    def test_trouble_that_passes_is_waited_out_less_and_less_often(self):
        self.assertEqual(self.wait(["failed", "timeout", "rate_limited", "failed", "failed", pr(), pr(state="CLOSED")]), 0)
        self.assertEqual(self.sleeps, [300, 600, 1200, 2400, 3600, 3600, 300])

    def test_trouble_for_a_day_gives_up(self):
        self.assertEqual(self.wait(["failed"] * 27), 3)
        self.assertGreaterEqual(self.now, 24 * 3600)
        self.assertIn("GAVE UP", self.said[-1])

    def test_what_only_a_person_can_fix_gives_up_after_three_looks(self):
        for code in prwatch.HARD:
            self.assertEqual(self.wait([code] * 3), 3)
            self.assertIn(prwatch.HELP[code], self.said[-1])
        self.assertEqual(self.wait(["login", "login", pr(), "login", "login", pr(state="CLOSED")]), 0,
                         "a look that worked starts the count again")
        self.assertEqual(self.wait(["failed", "failed", "login", "login", pr(state="CLOSED")]), 0,
                         "other trouble doesn't count towards the three")
        self.assertEqual(self.wait(["login", "failed", "login", "login"]), 3)


class Fake(Base):
    def setUp(self):
        super().setUp()
        self.bin = Path(self.temp.name) / "bin"
        self.bin.mkdir()
        (self.bin / "gh").write_text(FAKE)
        (self.bin / "gh").chmod(0o755)
        self.env["PATH"] = "%s:%s" % (self.bin, self.env["PATH"])
        self.answer(pr=pr())

    def answer(self, **kw):
        (self.bin / "new").write_text(json.dumps(kw))
        os.replace(self.bin / "new", self.bin / "answer.json")

    def calls(self):
        return [json.loads(line) for line in (self.bin / "calls").read_text().splitlines()]

    def watch(self, **kw):
        kw.setdefault("env", self.env)
        with mock.patch.object(jobs, "WATCH_TICK", 0.1):
            return jobs.watch_pr(self.home, self.work["id"], kw.pop("ref", REF), **kw)

    def events(self):
        return [json.loads(r[0]) for r in self.store.db.execute("SELECT data FROM events ORDER BY seq")]


class LookOnce(Fake):
    def look(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            return prwatch.look(REF)

    def test_what_gh_is_asked(self):
        self.look()
        self.assertEqual(self.calls(), [["pr", "view", "7", "-R", "octo/tools", "--json", prwatch.FIELDS]])

    def test_errors_get_a_fixed_code(self):
        for answer, code in ((dict(rc=4), "login"), (dict(rc=1, err="HTTP 401: Bad credentials (https://...)"), "login"),
                             (dict(rc=1, err="GraphQL: Could not resolve to a PullRequest with the number of 7."), "not_found"),
                             (dict(rc=1, err="GraphQL: API rate limit exceeded for user"), "rate_limited"),
                             (dict(rc=1, err="HTTP 502"), "failed"), (dict(out="<html>"), "unreadable"),
                             (dict(pr={"state": "OPEN"}), "unreadable"), (dict(pr=None), "unreadable")):
            self.answer(**answer)
            with self.assertRaises(prwatch.LookError) as caught:
                self.look()
            self.assertEqual(caught.exception.code, code, answer)

    def test_no_gh_and_a_gh_that_hangs(self):
        (self.bin / "gh").write_text("#!/bin/sh\nexec sleep 30\n")
        with mock.patch.object(prwatch, "GH_TIMEOUT", 0.3), self.assertRaises(prwatch.LookError) as caught:
            self.look()
        self.assertEqual(caught.exception.code, "timeout")
        self.env["PATH"] = str(self.home)
        with self.assertRaises(prwatch.LookError) as caught:
            self.look()
        self.assertEqual(caught.exception.code, "no_gh")


class Watch(Fake):
    def quick(self, **kw):
        """The recorded program, looking five times a second instead of once in five minutes."""
        real = jobs._start

        def start(home, work_id, argv, *rest, **more):
            argv[argv.index("--every") + 1] = "0.2"
            return real(home, work_id, argv, *rest, **more)
        with mock.patch.object(jobs, "_start", start):
            return self.watch(**kw)

    def test_a_change_wakes_the_work_once_even_while_it_waits_for_an_answer(self):
        question = self.store.question_ask("rook", "Which one?", self.work["id"], "which")
        job = self.quick(wait=True)
        self.assertEqual(job["watching"], ["review", "checks", "merged", "closed"])
        self.assertEqual(job["now"]["checks"], "checks: 0 of 1 finished")
        self.assertEqual(self.store._get("jobs", job["job_id"])["watch"], {"ref": REF, "for": ["review", "checks"]})
        self.assertEqual(self.store._get("works", self.work["id"])["waiting_job_ids"], [job["job_id"]])
        self.assertTrue(wait_for(lambda: len(self.calls()) > 3), "it looks again and again")
        self.assertEqual(self.settle(), [], "nothing has changed yet")
        self.answer(pr=pr(title="SECRET-TITLE", reviewDecision="APPROVED", reviews=[review()]))
        self.assertTrue(self.exited(job))
        self.settle()
        [event] = self.settle()
        self.assertIn("rc=0", event["body"])
        self.assertIn("PR octo/tools#7: new review: APPROVED by ann; review decision changed to APPROVED.", event["body"])
        self.assertIn("Was: open", event["body"])
        self.assertIn("Now: open", event["body"])
        self.assertEqual((event["work_id"], event["sender"]), (self.work["id"], "runtime"))
        self.assertNotIn("SECRET", event["body"])
        self.assertNotIn("project_ref", event)
        self.assertEqual(self.store._get("works", self.work["id"])["status"], "ready")
        self.assertEqual(self.store._get("questions", question["id"])["status"], "open")

    def test_a_watch_that_gives_up_wakes_the_work_and_says_so(self):
        job = self.quick(wait=True)
        self.answer(rc=4, err="SECRET-WORDS from gh")
        self.assertTrue(self.exited(job))
        [event] = self.settle()
        self.assertIn("rc=3", event["body"])
        self.assertIn("GAVE UP", event["body"])
        self.assertNotIn("SECRET", event["body"])
        self.assertEqual(self.store._get("works", self.work["id"])["status"], "ready")

    def test_the_time_limit_and_a_lost_wrapper_wake_the_work(self):
        real = jobs._start
        with mock.patch.object(jobs, "_start", lambda h, w, a, l, seconds, *rest, **kw: real(h, w, a, l, 1, *rest, **kw)):
            job = self.watch(wait=True)
        self.assertTrue(self.exited(job))
        self.assertIn("timeout", self.settle()[0]["body"])
        self.assertEqual(self.store._get("works", self.work["id"])["status"], "ready")
        record = self.store._get("jobs", self.watch(wait=True)["job_id"])
        os.kill(record["pid"], signal.SIGKILL)
        self.assertTrue(wait_for(lambda: not alive(record["pid"])))
        jobs._checked.clear()
        self.assertIn("lost", self.settle()[1]["body"])
        self.assertEqual(self.store._get("works", self.work["id"])["status"], "ready")

    def test_the_commit_last_seen(self):
        self.assertEqual(self.watch(head=A[:7])["now"]["head"], A)
        with self.assertRaises(ValueError) as caught:
            self.watch(ref="octo/tools#8", head=B)
        self.assertIn("was %s, now it is %s" % (B, A), str(caught.exception))
        for bad in ("", "abc", "HEAD~1", A.upper()):
            with self.assertRaises(ValueError):
                self.watch(ref="octo/tools#8", head=bad)
        self.assertEqual(len(self.store._all("jobs")), 1)

    def test_a_watch_is_a_wake_by_itself(self):
        self.watch(wait=True)
        self.assertFalse(self.store._without_wake(self.work["id"]))

    def test_nothing_to_wait_for_starts_nothing(self):
        done = [run_check(), run_check(conclusion="FAILURE")]
        for answer, wants, words in ((pr(state="MERGED", mergeCommit={"oid": M}), None, "already merged as " + M),
                                     (pr(state="CLOSED"), "commits", "already closed"),
                                     (pr(statusCheckRollup=done), "checks", "checks finished: 2, 1 not successful")):
            self.answer(pr=answer)
            with self.assertRaises(ValueError) as caught:
                self.watch(wants=wants)
            self.assertIn(words, str(caught.exception))
        for answer, words in ((dict(rc=4), "logged in"), (dict(rc=1, err="Could not resolve to a Repository"), "no such"),
                              (dict(rc=1, err="HTTP 502"), "try again")):
            self.answer(**answer)
            with self.assertRaises(ValueError) as caught:
                self.watch()
            self.assertIn(words, str(caught.exception))
        self.assertEqual(self.store._all("jobs"), [])
        self.assertEqual(self.store._get("works", self.work["id"])["status"], "ready")

    def test_finished_checks_dont_stop_a_watch_for_a_review(self):
        self.answer(pr=pr(statusCheckRollup=[run_check()]))
        self.assertEqual(self.watch()["now"]["checks"], "checks finished: 1, none failed")

    def test_wrong_words_never_reach_gh(self):
        for kw in (dict(ref="octo/tools"), dict(wants="merge"), dict(days=0), dict(days=31), dict(every=0), dict(every=61)):
            with self.assertRaises(ValueError):
                self.watch(**kw)
        with self.assertRaises(ValueError):
            self.watch(env={k: v for k, v in self.env.items() if k != "SYNTHETICS_SESSION_RUN"})
        self.assertFalse((self.bin / "calls").exists())

    def test_closed_work_ends_its_watch_without_an_input(self):
        for status in ("done", "cancelled"):
            self.work = self.store.work_put("Merge it")
            job = self.watch(wait=True)
            wrapper = self.store._get("jobs", job["job_id"])
            before = len(self.events())
            self.store.work_put(id=self.work["id"], status=status, **(
                dict(cancel_reason="x") if status == "cancelled" else
                dict(evidence=[{"level": "observed", "ref": str(self.bin / "gh")}])))
            self.store.due_events()
            self.assertEqual(self.store._get("jobs", job["job_id"])["status"], "stopped")
            self.assertTrue(wait_for(lambda: not alive(wrapper["child_pid"]) and not alive(wrapper["pid"])))
            self.store.due_events()
            self.assertEqual(len(self.events()), before)

    def test_no_answer_from_ps_leaves_the_watch_of_closed_work_for_the_next_pass(self):
        job = self.watch()
        wrapper = self.store._get("jobs", job["job_id"])
        self.store.work_put(id=self.work["id"], status="cancelled", cancel_reason="x")
        with mock.patch.object(jobs, "proc_lstart", return_value=None):
            self.store.due_events()
        self.assertEqual(self.store._get("jobs", job["job_id"])["status"], "running")
        self.store.due_events()
        self.assertEqual(self.store._get("jobs", job["job_id"])["status"], "stopped")
        self.assertTrue(wait_for(lambda: not alive(wrapper["child_pid"]) and not alive(wrapper["pid"])))

    def test_from_a_folder_with_another_synthetics(self):
        other = Path(self.temp.name) / "clone"
        (other / "synthetics").mkdir(parents=True)
        (other / "synthetics" / "__init__.py").write_text("")
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(str(other))
        job = self.quick(wait=True)
        self.answer(pr=pr(state="CLOSED"))
        self.assertTrue(self.exited(job))
        self.assertIn("closed without a merge", self.settle()[0]["body"])
        plain = self.start([sys.executable, "-c", "import os; print(os.getcwd())"])
        self.assertTrue(self.exited(plain))
        self.assertEqual(Path(plain["log"]).read_text().strip(), os.path.realpath(str(other)), "the command stays here")

    def test_an_ordinary_job_of_closed_work_is_still_reported(self):
        self.start(["sleep", "0.2"])
        self.store.work_put(id=self.work["id"], status="cancelled", cancel_reason="x")
        self.assertTrue(wait_for(lambda: self.settle()))

    def test_places(self):
        with mock.patch.object(jobs, "MAX_WATCHES", 2):
            first = self.watch()
            with self.assertRaises(ValueError) as caught:
                self.watch(ref="Octo/Tools#7")
            self.assertIn(first["job_id"], str(caught.exception))
            self.watch(ref="octo/tools#8")
            with self.assertRaises(ValueError) as caught:
                self.watch(ref="octo/tools#9")
            self.assertIn("max 2", str(caught.exception))
        for _ in range(jobs.MAX_RUNNING):
            self.start(["sleep", "30"])
        with self.assertRaises(ValueError) as caught:
            self.start(["sleep", "30"])
        self.assertIn("4 jobs are already running", str(caught.exception))
        self.watch(ref="octo/tools#10")
        self.assertEqual(len(self.store.jobs_view(limit=3)), 7, "every running job is listed")

    def test_the_wrapper_of_a_watch_rests_and_still_stops(self):
        job = jobs.watch_pr(self.home, self.work["id"], REF, env=self.env)
        self.assertEqual(json.loads((Path(job["dir"]) / "cmd.json").read_text())["tick"], jobs.WATCH_TICK)
        jobs.stop(self.home, job["job_id"], env=self.env)
        self.assertTrue(self.exited(job))
        self.assertIn("stopped", self.settle()[0]["body"])
        plain = self.start(["true"])
        self.assertNotIn("tick", json.loads((Path(plain["dir"]) / "cmd.json").read_text()))

    def test_days(self):
        self.assertEqual(self.store._get("jobs", self.watch()["job_id"])["max_seconds"], 7 * 86400)
        # An ordinary job can't get those days by running the same program.
        done = self.cli("job", "start", "--work", self.work["id"], "--max-seconds", "21601", "--", sys.executable, "-m",
                        "synthetics.prwatch", "wait", REF, "--for", "review", "--seen", "{}")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("between 1 and 21600", done.stderr)

    def test_the_command_line(self):
        done = self.cli("job", "watch-pr", "--work", self.work["id"], "--for", "commits", "--wait", REF)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["watching"], ["commits", "merged", "closed"])
        self.assertEqual(self.store._get("works", self.work["id"])["status"], "waiting")
        self.assertNotEqual(self.cli("job", "watch-pr", "--work", self.work["id"], "nonsense").returncode, 0)


class Liveness(Fake):
    def test_a_watch_is_asked_about_once_a_minute_and_a_dead_one_is_lost(self):
        job = self.watch(wait=True)
        jobs._checked.clear()
        with mock.patch.object(jobs, "proc_lstart", wraps=jobs.proc_lstart) as asked:
            for _ in range(5):
                self.store.due_events()
            self.assertEqual(asked.call_count, 1)
        record = self.store._get("jobs", job["job_id"])
        os.kill(record["pid"], signal.SIGKILL)
        self.assertTrue(wait_for(lambda: not alive(record["pid"])))
        self.assertEqual(self.settle(), [], "within the minute")
        jobs._checked.clear()
        self.assertIn("lost", self.settle()[0]["body"])
        self.assertTrue(wait_for(lambda: not alive(record["child_pid"])))

    def test_no_answer_from_ps_is_not_a_death(self):
        job = self.start(["sleep", "30"])
        with mock.patch.object(jobs, "proc_lstart", return_value=None):
            self.assertEqual(self.settle(), [])
        self.assertEqual(self.store._get("jobs", job["job_id"])["status"], "running")


class Apart(unittest.TestCase):
    def test_the_program_imports_nothing_from_the_engine_and_only_it_runs_gh(self):
        package = Path(prwatch.__file__).parent
        text = (package / "prwatch.py").read_text()
        self.assertNotIn("from .", text)
        self.assertNotIn("import synthetics", text)
        for name in ("jobs.py", "store.py", "jobrun.py"):
            self.assertNotIn('"gh"', (package / name).read_text(), name)


if __name__ == "__main__":
    unittest.main()
