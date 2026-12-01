"""Glance exit 3 says why (Noteling 0.10.15) and a page that wasn't read yet is tried once more, 12 s later.

Reports come from tests/noteling_roles.exit3, copied from Noteling v0.10.15 HeadlessRead.report(). No screen."""

import fcntl
import json
import os
import plistlib
import stat
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from synthetics import glance, lookout, sharedstatus
from synthetics.mcp import Server
from synthetics.store import Store
from tests import noteling_roles
from tests.test_glance import HIT, PAGE_WORDS, report

NOT_READ = noteling_roles.exit3(seen=True)
NO_WINDOW = noteling_roles.exit3(seen=False)
OLD = noteling_roles.exit3()
OK = report()
# The exact line Noteling 0.10.15 printed in Rowan's live run (rowan/workspace/glancediag/live/logs/live-015-run1.log,
# 12:26:08, cold --read-page on Google Chrome 158).
LIVE = ('{"bundle":"com.google.Chrome","error":"No browser window with a page was found.","exit":3,"heldNow":true,'
        '"ok":false,"reason":"page_not_read"}')
# Today's exit-3 sentence (base 97373474 SENTENCES[3]); no_browser_window and older Noteling keep it byte for byte.
TODAY = ("There is no browser window with a page in front, so there is nothing to read. Don't retry until the "
         "human brings a browser page forward.")
AFTER_RETRY = ("A browser (com.google.Chrome) is open, but its page couldn't be read yet: a browser that was just "
               "opened or just switched on for reading can need several seconds to build it. Synthetics waited 12 s "
               "and tried once more. You may try one more glance a minute later; if that also fails, tell the human "
               "what you were trying to read.")
BASE_ROW_KEYS = {"id", "run_id", "at", "ok", "exit", "status", "counts", "find", "browser"}


class Seq:
    """A reader answering from a list in turn (each answer filtered by --role as Noteling does)."""

    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, args):
        self.calls.append(list(args))
        value = self.answers.pop(0)
        if isinstance(value, Exception):
            raise value
        return noteling_roles.answer(args, dict(value))


class ReasonTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.store = Store(self.home)
        self.store.initialize("Rowan", "maintainer")
        self.run = self.store.run_begin()["id"]
        self.bound = Store(self.home, run_id=self.run)
        self.server = Server(self.bound, run_id=self.run)
        self.addCleanup(setattr, glance, "reader", None)
        (self.home / glance.OPT_IN).write_text('{"enabled": true}', encoding="utf-8")
        self.sleeps = []
        patch = mock.patch.object(glance, "sleep", self.slept, create=True)
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        self.bound.close()
        self.store.close()
        self.tmp.cleanup()

    def slept(self, seconds):
        self.sleeps.append((seconds, len(glance.reader.calls)))

    def glance(self, answers, **arguments):
        glance.reader = Seq(answers)
        return self.server.call("screen_glance", arguments), glance.reader

    def row(self):
        rows = glance.recent(self.store)
        self.assertEqual(len(rows), 1)   # one stored row per call, retried or not
        return rows[0]

    # T1
    def test_page_not_read_is_tried_once_more_12_s_later_and_the_page_comes_back(self):
        result, fake = self.glance([NOT_READ, OK])
        self.assertEqual(fake.calls, [["--read-page", "--json"]] * 2)
        self.assertEqual(self.sleeps, [(12, 1)])   # slept once, between the two launches
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["page"]["elements"], 52)
        self.assertEqual(result["retried"], {"waited_s": 12, "first": {"reason": "page_not_read", "heldNow": True}})
        self.assertNotIn("reason", result)
        row = self.row()
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["retried"], {"waited_s": 12, "first_reason": "page_not_read", "first_held_now": True})
        self.assertEqual(row["counts"]["elements"], 52)

    # T2
    def test_two_page_not_read_answers_stop_after_two_launches_and_say_so(self):
        result, fake = self.glance([NOT_READ, dict(NOT_READ, heldNow=False)])
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual([s for s, _ in self.sleeps], [12])
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "no_browser")
        self.assertEqual(result["reason"], "page_not_read")
        self.assertEqual(result["bundle"], "com.google.Chrome")
        self.assertIs(result["heldNow"], False)   # the second (final) answer's
        self.assertEqual(result["explanation"], AFTER_RETRY)
        self.assertNotIn("Don't retry", result["explanation"])
        self.assertEqual(result["retried"], {"waited_s": 12, "first": {"reason": "page_not_read", "heldNow": True}})
        row = self.row()
        self.assertEqual((row["status"], row["reason"], row["held_now"], row["browser_seen"]),
                         ("no_browser", "page_not_read", False, "com.google.Chrome"))
        self.assertEqual(row["retried"], {"waited_s": 12, "first_reason": "page_not_read", "first_held_now": True})

    # T3
    def test_held_now_false_gets_the_same_single_retry(self):
        result, fake = self.glance([dict(NOT_READ, heldNow=False), OK])
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(self.sleeps, [(12, 1)])
        self.assertEqual(result["retried"]["first"], {"reason": "page_not_read", "heldNow": False})
        self.assertIs(self.row()["retried"]["first_held_now"], False)

    def test_a_page_not_read_without_a_bundle_still_retries_and_names_no_browser(self):
        result, fake = self.glance([noteling_roles.exit3(seen=True, bundle=None)] * 2)
        self.assertEqual(len(fake.calls), 2)
        self.assertNotIn("bundle", result)
        self.assertTrue(result["explanation"].startswith("A browser is open, but its page couldn't be read yet"))
        self.assertNotIn("browser_seen", self.row())

    # T4
    def test_no_browser_window_is_said_and_not_retried(self):
        result, fake = self.glance([NO_WINDOW, OK])
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(result["status"], "no_browser")
        self.assertEqual(result["reason"], "no_browser_window")
        self.assertNotIn("bundle", result)
        self.assertNotIn("heldNow", result)
        self.assertNotIn("retried", result)
        self.assertEqual(result["explanation"], TODAY)
        row = self.row()
        self.assertEqual(row["reason"], "no_browser_window")
        self.assertNotIn("retried", row)
        self.assertNotIn("held_now", row)

    # T5 (guard: passes on base too)
    def test_older_noteling_without_a_reason_behaves_exactly_as_before(self):
        result, fake = self.glance([OLD, OK])
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(result, dict(ok=False, exit=3, status="no_browser", explanation=TODAY,
                                      error=noteling_roles.NO_PAGE_ERROR, glance_id=result["glance_id"]))
        row = self.row()
        self.assertEqual(set(row), BASE_ROW_KEYS)
        self.assertEqual((row["status"], row["counts"], row["find"], row["browser"]), ("no_browser", None, None, None))

    # T6
    def test_the_retry_repeats_find_role_and_app_exactly(self):
        find = {"name": "Add to cart", "role": "AXButton", "match": "exact", "count": 1, "unique": True,
                "hits": [HIT]}
        result, fake = self.glance([NOT_READ, report(find=find)], find="Add to cart", role="button",
                                   app="com.google.Chrome")
        want = ["--find", "Add to cart", "--role", "AXButton", "--json", "--app", "com.google.Chrome"]
        self.assertEqual(fake.calls, [want, want])
        self.assertTrue(result["ok"])
        row = self.row()
        self.assertEqual(row["find"]["name"], "Add to cart")
        self.assertEqual(row["find"]["role"], "button")
        self.assertEqual(row["browser"], "com.google.Chrome")

    # T7
    def test_a_failed_retry_is_reported_with_the_retry(self):
        result, fake = self.glance([NOT_READ, glance.GlanceError("timeout", "Noteling didn't answer within 15 s.")])
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["explanation"], "Noteling didn't answer within 15 s.")
        self.assertEqual(result["retried"], {"waited_s": 12, "first": {"reason": "page_not_read", "heldNow": True}})
        row = self.row()
        self.assertEqual(row["status"], "timeout")
        self.assertEqual(row["retried"]["first_reason"], "page_not_read")

    def test_a_first_reader_failure_is_not_retried(self):
        result, fake = self.glance([glance.GlanceError("busy", "Another glance is still running."), OK])
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertNotIn("retried", result)

    # T8
    def test_unknown_or_malformed_fields_are_not_passed(self):
        result, fake = self.glance([dict(NO_WINDOW, reason="window_gone"), OK])
        self.assertEqual(len(fake.calls), 1)   # an unknown reason is no reason: no retry
        self.assertNotIn("reason", result)
        self.assertEqual(result["explanation"], TODAY)
        self.assertEqual(set(glance.recent(self.store)[0]), BASE_ROW_KEYS)
        bad = dict(NOT_READ, bundle="-x\ncom.evil", heldNow="yes")
        result, fake = self.glance([bad, bad])
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(result["reason"], "page_not_read")
        self.assertNotIn("bundle", result)
        self.assertNotIn("heldNow", result)
        self.assertTrue(result["explanation"].startswith("A browser is open,"))
        row = glance.recent(self.store)[0]
        self.assertNotIn("browser_seen", row)
        self.assertNotIn("held_now", row)
        self.assertIsNone(row["retried"]["first_held_now"])
        for value in (1, None, ["com.google.Chrome"]):
            with self.subTest(bundle=value):
                result, _ = self.glance([dict(NOT_READ, bundle=value), dict(NOT_READ, bundle=value)])
                self.assertNotIn("bundle", result)

    # T9
    def test_status_json_and_lookout_show_reason_and_retry_without_page_words(self):
        find = {"name": "Add to cart", "match": "alike", "count": 1, "unique": True, "hits": [HIT]}
        first, _ = self.glance([NOT_READ, report(find=find, text="Zebra42 page text")], find="Add to cart")
        second, _ = self.glance([NOT_READ, NOT_READ])
        status = sharedstatus.read(self.home)
        rows = {g["id"]: g for g in status["glances"]}
        self.assertEqual(rows[first["glance_id"]]["retried"]["waited_s"], 12)
        self.assertEqual(rows[second["glance_id"]]["reason"], "page_not_read")
        self.assertEqual(rows[second["glance_id"]]["browser_seen"], "com.google.Chrome")
        html = lookout.team_page(self.home.parent, agents={})
        self.assertIn("no_browser (page_not_read), after a 12 s retry", html)
        self.assertIn("ok, after a 12 s retry", html)
        stored = "\n".join([row[0] for t in ("glances", "audit") for row in self.store.db.execute(
            "SELECT data FROM %s" % t)] + [json.dumps(status), html])
        for needle in PAGE_WORDS + ("page text",):
            self.assertNotIn(needle, stored)

    def test_status_json_rows_of_older_glances_gain_no_keys(self):
        self.glance([OLD])
        status = sharedstatus.read(self.home)
        self.assertEqual(set(status["glances"][0]), BASE_ROW_KEYS)

    # T10 (guard)
    def test_other_exits_are_never_retried(self):
        for code, page in ((0, True), (1, True), (4, False), (5, True)):
            with self.subTest(exit=code):
                self.sleeps.clear()
                result, fake = self.glance([report(exit_code=code, ok=code == 0, page=page), OK])
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(self.sleeps, [])
                self.assertNotIn("retried", result)

    # T11
    def test_the_fake_matches_noteling_0_10_15_live_output(self):
        self.assertEqual(NOT_READ, json.loads(LIVE))
        self.assertEqual(set(NO_WINDOW), {"ok", "exit", "error", "reason"})
        self.assertEqual(set(OLD), {"ok", "exit", "error"})

    def test_the_wait_is_a_module_constant_of_12_s(self):
        self.assertEqual(glance.RETRY_WAIT, 12)
        self.assertIn("page_not_read", glance.TOOLS[0]["description"])


