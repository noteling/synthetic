"""The background Chrome worker, offline: fake helper, lock and idle. Nothing opens Chrome or the real helper."""
import http.client
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synthetics import deskhand_chrome as c

SHA = "a" * 64
EVENT = "event-" + "1" * 32


def good(mode, **change):
    r = dict(exit=0, schema="chrome1", mode=mode, stage="complete", quit=True, bound=True, done=True, marks={"end": 9},
             setter="verified" if mode == "fill" else "untouched")
    r.update(change)
    return r


class Worker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(os.path.realpath(tmp.name)) / "run"
        self.folder.mkdir(mode=0o700)
        os.chmod(self.folder, 0o700)
        self.go()
        self.calls, self.held, self.report, self.idle, self.placed = [], [], None, True, (SHA, "b" * 64)
        test = self

        class Lock:
            def __init__(self):
                test.held.append("take")

            def close(self):
                test.held.append("drop")

        class Launcher:
            def __init__(self, app, **kw):
                test.assertEqual(list(kw["processes"]()), [])
                test.assertGreaterEqual(kw["timeout"], 150)

            def __call__(self, args):
                test.calls.append(args)
                test.assertEqual(test.held[-1], "take")
                test.seen(args)
                answer = test.report
                return answer(args) if callable(answer) else answer or good(args[1])

        for target, name, value in (
                (c.d, "_lock", Lock), (c.d, "Launcher", Launcher), (c.d, "helper_check", lambda cfg: None),
                (c.t, "signed", lambda: True), (c.t, "receipt", lambda: self.placed), (c.t, "agenda_idle", lambda: self.idle)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def seen(self, args):
        profile = Path(args[3])
        self.assertEqual((profile.parent, os.listdir(profile), profile.stat().st_mode & 0o777), (self.folder, [], 0o700))

    def go(self, **change):
        now = time.time()
        value = dict(event=EVENT, helper=SHA, until=now + 3600)
        value["from"] = now - 60
        value.update(change)
        path = self.folder / "go.json"
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def run_try(self, mode="probe", *chosen):
        with mock.patch("builtins.print") as out:
            code = c.main([str(self.folder), mode, *chosen])
        row = json.loads(out.call_args[0][0])
        self.assertEqual(code, 0 if row["ok"] else 3)
        return row

    def refused(self, why, mode="probe", *chosen):
        before = len(self.calls), sorted(os.listdir(self.folder))
        row = self.run_try(mode, *chosen)
        self.assertEqual((row["reason"], row["used"]), (why, False))
        self.assertEqual((len(self.calls), sorted(os.listdir(self.folder))), before)
        self.assertEqual(self.held.count("take"), self.held.count("drop"))

    def test_probe_then_fill(self):
        self.refused("read_first", "fill")
        row = self.run_try("probe", "page=30", "ax=switch")
        self.assertEqual((row["try"], row["ok"], row["next"]), (1, True, True))
        self.assertEqual(self.calls[0][0:2] + self.calls[0][4:], ["--chrome-try", "probe", "30", "5", "20", "switch"])
        self.assertTrue(re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{3,4}/deskhand/[0-9a-f]{32}", self.calls[0][2]))
        row = self.run_try("fill")
        self.assertEqual((row["try"], row["ok"], row["next"], row["setter"]), (2, True, False, "verified"))
        self.assertNotEqual(self.calls[0][2], self.calls[1][2])
        self.assertEqual(self.held, ["take", "drop"] * 3)
        self.assertEqual(sorted(os.listdir(self.folder)), ["go.json", "try-1.json", "try-2.json"])
        self.assertEqual((self.folder / "try-1.json").stat().st_mode & 0o777, 0o600)
        self.refused("kit_ended", "fill")

    def test_five_tries_at_most(self):
        self.report = lambda a: good(a[1], exit=6, stage="page", done=False, failure="noPage")
        for n in range(1, 6):
            row = self.run_try()
            self.assertEqual((row["try"], row["ok"], row["next"], row["reason"]), (n, False, n < 5, "noPage"))
        self.refused("kit_ended")
        # Even a last result that says otherwise allows no sixth try.
        path = self.folder / "try-5.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), next=True)))
        self.refused("no_tries_left")

    def test_kit_ends(self):
        cases = [(good("probe", exit=6, done=False, end=e), e) for e in
                 ("foreground", "prompt", "otherPage", "otherProcess", "identity", "launchUnknown", "othersChanged",
                  "promptUnreadable", "notOurs", "launchRefused", "exitedEarly", "controlInvalid", "trustShared", "trustUnclear",
                  "notItself", "extraDescriptors", "wrongArguments", "listener", "listenersUnknown")]
        cases += [(good("probe", exit=6, done=False, quit=False, end="notQuit"), "notQuit"),
                  (good("probe", exit=6, done=False, quit=False, end="quitForced"), "quitForced"),
                  (good("probe", exit=6, done=False, quit=False, failure="noPage"), "noPage"),
                  (good("probe", quit="true"), "unclear"), (good("probe", exit=False), "unclear"),
                  (good("probe", setter="uncertain"), "unclear"), (good("probe", bound=False), "unclear"),
                  (good("fill"), "no_answer"), (good("probe", schema="chrome2"), "no_answer"),
                  (dict(exit=-1, reason="timeout"), "timeout"), (dict(exit=5, reason="parent_identity"), "parent_identity"),
                  (dict(exit=4, reason="Some private text"), "no_answer"), ({}, "no_answer"),
                  (good("probe", exit=6, done=False, end="Cedar text!"), "unknown")]
        for report, why in cases:
            with self.subTest(why=why, report=report):
                for name in os.listdir(self.folder):
                    if name.startswith("try"):
                        os.unlink(self.folder / name)
                    if name.startswith("profile"):
                        os.rmdir(self.folder / name)
                self.report = lambda a: report
                row = self.run_try()
                self.assertEqual((row["ok"], row["next"], row["reason"]), (False, False, why))
                # The profile may still be in use, so it stays.
                self.assertTrue((self.folder / "profile-1").is_dir())
                self.refused("kit_ended")

    def test_crash_uses_the_try_and_ends_the_kit(self):
        def crash(args):
            raise RuntimeError("private")
        self.report = crash
        row = self.run_try()
        self.assertEqual(row, dict(ok=False, reason="error", kind="RuntimeError"))
        self.assertEqual(self.held, ["take", "drop"])
        self.report = None
        self.refused("kit_ended")

    def test_refusals_use_no_try(self):
        now = time.time()
        for change in (dict(until=now - 1), {"from": now + 60}, dict(until=now + 100)):
            self.go(**change)
            self.refused("outside_window")
        for change in (dict(helper="x"), dict(event="david"), dict(until=now + 90000), dict(until=None), dict(until=True),
                       dict(until=float("nan")), dict(extra=1)):
            self.go(**change)
            self.refused("no_go")
        self.go()
        os.chmod(self.folder / "go.json", 0o644)
        self.refused("no_go")
        self.go()
        for bad in ("page=4", "page=41", "page=", "page=5.5", "page=05", "settle=16", "launch=31", "ax=none", "wait=5", "page"):
            self.refused("bad_settings", "probe", bad)
        self.refused("bad_settings", "probe", "page=6", "page=7")
        self.refused("bad_mode", "click")
        self.idle = False
        self.refused("not_idle")
        self.idle, self.placed = True, None
        self.refused("helper_changed")
        self.placed = ("c" * 64, "b" * 64)
        self.refused("helper_changed")
        self.placed = (SHA, "b" * 64)
        with mock.patch.object(c.t, "signed", lambda: False):
            self.refused("helper_changed")
        with mock.patch.object(c.d, "helper_check", lambda cfg: "helper_changed"):
            self.refused("helper_changed")
        with mock.patch.object(c.d, "_lock", side_effect=c.d.Refused("busy")):
            self.refused("busy")
        os.chmod(self.folder, 0o755)
        self.refused("bad_folder")
        os.chmod(self.folder, 0o700)
        self.assertTrue(self.run_try()["ok"])

    def test_window_is_checked_again_after_the_lock(self):
        real = c.d._lock

        def slow():
            self.go(until=time.time() - 1)
            return real()
        with mock.patch.object(c.d, "_lock", slow):
            self.refused("outside_window")

    def test_gap_or_leftover_ends_the_kit(self):
        (self.folder / "try-3.json").write_text("{}")
        self.refused("kit_ended")
        os.unlink(self.folder / "try-3.json")
        (self.folder / "profile-2").mkdir()
        self.refused("kit_ended")

    def test_page_is_served_only_at_its_address(self):
        got = {}

        def fetch(args):
            host, route = args[2][7:].split("/", 1)
            for key, path, name in (("page", "/" + route, host), ("root", "/", host), ("rebound", "/" + route, "example.com")):
                link = http.client.HTTPConnection(host, timeout=5)
                link.request("GET", path, headers={"Host": name})
                answer = link.getresponse()
                got[key] = answer.status, answer.read()
                link.close()
            got["threads"] = threading.active_count()
            return good(args[1])
        self.report = fetch
        self.assertTrue(self.run_try()["ok"])
        self.assertEqual(got["page"], (200, c.PAGE))
        self.assertEqual((got["root"][0], got["rebound"][0]), (404, 404))

    def test_page_matches_the_helper(self):
        source = (Path(c.__file__).resolve().parents[1] / "helpers/deskhand4/Deskhand.swift").read_text()
        empty = re.search(r'let chromeEmpty = "(.*)"', source).group(1)
        text = re.search(r'let chromeText = "(.*)"', source).group(1)
        mirror = re.search(r'let chromeMirror = "(.*)"', source).group(1)
        page = c.PAGE.decode()
        self.assertIn('<p id="mirror">%s</p>' % empty, page)
        self.assertEqual(mirror, "Mirror: " + text)
        self.assertIn('"Mirror: " + (note.value', page)
        self.assertIn('for="note">Sample note</label>', page)
        for name, (default, low, high) in c.SETTINGS.items():
            self.assertIn("(%d...%d).contains(%s)" % (low, high, name), source)
            self.assertTrue(low <= default <= high)


if __name__ == "__main__":
    unittest.main()
