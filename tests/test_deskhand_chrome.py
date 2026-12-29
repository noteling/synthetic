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


NAMES = ("Name", "Email", "Phone", "Message", "Send me a copy")


PRACTICE = ("Customer name", "Telephone", "E-mail address", "Delivery instructions", "Extra Cheese")


def rows(*states, names=NAMES):
    return [dict(label=label, state=state) for label, state in zip(names, states)]


def good(mode, site="ours", **change):
    r = dict(exit=0, schema="chrome3", mode=mode, site=site, stage="complete", quit=True, bound=True, done=True, marks={"end": 9},
             setter="untouched" if mode == "probe" else "verified" if site == "ours" else "readBack")
    r["fields"] = rows(*[r["setter"]] * 5, names=NAMES if site == "ours" else PRACTICE)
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
        self.assertEqual((row["fields"], row["at"]), (dict.fromkeys(NAMES, "verified"), None))
        self.assertEqual(row["by_hand"], ["Topic"])
        self.assertNotEqual(self.calls[0][2], self.calls[1][2])
        self.assertEqual(self.held, ["take", "drop"] * 3)
        self.assertEqual(sorted(os.listdir(self.folder)), ["go.json", "try-1.json", "try-2.json"])
        self.assertEqual((self.folder / "try-1.json").stat().st_mode & 0o777, 0o600)
        self.refused("kit_ended", "fill")

    def test_the_practice_form(self):
        self.go(site="httpbin")
        self.report = lambda a: good(a[1], "httpbin")
        with mock.patch.object(c, "Server", side_effect=AssertionError("our own page was served")):
            row = self.run_try("probe", "ax=switch")
            self.assertEqual((row["ok"], row["next"], row["site"]), (True, True, "httpbin"))
            self.assertEqual(self.calls[0][0:3], ["--chrome-try", "probe", "httpbin"])   # the word, no address
            row = self.run_try("fill", "ax=switch")
        self.assertEqual((row["ok"], row["next"], row["setter"], row["reason"]), (True, False, "readBack", None))
        self.assertEqual((row["fields"], row["by_hand"]), (dict.fromkeys(PRACTICE, "readBack"), ["Pizza Size", "Preferred delivery time"]))
        self.assertNotIn("verified", json.dumps(row) + (self.folder / "try-2.json").read_text())

    def test_the_practice_form_needs_its_own_go_and_probe(self):
        # The GO names the site. Nothing on the command line does.
        self.refused("bad_settings", "probe", "site=httpbin")
        self.assertTrue(self.run_try()["ok"])
        self.go(site="httpbin")
        self.refused("kit_ended", "fill")   # that probe was of our own page
        for bad in ("ours ", "https://httpbin.org/forms/post", "", None, ["httpbin"], 1):
            self.go(site=bad)
            self.refused("no_go")
        os.unlink(self.folder / "try-1.json")
        self.go(site="httpbin")
        for form in ("password", "twice", "missing"):
            self.refused("bad_settings", "probe", "form=" + form)
        self.refused("read_first", "fill")

    def test_a_report_is_for_its_own_site(self):
        for site, other in (("ours", "httpbin"), ("httpbin", "ours")):
            self.assertEqual(c.judge(good("fill", site), "fill", site), (True, False, None))
            self.assertEqual(c.judge(good("fill", other), "fill", site), (False, False, "no_answer"))
            word = c.SITES[other]["proof"]
            wrong = good("fill", site, setter=word, fields=rows(*[word] * 5, names=c.SITES[site]["labels"]))
            self.assertEqual(c.judge(wrong, "fill", site), (False, False, "unclear"))
        self.assertEqual(c.judge({k: v for k, v in good("fill").items() if k != "site"}, "fill"), (False, False, "no_answer"))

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

    def test_a_fill_needs_every_field(self):
        # A report that says verified as a whole but not for each planned field is no success.
        for states in (rows(*["verified"] * 4, "untouched"), rows(*["verified"] * 4), rows(*["verified"] * 4, "uncertain"),
                       rows("verified", "uncertain", *["verified"] * 3), rows(*["done"] * 5), rows(*[["verified"]] * 5),
                       rows(*["verified"] * 5)[::-1], [dict(r, extra=1) for r in rows(*["verified"] * 5)], ["verified"] * 5, None):
            with self.subTest(states=states):
                self.assertEqual(c.judge(good("fill", fields=states), "fill"), (False, False, "unclear"))
        self.assertEqual(c.judge(good("probe", fields=rows(*["untouched"] * 4, "uncertain")), "probe"),
                         (False, False, "unclear"))
        self.assertEqual(c.judge(good("fill"), "fill"), (True, False, None))

    def test_says_which_fields_were_filled(self):
        self.run_try()
        self.report = lambda a: good("fill", exit=6, stage="readback", done=False, setter="uncertain", failure="valueMismatch",
                                     at="Email", fields=rows("verified", "uncertain", *["untouched"] * 3))
        row = self.run_try("fill")
        self.assertEqual((row["ok"], row["next"], row["reason"], row["at"]), (False, True, "valueMismatch", "Email"))
        self.assertEqual(row["fields"], dict(zip(NAMES, ["verified", "uncertain"] + ["untouched"] * 3)))
        # An unclear press of the checkbox doesn't hide which text fields were filled.
        self.report = lambda a: good("fill", exit=6, stage="readback", done=False, setter="uncertain", failure="mirrorMismatch",
                                     at="Send me a copy", fields=rows(*["verified"] * 4, "uncertain"))
        row = self.run_try("fill")
        self.assertEqual((row["ok"], row["reason"], row["at"]), (False, "mirrorMismatch", "Send me a copy"))
        self.assertEqual(row["fields"], dict(zip(NAMES, ["verified"] * 4 + ["uncertain"])))
        # The helper's watchdog ended it during the second write. Nobody saw Chrome end, so the kit ends as well.
        report = dict(schema="chrome3", mode="fill", site="ours", stage="write", end="stuck", reason="stuck", exit=6, quit=False, done=False,
                      setter="uncertain", fields=rows("uncertain", "uncertain", *["untouched"] * 3))
        self.assertEqual(c.judge(report, "fill"), (False, False, "stuck"))
        self.assertEqual(c.told(report), dict(zip(NAMES, ["uncertain"] * 2 + ["untouched"] * 3)))
        self.report = lambda a: good("fill", exit=6, done=False, failure="noMatch", at="Private label", fields=[dict(label="Private")])
        row = self.run_try("fill")
        self.assertEqual((row["fields"], row["at"]), (None, None))
        self.assertNotIn("Private", json.dumps(row))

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
        for bad in ("page=4", "page=41", "page=", "page=5.5", "page=05", "settle=16", "launch=31", "ax=none", "wait=5", "page", "form=other", "ax=plain",
                    "form=switch"):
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
        for form in ("password", "twice", "missing"):
            self.assertTrue(self.run_try("probe", "form=" + form)["ok"])
            self.assertEqual(got["page"], (200, c.FORMS[form]))

    def test_page_matches_the_helper(self):
        source = (Path(c.__file__).resolve().parents[1] / "helpers/deskhand4/Deskhand.swift").read_text()
        field = r'ChromeField\(label: "(.*?)", role: "(.*?)", text: "(.*?)"\)'
        own, practice = (re.findall(field, source[source.index(a):source.index(b)]) for a, b in (
            ("let chromePlan = [", "let chromeRest = "), ("static let httpbin = ", "static func asked(")))
        self.assertEqual((len(re.findall(field, source)), len(own + practice)), (10, 10))
        self.assertEqual(tuple(label for label, _, _ in practice), c.SITES["httpbin"]["labels"])
        self.assertIn('var proof: String { echoes ? "%s" : "%s" }' % (c.SITES["ours"]["proof"], c.SITES["httpbin"]["proof"]), source)
        plan = own
        self.assertEqual(tuple(label for label, _, _ in plan), c.LABELS)
        page = c.PAGE.decode()
        self.assertIn('>%s</p>' % re.search(r'let chromeRest = "(.*)"', source).group(1), page)
        kinds = {}
        for label, role, text in plan:
            name = re.search(r'<label for="(\w+)">%s</label> <(input|textarea) id="\1"' % label, page)
            box = '<input id="%s" type="checkbox">' % name.group(1) in page
            self.assertEqual(role, "AXCheckBox" if box else "AXTextArea" if name.group(2) == "textarea" else "AXTextField")
            self.assertEqual(text == "on", box)
            start = "off, input events 0" if box else "empty"
            self.assertIn('<p id="%s-heard">%s heard: %s</p>' % (name.group(1), label, start), page)
            if box:
                self.assertIn('"%s"' % start, source)
            kinds[label] = name.group(2)
        self.assertEqual(kinds, {"Name": "input", "Email": "input", "Phone": "input", "Message": "textarea", "Send me a copy": "input"})
        self.assertIn('at.type === "checkbox" ? (at.checked ? "on" : "off") + ", input events " + ++copies :', page)
        # Every labelled control is either filled by the helper or left to a person by name.
        self.assertEqual(set(re.findall(r"<label for=[^>]*>(.*?)</label>", page)), set(c.LABELS) | set(c.BY_HAND))
        self.assertIn('replace(/\\n/g, " / ")', page)
        for part in ('<select id="topic">', '<input id="copy" type="checkbox">', '<button id="send">Send</button>'):
            self.assertIn(part, page)

    def test_forms_that_must_be_refused(self):
        def labels(form):
            return re.findall(r"<label for=[^>]*>(.*?)</label>", c.FORMS[form].decode())
        plain = labels("plain")
        self.assertEqual(plain, ["Name", "Email", "Phone", "Topic", "Send me a copy", "Message"])
        self.assertNotIn(b'type="password"', c.FORMS["plain"])
        self.assertEqual(c.FORMS["password"].count(b'type="password"'), 1)
        self.assertEqual(sorted(labels("password")), sorted(plain + ["Password"]))
        self.assertEqual(sorted(labels("twice")), sorted(plain + ["Phone"]))
        self.assertEqual(sorted(labels("missing") + ["Phone"]), sorted(plain))

    def test_settings_match_the_helper(self):
        source = (Path(c.__file__).resolve().parents[1] / "helpers/deskhand4/Deskhand.swift").read_text()
        for name, (default, low, high) in c.SETTINGS.items():
            self.assertIn("(%d...%d).contains(%s)" % (low, high, name), source)
            self.assertTrue(low <= default <= high)


if __name__ == "__main__":
    unittest.main()
