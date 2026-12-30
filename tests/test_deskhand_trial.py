import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from synthetics import deskhand as d
from synthetics import deskhand_trial as t


APP = "/Applications/Deskhand 4.app"
SHA = "e"*64
CHILD = "f"*64
DR = "102b7f2bf78ce4102bf69d0f25a03eb7bd523298a6e92f88b07ff2a3d6243ea3"
RELEASE12_CHILD = "0bace10b3a0f3808e7891348da43cd90eaf8a615e0c84f1f238c0bc436b40abe"


class Trial(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.calls = []
        self.lock = Mock()
        self.idle = Mock(return_value=600)
        self.open = Mock()
        self.pin = Mock(return_value=None)
        self.bad = None
        self.sample = Mock(return_value=(600, 0, 0))
        self.signed = Mock(return_value=True)
        self.cfg = dict(helper=APP, sha256=SHA)

    def launch(self, args):
        self.lock.close.assert_not_called()
        cmd = args[0]
        self.calls.append(cmd)
        if cmd == self.bad:
            return getattr(self, "failure", dict(exit=-1, reason="Cedar", pixels="raw screen"))
        if cmd == "--capture-display":
            data = d.PNG + b"raw screen"
            Path(args[-1]).write_bytes(data)
            return dict(exit=0, path=args[-1], display="main", sha256=hashlib.sha256(data).hexdigest())
        return dict(exit=0, accessibility=True, screen_recording=True, post_event=True, fixture_value=True, value_receipt=True,
                    revealed=True, status="verified", fields=[dict(read_back_ok=True, method="AXValue")], ignored="Cedar")

    def trial(self, success=False):
        buf = io.StringIO()
        with patch.object(d, "_lock", return_value=self.lock), patch.object(d, "_idle", self.idle), \
                patch.object(d, "helper_check", self.pin), patch.object(d, "_launch", return_value=self.launch), \
                patch.object(t, "sample", self.sample, create=True), patch.object(t, "signed", self.signed, create=True), \
                redirect_stdout(buf):
            self.assertEqual(t.run(self.cfg, self.root, "private-url", self.open), success)
        self.lock.close.assert_called_once()
        for secret in ("Cedar", "private-url", "raw screen"):
            self.assertNotIn(secret, buf.getvalue())
        return [json.loads(line) for line in buf.getvalue().splitlines()]

    def test_write_outcome(self):
        self.bad = "--fixture-fill"
        for code, status, cause, expected in (
                (5, "not_attempted", "focus_moved", "not_attempted"),
                (6, "write_uncertain", "not_idle", "write_uncertain"),
                (6, "acted_then_stopped", "fixture_changed", "acted_then_stopped"),
                (6, "not_attempted", "not_idle", "unknown"),
                (5, "acted_then_stopped", "not_idle", "unknown"),
                (6, "Cedar", "not_idle", "unknown"),
                (6, "write_uncertain", "Cedar", "unknown"),
                (-1, None, "timeout", "unknown"),
                (0, None, None, "unknown")):
            with self.subTest(code=code, status=status, cause=cause):
                self.lock.reset_mock()
                self.failure = dict(exit=code, reason=cause, fixture_input="window", fixture_point="readback")
                if status:
                    self.failure["status"] = status
                row = self.trial()[-1]
                self.assertEqual((row["action"], row.get("exit"), row.get("status")), ("fill", code, expected))
                self.assertEqual(row.get("reason"), None if cause == "Cedar" else cause)
                if cause == "fixture_changed":
                    self.assertEqual(row.get("fixture_input"), "window")
                self.assertNotIn("--capture-display", self.calls)

    def test_verified_fill_then_input(self):
        self.sample.side_effect = [(600, 0, 0)] * 7 + [(600, 1, 0)]
        row = self.trial()[-1]
        self.assertEqual((row["action"], row["stage"], row.get("status")),
                         ("fill", "input_after", "acted_then_stopped"))

    def test_fixture_refusal_site(self):
        for action in ("click", "fill"):
            self.bad = "--fixture-" + action
            points = ("initial", "before_press", "after_press") if action == "click" else (
                "initial", "before_focus", "after_focus", "after_cmd_a", "before_key", "readback")
            for point in points:
                for cause in ("url", "window", "web_area", "prior_target", "hardware_idle", "missing_web_area"):
                    with self.subTest(action=action, point=point, cause=cause):
                        self.failure = dict(exit=5, reason="fixture_changed", fixture_input=cause,
                                            fixture_point=point, key_index=2 if point == "before_key" else 0)
                        self.lock.reset_mock()
                        row = self.trial()[-1]
                        self.assertEqual(row.get("fixture_input"), cause)
                        self.assertEqual(row.get("fixture_point"), point)
                        self.assertEqual(row.get("key_index"), 2 if point == "before_key" else None)
                        self.assertEqual(self.calls[-1], self.bad)

    def test_fixture_site_closed(self):
        self.bad = "--fixture-fill"
        for reason, cause, point, index in (
            ("fixture_changed", ["Cedar"], "before_key", 2),
            ("fixture_changed", "window", "private-url", 2),
            ("fixture_changed", "url", "before_press", 2),
            ("focus_moved", "url", "before_key", 2),
            ("fixture_changed", "url", "before_key", True),
            ("fixture_changed", "url", "before_key", 5),
        ):
            self.failure = dict(exit=5, reason=reason, fixture_input=cause,
                                fixture_point=point, key_index=index)
            self.lock.reset_mock()
            row = self.trial()[-1]
            self.assertNotIn("key_index", row)
            if type(index) is int and index == 2:
                self.assertNotIn("fixture_input", row)
                self.assertNotIn("fixture_point", row)

    def test_wrong_capture_digest(self):
        launch = self.launch

        def wrong_digest(args):
            report = launch(args)
            if args[0] == "--capture-display":
                report["sha256"] = "0" * 64
            return report

        with patch.object(self, "launch", wrong_digest):
            row = self.trial()[-1]
        self.assertEqual((row["action"], row["stage"], row["exit"]), ("capture", "perform", 0))

    def test_nonzero_with_all_grants(self):
        self.bad = "--preflight"
        self.failure = dict(exit=5, accessibility=True, post_event=True, fixture_value=True, value_receipt=True, screen_recording=True)
        row = self.trial()[-1]
        self.assertEqual((row["action"], row["stage"], row["exit"]), ("preflight", "perform", 5))
        self.open.assert_not_called()
        self.assertEqual(self.calls, ["--preflight"])

    def test_signature_verification_failure(self):
        self.signed.side_effect = t.signed
        with patch.object(t.os.path, "realpath", side_effect=lambda p: p), \
                patch.object(t, "DR_SHA", hashlib.sha256(b"fixture\n").hexdigest()), \
                patch.object(t.subprocess, "run") as run:
            run.side_effect = [Mock(stdout=b"Executable=x\ndesignated => fixture\n"),
                               t.subprocess.CalledProcessError(1, "codesign")]
            row = self.trial()[-1]
        self.assertEqual(row["stage"], "helper_check")
        self.assertEqual(self.calls, [])
        self.assertEqual([c.args[0][1] for c in run.call_args_list], ["-dr-", "--verify"])
        for call in run.call_args_list:
            self.assertIs(call.kwargs.get("check"), True)

    def test_old_helper(self):
        self.bad = "--preflight"
        self.failure = dict(exit=0, accessibility=True, screen_recording=True, post_event=True)
        self.assertEqual(self.trial()[-1]["action"], "preflight")
        self.open.assert_not_called()

    def test_value1_helper(self):
        self.bad = "--preflight"
        self.failure = dict(exit=0, accessibility=True, screen_recording=True, post_event=True, fixture_value=True)
        self.assertEqual(self.trial()[-1]["action"], "preflight")
        self.open.assert_not_called()

    def test_missing_receipt(self):
        self.bad = "--fixture-fill"
        self.failure = dict(exit=0, fields=[dict(read_back_ok=True, method="AXValue")])
        self.assertEqual(self.trial()[-1].get("status"), "unknown")
        self.assertNotIn("--capture-display", self.calls)

    def test_value_only(self):
        self.bad = "--fixture-fill"
        for field in (dict(read_back_ok=True), dict(read_back_ok=True, method="keys"),
                      dict(read_back_ok=True, method="AXValue", typed=1)):
            with self.subTest(field=field):
                self.calls.clear()
                self.lock.reset_mock()
                self.failure = dict(exit=0, status="verified", fields=[field])
                self.assertEqual(self.trial()[-1]["action"], "fill")
                self.assertEqual(self.calls, ["--preflight", "--fixture-click", self.bad])

    def test_reveal_focus(self):
        self.assertIn(b"field.hidden=false;field.focus()", t.PAGE)

    def test_steps(self):
        rows = self.trial(True)
        self.assertEqual([r["action"] for r in rows], ["preflight", "open", "click", "fill", "capture"])
        for r in rows:
            keys = {"action", "target", "result", "ms", "capture_path"}
            if r["action"] == "fill":
                keys.update(("before", "after"))
                self.assertEqual(r.get("before"), dict(hid_seconds=600, hid=0, combined=0))
                self.assertEqual(r.get("after"), r["before"])
            self.assertEqual(set(r), keys)
        self.assertTrue(Path(rows[-1]["capture_path"]).is_file())
        self.assertEqual(self.calls, ["--preflight", "--fixture-click", "--fixture-fill", "--capture-display"])

    def test_post_fill_stop(self):
        self.idle.side_effect = [600]*7 + [0]
        with patch.object(t.time, "sleep") as sleep:
            row = self.trial()[-1]
        sleep.assert_not_called()
        self.assertEqual(self.calls, ["--preflight", "--fixture-click", "--fixture-fill"])
        self.assertEqual(row.get("stage"), "idle_after")
        self.assertEqual(row.get("exit"), 0)

    def test_helper_stop(self):
        for code, reason in ((5, "fixture_changed"), (6, "value_mismatch"), (-1, "timeout"),
                             (5, "private"), (5, ["Cedar"])):
            with self.subTest(reason=reason):
                self.lock.reset_mock()
                self.bad = "--fixture-fill"
                self.failure = dict(exit=code, reason=reason, fields=["Cedar"], url="private-url")
                row = self.trial()[-1]
                self.assertEqual(row.get("stage"), "perform")
                self.assertEqual(row.get("exit"), code)
                self.assertEqual(row.get("reason"), reason if reason in ("fixture_changed", "value_mismatch", "timeout") else None)
                self.assertEqual(self.calls[-1], self.bad)

    def test_fixture_stop_observations(self):
        self.bad = "--fixture-fill"
        for sample, state, timing, expected in (
            (59, "below", dict(sleep_ms=171, typing_ms=7, extra="Cedar"), {"sleep_ms": 171, "typing_ms": 7}),
            (60, "ready", dict(sleep_ms=0, typing_ms=0), {"sleep_ms": 0, "typing_ms": 0}),
            (None, "unknown", dict(sleep_ms=True, typing_ms="Cedar"), {}),
            (RuntimeError("Cedar"), "unknown", ["Cedar"], {}),
        ):
            with self.subTest(state=state):
                self.lock.reset_mock()
                self.calls.clear()
                self.idle.side_effect = [600]*7 + [sample]
                self.failure = dict(exit=5, reason="fixture_changed", timing=timing)
                row = self.trial()[-1]
                self.assertEqual(row.get("idle_on_stop"), state)
                self.assertEqual({k: row[k] for k in ("sleep_ms", "typing_ms") if k in row}, expected)
                self.assertEqual(row.get("reason"), "fixture_changed")
                self.assertEqual(self.calls, ["--preflight", "--fixture-click", "--fixture-fill"])

    def test_stop_stages(self):
        for reason in ("helper_check", "idle_before", "perform", "idle_after"):
            with self.subTest(reason=reason):
                self.lock.reset_mock()
                self.pin.return_value = "Cedar" if reason == "helper_check" else None
                self.idle.side_effect = [59] if reason == "idle_before" else [60, 59] if reason == "idle_after" else None
                self.open.side_effect = RuntimeError("private-url") if reason == "perform" else None
                row = self.trial()[-1]
                self.assertEqual(row.get("stage"), reason)
                self.assertEqual(row.get("exit"), 0 if reason == "idle_after" else None)

    def test_idle(self):
        for value in (59, None, float("nan")):
            self.lock.reset_mock()
            self.idle.return_value = value
            self.trial()
        self.assertFalse(self.calls)
        self.open.assert_not_called()

    def test_activity(self):
        self.open.side_effect = lambda url: setattr(self.idle, "return_value", 1)
        self.trial()
        self.assertEqual(self.calls, ["--preflight"])

    def test_pin(self):
        self.open.side_effect = lambda url: setattr(self.pin, "return_value", "changed")
        self.trial()
        self.assertEqual(self.calls, ["--preflight"])

    def test_uncertain(self):
        self.bad = "--fixture-click"
        self.assertEqual(self.trial()[-1]["result"], "stopped")
        self.assertEqual(self.calls, ["--preflight", "--fixture-click"])

    def test_build_identity(self):
        import plistlib
        src = Path(t.__file__).resolve().parents[1] / "helpers" / "deskhand4"
        info = plistlib.loads((src / "Info.plist").read_bytes())
        for key, expected in (("CFBundleIdentifier", "local.synthetics.deskhand4"),
                              ("CFBundleDisplayName", "Deskhand 4"), ("CFBundleName", "Deskhand 4")):
            with self.subTest(key=key):
                self.assertEqual(info.get(key), expected)

    @unittest.skipUnless(hasattr(t.fcntl, "F_GETPATH"), "Darwin job log")
    def test_trial_placement(self):
        job = self.root / "jobs" / "job-test"
        job.mkdir(mode=0o700, parents=True)
        log = job / "log.txt"
        log.touch()
        with patch.object(t.fcntl, "fcntl", return_value=bytes(log)), \
                patch.object(t.os, "fstat", return_value=log.stat()), \
                patch.object(t, "run") as run, patch.object(t, "agenda") as viewer:
            for app, sha, mode in ((str(self.root / "deskhand-v4b/Deskhand.app"), SHA, "passive18"),
                                   (APP + "/", SHA, "passive18"), (APP, SHA, None), (APP, SHA, "agenda"),
                                   (APP, SHA, "viewer"), (APP, SHA, "safari")):
                self.assertFalse(t.main(app, sha, mode, CHILD))
            viewer.assert_not_called()
            self.assertIs(t.main(APP, SHA, "passive18", CHILD), viewer.return_value)
            viewer.assert_called_once_with(dict(self.cfg, child=CHILD, job=str(job.resolve())))
            run.assert_not_called()

    def test_one_installed_place(self):
        """The helper and its viewer refuse to run anywhere else, so all three must name the same place."""
        src = Path(t.__file__).resolve().parents[1] / "helpers" / "deskhand4"
        self.assertEqual(t.APP, APP)
        self.assertIn('private let parentPath = "%s"' % APP, (src / "Deskhand.swift").read_text())
        self.assertIn('private let home = "%s/Contents"' % APP, (src / "AgendaViewer.swift").read_text())

    def test_another_release_or_another_viewer(self):
        """What the caller names is compared with the installed program itself, not with a log."""
        app = self.root / "Deskhand 4.app"
        binary, viewer = app / d.BINARY, app / "Contents/Helpers/AgendaViewer.app"
        for path in (binary, viewer / "Contents/MacOS/AgendaViewer"):
            path.parent.mkdir(parents=True)
            path.write_bytes(path.name.encode())
        good, child = (hashlib.sha256(x).hexdigest() for x in (b"Deskhand", b"AgendaViewer"))
        with patch.object(t, "APP", str(app)), patch.object(t, "VIEWER", str(viewer)), patch.object(d, "_lock"), \
                patch.object(t, "signed", return_value=True), patch.object(t.subprocess, "run"), \
                patch.object(t, "agenda_idle", return_value=True), patch.object(d, "Launcher") as launch, redirect_stdout(io.StringIO()):
            launch.return_value.return_value = {"exit": 1}
            for sha, inner in ((SHA, child), ("", child), (None, child), (good, CHILD), (good, ""), (good, None)):
                self.assertFalse(t.agenda(dict(helper=str(app), sha256=sha, child=inner, job="j")))
            launch.assert_not_called()
            self.assertFalse(t.agenda(dict(helper=str(app), sha256=good, child=child, job="j")))
            launch.return_value.assert_called_once()
            launch.reset_mock()
            (viewer / "Contents/MacOS/AgendaViewer").unlink()
            self.assertFalse(t.agenda(dict(helper=str(app), sha256=good, child=child, job="j")))
            launch.assert_not_called()

    @unittest.skipUnless(os.path.exists("/usr/bin/codesign") and shutil.which("clang"), "macOS tools required")
    def test_what_the_signature_says_of_the_viewer(self):
        """Real signatures, ad hoc but with a rule that names the identifier, as our team's have. A damaged viewer fails. Another
        one that is signed under the same name passes, so the viewer needs its own pin (child_signed)."""
        def make(name, code):
            app = self.root / name / "Deskhand 4.app"
            inner = app / "Contents/Helpers/AgendaViewer.app"
            for place, exe, text, info in ((app, "Deskhand", "return 0;", "Info.plist"), (inner, "AgendaViewer", code, "Viewer.plist")):
                (place / "Contents/MacOS").mkdir(parents=True)
                shutil.copy(src / info, place / "Contents/Info.plist")
                c = self.root / "x.c"
                c.write_text("int main(void){%s}" % text)
                subprocess.run(["clang", "-o", str(place / "Contents/MacOS" / exe), str(c)], check=True)
            for place, ident in ((inner, ".viewer"), (app, "")):
                subprocess.run(["codesign", "-f", "-s", "-", "--identifier", "local.synthetics.deskhand4" + ident,
                                '-r=designated => identifier "local.synthetics.deskhand4%s"' % ident, str(place)],
                               check=True, capture_output=True)
            return app
        src = Path(t.__file__).resolve().parents[1] / "helpers" / "deskhand4"
        one, again, two = make("1", "return 1;"), make("2", "return 1;"), make("3", "return 2;")

        def whole(app):
            line = subprocess.run(["codesign", "-dr-", str(app)], capture_output=True, text=True).stdout.splitlines()[-1]
            rule = line.split("designated => ")[1]
            with patch.object(t, "APP", str(app)), patch.object(t, "DR_SHA", hashlib.sha256(rule.encode() + b"\n").hexdigest()):
                try:
                    return t.signed()
                except subprocess.CalledProcessError:
                    return False
        self.assertTrue(whole(one))
        viewer = again / "Contents/Helpers/AgendaViewer.app"
        shutil.rmtree(viewer)
        shutil.copytree(two / "Contents/Helpers/AgendaViewer.app", viewer)
        self.assertTrue(whole(again), "another viewer under the same name")
        exe = one / "Contents/Helpers/AgendaViewer.app/Contents/MacOS/AgendaViewer"
        data = bytearray(exe.read_bytes())
        data[1000] ^= 1
        exe.write_bytes(data)
        self.assertFalse(whole(one), "one byte of the viewer")

    def test_viewer_pins(self):
        # Only the exact pair and original DR may reach even mocked preflight.
        for dr, child, allowed in ((DR, RELEASE12_CHILD, False), (DR, "a"*64, False),
                                   ("c"*64, CHILD, False), (DR, CHILD, True)):
            with self.subTest(dr=dr, child=child), redirect_stdout(io.StringIO()), \
                    patch.object(d, "_lock"), patch.object(d, "helper_check", return_value=None), \
                    patch.object(t.os.path, "realpath", side_effect=lambda p: p), \
                    patch.object(Path, "read_bytes", return_value=b"viewer"), \
                    patch.object(t.subprocess, "run") as codesign, \
                    patch.object(t.hashlib, "sha256") as digest, \
                    patch.object(t, "agenda_idle", return_value=True), patch.object(d, "Launcher") as launch:
                codesign.return_value.stdout = b"Executable=x\ndesignated => fixture\n"
                digest.return_value.hexdigest.side_effect = [dr, child]
                launch.return_value.return_value = {"exit": 1}
                self.assertIs(t.agenda(dict(self.cfg, child=CHILD)), False)
                if allowed:
                    launch.return_value.assert_called_once_with(["--preflight", "--passive18"])
                else:
                    launch.assert_not_called()

    def test_sources(self):
        quiet = (60, 0, 0)
        for sample in [(59, 0, 0), (float("inf"), 0, 0), (float("nan"), 0, 0),
                       (60, 1<<20, 0), (60, 0, 1<<20), RuntimeError("Cedar")]:
            for index in range(10):
                with self.subTest(index=index, sample=sample):
                    self.lock.reset_mock()
                    self.calls.clear()
                    self.open.reset_mock()
                    self.sample.side_effect = [quiet]*index + [sample]
                    row = self.trial()[-1]
                    self.assertEqual(row["stage"], "input_after" if index%2 else "input_before")
                    self.assertEqual(len(self.calls)+self.open.call_count, (index+1)//2)

    def test_signature_changed(self):
        self.signed.side_effect = [True]*3+[False]
        self.trial()
        self.assertEqual(self.calls, ["--preflight", "--fixture-click"])

    def test_grants(self):
        self.bad = "--preflight"
        for grant in ("accessibility", "post_event", "screen_recording"):
            self.lock.reset_mock()
            self.failure = dict(exit=0, accessibility=True, post_event=True, fixture_value=True, value_receipt=True, screen_recording=True)
            self.failure[grant] = False
            self.assertEqual(self.trial()[-1]["action"], "preflight")
            self.open.assert_not_called()

    def test_dr(self):
        dr = ('identifier "local.synthetics.deskhand4" and anchor apple generic and '
              'certificate 1[field.1.2.840.113635.100.6.2.6] /* exists */ and '
              'certificate leaf[field.1.2.840.113635.100.6.1.13] /* exists */ and '
              'certificate leaf[subject.OU] = "99DTFK53X4"')
        with patch.object(t.os.path, "realpath", side_effect=lambda p: p), patch.object(t.subprocess, "run") as run:
            run.return_value.stdout = ("Executable=x\ndesignated => "+dr+"\n").encode()
            signed = getattr(t, "signed", lambda: False)
            self.assertTrue(signed())
            self.assertEqual(run.call_args.args[0], ["/usr/bin/codesign", "--verify", "--strict", "--deep", "-R", "="+dr, APP])
            run.return_value.stdout = run.return_value.stdout.replace(b"99D", b"88D")
            self.assertFalse(signed())

    def test_redirect(self):
        with patch.object(t.os.path, "realpath", return_value="/elsewhere"), patch.object(t.subprocess, "run") as run:
            self.assertFalse(t.signed())
            run.assert_not_called()

    def test_sampler(self):
        with patch.object(t.ctypes, "CDLL") as load:
            cg = load.return_value
            age = cg.CGEventSourceSecondsSinceLastEventType
            flags = cg.CGEventSourceFlagsState
            age.return_value = 601.125
            flags.side_effect = [1, 2]
            self.assertEqual(t.sample(), (601.125, 1, 2))
            age.assert_called_once_with(1, 0xffffffff)
            self.assertEqual([c.args for c in flags.call_args_list], [(1,), (0,)])
            self.assertIs(age.restype, t.ctypes.c_double)
            self.assertIs(flags.restype, t.ctypes.c_uint64)

    def test_fill_failure_samples(self):
        self.bad = "--fixture-fill"
        for report in (dict(exit=-1, reason="timeout"), dict(exit=6, done=[], field=0),
                       dict(exit=5, done=["Cedar"], field=True)):
            self.lock.reset_mock()
            self.calls.clear()
            self.failure = report
            self.sample.side_effect = [(600, 0, 0)]*6 + [(601, 0, 0), (0, 1, 2)]
            row = self.trial()[-1]
            self.assertEqual(row.get("exit"), report["exit"])
            self.assertEqual(row.get("before"), dict(hid_seconds=601, hid=0, combined=0))
            self.assertEqual(row.get("after"), dict(hid_seconds=0, hid=1, combined=2))
            self.assertEqual(row["field"], 0 if report["exit"] == 6 else None)
            self.assertEqual(row["done"], [] if report["exit"] == 6 else None)
            self.assertEqual(self.calls, ["--preflight", "--fixture-click", "--fixture-fill"])

    def test_any_flag(self):
        self.sample.side_effect = [(600, 0, 0)]*6 + [(600, 0, 256)]
        row = self.trial()[-1]
        self.assertEqual(row["stage"], "input_before")
        self.assertEqual(row.get("before"), dict(hid_seconds=600, hid=0, combined=256))
        self.assertNotIn("--fixture-fill", self.calls)
