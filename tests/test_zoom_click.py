"""Offline native Zoom Click contract; never start Noteling or interact with the screen."""
import json
from unittest import mock

from synthetics import click, glance
from tests.test_click import ClickBase, prepared, PAGE_TOKEN, HIT_TOKEN

APP = "us.zoom.xos"


def native(name="Mute", *, fired=False):
    # Rowan's Calculator 7 receipts (Noteling 2c0f51c, 01-a/02-b/03-c).
    # Substitute app, bundle, name, label and test tokens; not live Zoom evidence.
    hit = dict(enabled=True, frame=[415, 705, 48, 48], kind="button", label=name,
               role="AXButton", visible=True)
    found = dict(count=1, hits=[hit], match="exact", name=name, unique=True, visible=1)
    page = dict(app="Zoom", bundle=APP, documents=0, elements=26, kinds=dict(button=25, text=1),
                loading=False, ms=45 if fired else 42, onScreen=26, scale=2, sheetOpen=False,
                site="none", surface="window", tabs=0, truncated=False, window=[405, 518, 230, 408],
                withPageID=0)
    report = dict(exit=0, find=found, guard="safe", hit_token=HIT_TOKEN, ok=True,
                  page=page, page_token=PAGE_TOKEN)
    if fired:
        report.update(pressed=True, changed=False)
    return report


