"""Browser forms f1 (docs/forms.md): Deskhand's browser modes --fields and --fill, and the localhost fixture pages.

The helper is compiled from source into a temp folder and run only in ways that touch nothing on screen: its
--selftest (the pure label, text, host and argument rules) and argument refusals that happen before any AX call.
The live read-back on the fixture needs the owner's Accessibility grant for the frozen build, so it runs in the f3
kit, never here. Skipped where swiftc is missing (not macOS)."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "helpers" / "deskhand"
SAFARI, CHROME, CALC = "com.apple.Safari", "com.google.Chrome", "com.apple.calculator"
USAGE = 2


def swiftc():
    return shutil.which("swiftc") if sys.platform == "darwin" else None


@unittest.skipUnless(swiftc(), "swiftc (macOS) required to build the helper")
class HelperBuild(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="forms-helper-")
        cls.binary = os.path.join(cls.tmp, "Deskhand")
        done = subprocess.run([swiftc(), "-Onone", "-swift-version", "5", "-o", cls.binary,
                               str(HELPER / "Deskhand.swift"), "-framework", "AppKit", "-framework",
                               "ApplicationServices", "-framework", "CoreGraphics"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
        if done.returncode != 0:
            raise AssertionError("helper did not compile:\n" + done.stderr[-4000:])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_helper(self, *args):
        # Even a read-only --fields on a supported browser enters live AX.
        if args[:1] == ("--fields",):
            self.assertIn(args, (("--fields", CALC), ("--fields", "com.microsoft.edgemac")),
                          "only offline --fields refusals may run in discovery")
        done = subprocess.run([self.binary, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=60)
        lines = done.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, done.stdout)
        report = json.loads(lines[0])
        self.assertEqual(report["exit"], done.returncode, report)
        return report

    def test_selftest_covers_the_form_rules(self):
        report = self.run_helper("--selftest")
        self.assertEqual(report["exit"], 0, report)
        timing = report["timing"]
        self.assertGreaterEqual(timing["native_ms"], 0)
        self.assertEqual((timing["typing_ms"], timing["sleep_ms"]), (0, 0))
        self.assertEqual(report["selftest"], "ok")
        self.assertGreaterEqual(report["checks"], 29, "the form checks are part of the self-test")

    def test_browsers_get_only_fields_fill_and_capture(self):
        for bundle in (SAFARI, CHROME):
            for args in (["--open", bundle], ["--read", bundle], ["--dump", bundle],
                         ["--press", bundle, "--label", "Submit"], ["--type", bundle, "--text", "a"]):
                with self.subTest(args=args):
                    report = self.run_helper(*args)
                    self.assertEqual((report["exit"], report["reason"]), (USAGE, "bad_arguments"))

    def test_fields_rejects_non_browsers(self):
        # --selftest checks isForms for Safari and Chrome without opening a page.
        # A successful --fields invocation belongs only in the live kit.
        report = self.run_helper("--fields", CALC)
        self.assertEqual((report["exit"], report["reason"]), (USAGE, "bad_arguments"))
        report = self.run_helper("--fields", "com.microsoft.edgemac")
        self.assertEqual((report["exit"], report["reason"]), (USAGE, "app_not_allowed"))

    def test_fill_arguments_are_checked_before_anything_else(self):
        base = ["--fill", SAFARI, "--host", "localhost"]
        one = ["--label", "Caller", "--role", "AXTextField", "--text", "Ann"]
        bad = [
            base,                                                                   # no field
            base + one[:-1],                                                        # arity
            base + one + ["--label", "Caller:", "--role", "AXTextField", "--text", "B"],   # same label twice
            base + ["--label", "Pw", "--role", "AXSecureTextField", "--text", "x"],      # password role
            base + ["--label", "A", "--role", "AXTextField", "--text", "x\ny"],          # newline outside a text area
            base + ["--label", "A", "--role", "AXTextArea", "--text", "x\ty"],           # control character
            base + ["--label", "A", "--role", "AXTextArea", "--text", "y" * 2001],        # too long
            base + ["--label", "", "--role", "AXTextField", "--text", "x"],              # empty label
            base + ["--label", "A", "--rolx", "AXTextField", "--text", "x"],             # misplaced flag
            base + ["--labex", "A", "--role", "AXTextField", "--text", "x"],
            base + ["--label", "A", "--role", "AXTextField", "--texx", "x"],
            ["--fill", SAFARI, "--host", "a b"] + one,                                  # bad host
            ["--fill", CALC, "--host", "localhost"] + one,                              # not a browser
        ]
        many = list(base)
        for i in range(21):
            many += ["--label", "F%d" % i, "--role", "AXTextField", "--text", "v"]
        bad.append(many)
        for args in bad:
            with self.subTest(args=args[:12]):
                report = self.run_helper(*args)
                self.assertEqual(report["exit"], USAGE, report)
                self.assertIn(report["reason"], ("bad_fill", "bad_arguments"), report)

    def test_calculator_commands_are_unchanged(self):
        self.assertEqual(self.run_helper("--press", CALC, "--label", "Delete")["reason"], "label_not_allowed")
        self.assertEqual(self.run_helper("--type", CALC, "--text", "4a")["reason"], "text_not_allowed")
        self.assertEqual(self.run_helper("--capture", CALC, "--out", "rel.png")["reason"], "out_not_allowed")


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inputs, self.labels, self.text = [], {}, []
        self._label = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("input", "textarea"):
            self.inputs.append(dict(a, tag=tag))
        if tag == "label":
            self._label = a.get("for")
            self.labels[self._label] = ""

    def handle_endtag(self, tag):
        if tag == "label":
            self._label = None

    def handle_data(self, data):
        if self._label is not None:
            self.labels[self._label] += data


def parse(name):
    page = Page()
    page.feed((HELPER / "fixture" / name).read_text(encoding="utf-8"))
    return page


class Fixture(unittest.TestCase):
    """The fixture holds one field of each kind the f3 kit proves, and the cases that must refuse."""

    def test_form_page_has_every_label_kind(self):
        page = parse("form.html")
        by_id = {i.get("id"): i for i in page.inputs if i.get("id")}
        self.assertEqual(page.labels["caller"].strip(), "Caller *")                   # <label for>, required mark
        self.assertEqual(page.labels["short"].strip(), "Short description:")           # trailing colon
        self.assertTrue(by_id["short"].get("value"), "a prefilled field, to report replaced")
        self.assertIn("Category", [i.get("aria-label") for i in page.inputs])        # aria-label
        self.assertIn("Location", [i.get("placeholder") for i in page.inputs])       # placeholder only
        self.assertEqual(by_id["details"]["tag"], "textarea")
        self.assertEqual(by_id["assign"].get("role"), "combobox")
        self.assertEqual([v.strip() for v in page.labels.values()].count("Phone"), 2)  # not unique
        self.assertIn("disabled", by_id["ticket"])
        hidden = [i for i in page.inputs if i.get("type") == "password"]
        self.assertEqual(len(hidden), 1)
        self.assertEqual(hidden[0].get("class"), "hidden")                           # a hidden one doesn't count

    def test_signin_page_has_a_visible_password_field(self):
        page = parse("signin.html")
        pw = [i for i in page.inputs if i.get("type") == "password"]
        self.assertEqual(len(pw), 1)
        self.assertNotIn("class", pw[0])


if __name__ == "__main__":
    unittest.main()
