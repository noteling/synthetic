"""Browser forms f1 (docs/forms.md): Deskhand's browser modes --fields and --fill, and the localhost fixture pages.

Default discovery builds a temporary helper with live operations stubbed after argument checks.
Only --selftest and early refusals are expected. SYNTHETICS_LIVE_FIELDS=1 additionally runs real
--fields on Safari and Chrome: manual only, on an isolated Mac with disposable fixture pages.
This can access browser contents and change Chrome accessibility state. Skip builds without swiftc."""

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


def offline_source(source):
    # Keep Swift's actual parser and pure policy checks. Replace each live body
    # before compilation, including non-AX operations like open and capture.
    for name in ("preflight", "openApp", "press", "type", "read", "dump", "capture", "fields", "fill"):
        start = source.index("\nfunc " + name + "(")
        body = source.index("\n", start + 1) + 1
        if not source[start:body].endswith(" -> Never {\n"):
            raise AssertionError("review offline stub for " + name)
        if name in ("press", "type", "capture"):
            guard, _ = source[body:].split("\n", 1)
            if not guard.startswith("    guard ") or "refuse(.usage," not in guard:
                raise AssertionError("review offline guard for " + name)
            body += len(guard) + 1
        stop = source.index("\n}", body)
        source = source[:body] + '    refuse(.failed, "live_operation")' + source[stop:]
    return source


@unittest.skipUnless(swiftc(), "swiftc (macOS) required to build the helper")
class HelperBuild(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="forms-helper-")
        cls.addClassCleanup(tmp.cleanup)
        cls.binary = os.path.join(tmp.name, "Deskhand")
        source = Path(tmp.name) / "Deskhand.swift"
        source.write_text(offline_source((HELPER / source.name).read_text()))
        cls.compile_helper(source, cls.binary)

    @staticmethod
    def compile_helper(source, binary):
        done = subprocess.run([swiftc(), "-Onone", "-swift-version", "5", "-o", binary,
                               str(source), "-framework", "AppKit", "-framework",
                               "ApplicationServices", "-framework", "CoreGraphics"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)
        if done.returncode != 0:
            raise AssertionError("helper did not compile:\n" + done.stderr[-4000:])

    def run_helper(self, *args):
        done = subprocess.run([self.binary, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=60)
        lines = done.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, done.stdout)
        report = json.loads(lines[0])
        self.assertNotEqual(report.get("reason"), "live_operation", args)
        self.assertEqual(report["exit"], done.returncode, report)
        return report

    def test_offline_build_blocks_live_operations(self):
        for args in [("--fields", SAFARI), ("--fields", CHROME), ("--read", CALC),
                     ("--preflight",), ("--open", CALC), ("--dump", CALC),
                     ("--type", CALC, "--text", "1"), ("--press", CALC, "--label", "1"),
                     ("--capture", CALC, "--out", self.binary + ".png"),
                     ("--fill", SAFARI, "--host", "localhost", "--label", "A",
                      "--role", "AXTextField", "--text", "x")]:
            with self.subTest(args=args), self.assertRaisesRegex(AssertionError, "live_operation"):
                self.run_helper(*args)

    @unittest.skipUnless(os.environ.get("SYNTHETICS_LIVE_FIELDS") == "1", "manual browser AX test")
    def test_live_fields_accepts_browsers(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = os.path.join(tmp, "Deskhand")
            self.compile_helper(HELPER / "Deskhand.swift", binary)
            for bundle in (SAFARI, CHROME):
                # Do not log browser contents, even on failure.
                done = subprocess.run([binary, "--fields", bundle], stdin=subprocess.DEVNULL,
                                      capture_output=True, timeout=60)
                self.assertGreaterEqual(done.returncode, 0)
                self.assertNotEqual(done.returncode, USAGE)
                self.assertEqual(json.loads(done.stdout)["exit"], done.returncode)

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