class ZoomClick(ClickBase):
    def auto(self):
        (self.home / "act-policy.json").unlink()

    def request(self, name):
        self.fake.prepare = native(name)
        self.fake.fire = native(name, fired=True)
        return self.ask(name, app=APP, why="Explicit test task")

    def test_allowlist_before_launch(self):
        for mode in ("ask", "auto"):
            if mode == "auto":
                self.auto()
            for name, app, role in (("End Meeting for All", APP, None), ("Leave now", APP, None),
                                    ("mute", APP, None), ("Mute", APP.upper(), None), ("Mute", APP, "link")):
                with self.subTest(mode=mode, name=name, app=app, role=role):
                    result = self.ask(name, app=app, **({"role": role} if role else {}))
                    self.assertEqual([], self.fake.calls)
                    self.assertEqual("zoom_control_refused", result["reason"])
        self.assertEqual([], self.questions())

    @mock.patch.object(click, "_open_request", return_value=None)  # isolate malformed receipts
    def test_wrong_target_never_asked(self, _open):
        for bad in ("browser", "implicit", "other", "label", "role", "ok", "count", "surface", "site", "host", "extra"):
            report = native()
            app = APP
            if bad == "browser":
                report = prepared()
            elif bad == "implicit":
                app = None
            elif bad == "other":
                report["page"]["bundle"] = "com.apple.Safari"
            elif bad == "surface":
                report["page"]["surface"] = "browser"
            elif bad == "site":
                report["page"]["site"] = "example.org"
            elif bad == "host":
                report["host"] = "example.org"
            elif bad == "label":
                report["find"]["hits"][0]["label"] = "Unmute"
            elif bad == "role":
                report["find"]["hits"][0]["role"] = "AXLink"
            elif bad == "ok":
                report["ok"] = False
            elif bad == "count":
                report["find"]["count"] = True
            else:
                report["find"]["hits"].append(None)
            self.fake.prepare = report
            with self.subTest(bad=bad):
                self.assertEqual("refused", self.ask("Mute", **({"app": app} if app else {}))["state"])
        self.assertEqual([], self.questions())

    def test_unmute_requires_authenticated_answer_even_in_auto(self):
        self.auto()
        r = self.request("Unmute")
        self.assertTrue(r["question_id"])
        self.assertIn(APP, self.questions()[0]["body"])
        self.assertIn("It asks because unmuting can share your microphone audio with other participants.",
                      self.questions()[0]["body"])
        self.assertEqual("waiting", self.fire(r["request"])["reason"])
        self.answer(r["question_id"], "yes Unmute")
        self.assertEqual("done", self.fire(r["request"])["state"])
        self.assertEqual(1, len(self.fake.fires()))

    def test_mute_binds_native_target_and_tokens(self):
        r = self.request("Mute")
        self.assertEqual(APP, r["host"])
        self.answer(r["question_id"], "yes Mute")
        result = self.fire(r["request"])
        self.assertEqual(("zoom_control", "done"), (result["route"], result["state"]))
        prepare, fire = self.fake.calls
        for args in (prepare, fire):
            self.assertEqual(APP, args[args.index("--app") + 1])
            self.assertEqual("Mute", args[args.index("--click") + 1])
        self.assertEqual(prepare[prepare.index("--token") + 1], fire[fire.index("--token") + 1])
        self.assertEqual(PAGE_TOKEN + "," + HIT_TOKEN, fire[fire.index("--expect") + 1])
        self.assertEqual("Mute", fire[fire.index("--named-approval") + 1])
        self.assertIn("--require-front", fire)
        self.assertIn("--require-front", prepare)

    def test_internal_press_receipt_only_after_success(self):
        receipt = getattr(click, "zoom_press_receipt", lambda *_: None)
        self.assertIsNone(receipt(self.store, "click-missing"))
        r = self.request("Mute")
        self.assertIsNone(receipt(self.store, r["request"]))
        self.answer(r["question_id"], "yes Mute")
        result = self.fire(r["request"])
        self.assertEqual(dict(name="Mute", hit_token=HIT_TOKEN, pressed=True, changed=False, exit=0),
                         receipt(self.store, r["request"]))
        for public in (r, result, click.recent(self.store)):
            self.assertNotIn(HIT_TOKEN, json.dumps(public))

    def test_internal_receipt_excludes_browser(self):
        r = self.ask("Next")
        self.answer(r["question_id"], "yes Next")
        self.assertEqual("done", self.fire(r["request"])["state"])
        self.assertIsNone(getattr(click, "zoom_press_receipt", lambda *_: {})(self.store, r["request"]))

    def test_press_without_observable_change_is_spent(self):
        r = self.request("Mute")
        self.answer(r["question_id"], "yes Mute")
        result = self.fire(r["request"])
        self.assertEqual("done", result["state"])
        self.assertIs(result["pressed"], True)
        self.assertIs(result["changed"], False)
        self.assertEqual("already_used", self.fire(r["request"])["reason"])
        self.assertEqual(1, len(self.fake.fires()))

    @mock.patch.object(click, "_open_request", return_value=None)
    def test_inconsistent_native_find(self, _open):
        for field, value in (("name", "Unmute"), ("kind", "link"), ("visible", 0)):
            report = native()
            found = report["find"]
            target = found["hits"][0] if field == "kind" else found
            target[field] = value
            self.fake.prepare = report
            with self.subTest(field=field):
                self.assertEqual("refused", self.ask("Mute", app=APP)["state"])
        self.assertEqual([], self.questions())

    def test_no_window(self):
        self.fake.prepare = dict(ok=False, exit=3, reason="no_app_window")
        self.assertEqual("no_app_window", self.ask("Mute", app=APP)["reason"])
        self.assertEqual([], self.questions())

    def test_app_ambiguous_prepare(self):
        self.fake.prepare = dict(ok=False, exit=12, reason="app_ambiguous")
        r = self.ask("Mute", app=APP)
        self.assertEqual(("refused", "app_ambiguous"), (r["state"], r["reason"]))
        self.assertIn("more than one", r["explanation"])
        self.assertEqual([], self.questions())

    def test_app_ambiguous_fire_is_terminal(self):
        self.auto()
        with mock.patch.object(click, "idle", return_value=600):
            for reason, pressed, expected in (("app_ambiguous", False, "refused"),
                                              ("state_changed", False, "unknown"),
                                              ("app_ambiguous", True, "unknown")):
                r = self.request("Mute")
                self.fake.fire = dict(ok=False, exit=12, reason=reason, pressed=pressed)
                result = self.fire(r["request"])
                self.assertEqual(expected, result["state"])
                if expected == "refused":
                    self.assertEqual("app_ambiguous", result["reason"])
                    self.assertIs(result["pressed"], False)
                self.fire(r["request"])
        self.assertEqual(3, len(self.fake.fires()))

    def test_not_front_terminal(self):
        self.auto()
        r = self.request("Mute")
        self.fake.fire = dict(ok=False, exit=9, reason="not_front", pressed=False)
        with mock.patch.object(click, "idle", return_value=600):
            result = self.fire(r["request"])
            self.assertEqual(("refused", "not_front", False),
                             (result["state"], result["reason"], result["pressed"]))
            self.fire(r["request"])
        self.assertEqual(1, len(self.fake.fires()))

    def test_leave_yield_then_guard_is_terminal(self):
        self.auto()
        r = self.request("Leave Meeting")
        self.assertEqual("policy_auto", r["reason"])
        self.fake.fire = dict(ok=False, exit=10, reason="user_active", pressed=False)
        with mock.patch.object(click, "idle", return_value=600):
            yielded = self.fire(r["request"])
            self.assertEqual(("zoom_control", "asked"), (yielded["route"], yielded["state"]))
            self.fake.fire = dict(ok=False, exit=7, pressed=False)
            self.assertEqual("guard_refused", self.fire(r["request"])["reason"])
            self.fire(r["request"])
        self.assertEqual(2, len(self.fake.fires()))

    def test_old_browser_approval_not_replayed(self):
        r = self.request("Mute")
        self.answer(r["question_id"], "yes Mute")
        record = self.record(r["request"])
        record["route"] = "browser_control"
        self.store.db.execute("UPDATE clicks SET data=? WHERE id=?", (json.dumps(record), r["request"]))
        self.assertEqual("refused", self.fire(r["request"])["state"])
        self.assertEqual([], self.fake.fires())

    def test_version_floor_both_phases(self):
        reader = click.LaunchReader(app=str(self.home))
        with mock.patch.object(reader, "_hold"), mock.patch.object(reader, "_launch") as launch:
            for phase in ("--prepare", "--fire"):
                args = ["--click", "Mute", phase, "--app", APP]
                with mock.patch.object(glance, "app_version", return_value=(0, 10, 39)):
                    with self.subTest(phase=phase), self.assertRaises(glance.GlanceError):
                        reader(args)
                with mock.patch.object(glance, "app_version", return_value=(0, 10, 40)):
                    reader(args)
            self.assertEqual(2, launch.call_count)