class LockDuringWaitTest(unittest.TestCase):
    """A2: the host-wide glance lock is free while the retry waits, so another home's glance isn't held up 12 s."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(setattr, glance, "LOCK", glance.LOCK)
        self.addCleanup(setattr, glance, "reader", None)
        glance.LOCK = str(self.root / "glance.lock")
        self.app = self.root / "Noteling.app"
        (self.app / "Contents").mkdir(parents=True)
        with open(self.app / "Contents" / "Info.plist", "wb") as handle:
            plistlib.dump({"CFBundleShortVersionString": "0.10.15"}, handle)
        self.home = self.root / "home"
        self.store = Store(self.home)
        self.store.initialize("Rowan", "maintainer")
        self.run = self.store.run_begin()["id"]
        self.bound = Store(self.home, run_id=self.run)
        (self.home / glance.OPT_IN).write_text('{"enabled": true}', encoding="utf-8")

    def tearDown(self):
        self.bound.close()
        self.store.close()
        self.tmp.cleanup()

    def test_the_lock_is_not_held_while_waiting_to_retry(self):
        # A stub `open` that answers page_not_read the first time and a page the second.
        count = self.root / "count"
        first, second = json.dumps(NOT_READ), json.dumps(OK)
        opener = self.root / "open"
        opener.write_text("#!/bin/sh\nwhile [ $# -gt 0 ]; do [ \"$1\" = -o ] && OUT=\"$2\"; shift; done\n"
                          "if [ -e '%s' ]; then echo '%s' > \"$OUT\"; else touch '%s'; echo '%s' > \"$OUT\"; fi\n"
                          % (count, second, count, first))
        opener.chmod(opener.stat().st_mode | stat.S_IXUSR)
        glance.reader = glance.LaunchReader(str(self.app), timeout=5, opener=str(opener))
        taken = []

        def other_glance_takes_the_lock(seconds):
            with open(glance.LOCK, "a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    taken.append(seconds)
                    fcntl.flock(other, fcntl.LOCK_UN)
                except OSError:
                    taken.append("held")

        with mock.patch.object(glance, "sleep", other_glance_takes_the_lock, create=True):
            result = glance.screen_glance(self.bound)
        self.assertEqual(taken, [12])
        self.assertTrue(result["ok"])
        self.assertEqual(result["retried"]["waited_s"], 12)


if __name__ == "__main__":
    unittest.main()
