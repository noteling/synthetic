"""Slice B (Deskhand): one approved plan in one allow-listed Mac app (open, press, type, read, capture), under the
host-wide screen lock and a two-minute idle rule (B4 as changed by Codex event-2cbdd443). Temp homes only; the helper is a fake launcher (no AX, no TCC,
nothing on screen). Codex GO event-f189be4d, rulings B1-B5."""

import hashlib
import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import countersign, deskhand
from synthetics.capture import write_humans
from synthetics.mcp import Server, offered
from synthetics.store import Store

TELEGRAM_KEY = b"t" * 32
DESKTOP_KEY = b"d" * 32
OPT_IN = "deskhand.json"      # literal: the tests fail on behaviour, not on a missing name
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
BUNDLE = "com.apple.calculator"


def plan(out="shots/calc.png", text="42"):
    return [{"action": "open"}, {"action": "press", "label": "All Clear"}, {"action": "type", "text": text},
            {"action": "read"}, {"action": "capture", "out": out}]


def _until(hours=2):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def app_grant(kind="app_press", **changes):
    entry = {"id": "calc-" + kind.split("_")[1], "kind": kind, "app": "calculator", "until": _until(),
             "max_uses": 3}
    entry.update(changes)
    return entry


class FakeHelper:
    """Records each launch's args; answers like Deskhand would. ``display`` is what --read reports; a capture writes
    ``image`` to the --out path and reports its sha256 (or ``report_sha`` when set)."""

    def __init__(self):
        self.calls, self.display, self.image, self.report_sha, self.fail, self.raise_on = [], "42", PNG, None, {}, None

    def __call__(self, args):
        self.calls.append(list(args))
        action = args[0][2:]
        if self.raise_on == action:
            raise RuntimeError("boom")
        if action in self.fail:
            return dict(self.fail[action])
        if action == "read":
            return {"exit": 0, "value": self.display}
        if action == "capture":
            path = args[args.index("--out") + 1]
            with open(path, "wb") as handle:
                handle.write(self.image)
            return {"exit": 0, "sha256": self.report_sha or hashlib.sha256(self.image).hexdigest(), "width": 230,
                    "height": 408, "window_id": 4242}
        if action == "preflight":
            return {"exit": 0, "accessibility": True, "screen_recording": True, "post_event": True}
        return {"exit": 0}


class Held:
    def __init__(self, log):
        self.log = log
        log.append("held")

    def close(self):
        self.log.append("released")


class DeskBase(unittest.TestCase):
    def setUp(self):
        os.umask(0o022)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "vesper"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Vesper", "maintainer")
        write_humans(self.home, {"default_human": "david", "senders": ["david", "erin"],
                                 "channel_prefixes": ["telegram:", "lookout:"],
                                 "operators": {"senders": ["codex-desktop"], "source_prefixes": ["codex-desktop:"]}})
        self.store.channel_register("telegram", hashlib.sha256(TELEGRAM_KEY).hexdigest(), ["telegram:"], "test",
                                    routes=["david"])
        self.store.channel_register("desktop", hashlib.sha256(DESKTOP_KEY).hexdigest(), ["codex-desktop:"], "test")
        self.run = self.store.run_begin()["id"]
        self.bound = Store(self.home, run_id=self.run)
        self.addCleanup(self.bound.close)
        self.server = Server(self.bound, run_id=self.run)
        self.helper_app = Path(self.tmp.name) / "Deskhand.app"
        (self.helper_app / "Contents" / "MacOS").mkdir(parents=True)
        self.binary = self.helper_app / "Contents" / "MacOS" / "Deskhand"
        self.binary.write_bytes(b"deskhand build 1")
        self.opt_in()
        self.fake = FakeHelper()
        self.idle_values = []
        self.lock_log = []
        self.lock_error = None
        for name, value in (("launcher", lambda cfg: self.fake), ("idle", self._idle), ("lock", self._lock)):
            setattr(deskhand, name, value)
            self.addCleanup(setattr, deskhand, name, None)
        (self.home / "workspace" / "shots").mkdir()
        self.n = 0

    def _idle(self):
        return self.idle_values.pop(0) if self.idle_values else 900.0

    def _lock(self):
        if self.lock_error:
            raise deskhand.Refused(self.lock_error)
        return Held(self.lock_log)

    def opt_in(self, sha=None, **changes):
        value = {"enabled": True, "helper": str(self.helper_app),
                 "sha256": sha or hashlib.sha256(self.binary.read_bytes()).hexdigest()}
        value.update(changes)
        (self.home / OPT_IN).write_text(json.dumps(value), encoding="utf-8")
        # Act policy: these tests pin the ask flow (mode ask, the owner's revoke); tests/test_act_policy.py covers
        # the default, auto.
        (self.home / "act-policy.json").write_text(json.dumps({"mode": "ask"}), encoding="utf-8")

    def ask(self, steps=None, app="calculator", **extra):
        return self.server.call("app_act_request", dict({"app": app, "steps": steps if steps is not None else plan(),
                                                         "why": "David asked for a Calculator screenshot."}, **extra))

    def act(self, request):
        return self.server.call("app_act", {"request": request})

    def answer(self, qid, body="yes Calculator", sender="david", source="telegram:", credential=TELEGRAM_KEY,
               reply=True):
        self.n += 1
        return self.store.feed(sender, body, source=source + str(self.n), external_id="m%d" % self.n,
                               reply_to=qid if reply else None, credential=credential)

    def record(self, request):
        return self.store._get("app_acts", request)

    def approval(self, request):
        return self.store._get("approvals", self.record(request)["approval_id"])

    def questions(self):
        return [json.loads(r["data"]) for r in self.store.db.execute("SELECT data FROM questions").fetchall()]

    def actions(self):
        return [c[0] for c in self.fake.calls]

    def approved(self, steps=None):
        asked = self.ask(steps)
        self.assertEqual(asked["state"], "asked", asked)
        self.answer(asked["question_id"])
        return asked

    def grants(self, *entries):
        (self.home / "countersign.json").write_text(json.dumps({"grants": list(entries)}), encoding="utf-8")


class OptInTests(DeskBase):
    def test_d1_tools_offered_only_with_a_valid_opt_in(self):
        names = {t["name"] for t in offered(self.home)}
        self.assertTrue({"app_act_request", "app_act"} <= names)
        for bad in ({"enabled": True}, {"enabled": True, "helper": "Deskhand.app", "sha256": "0" * 64},
                    {"enabled": False, "helper": "/x/Deskhand.app", "sha256": "0" * 64},
                    {"enabled": True, "helper": "/x/Deskhand.app", "sha256": "xyz"}):
            with self.subTest(bad=bad):
                (self.home / OPT_IN).write_text(json.dumps(bad), encoding="utf-8")
                self.assertFalse({"app_act_request", "app_act"} & {t["name"] for t in offered(self.home)})
                with self.assertRaisesRegex(Exception, "Unknown tool"):
                    self.ask()
        (self.home / OPT_IN).unlink()
        self.assertFalse({"app_act_request", "app_act"} & {t["name"] for t in offered(self.home)})

    def test_d2_helper_binary_must_match_the_recorded_sha256(self):
        self.binary.write_bytes(b"deskhand build 2 (rebuilt: needs a new grant)")
        asked = self.ask()
        self.assertEqual((asked["state"], asked["reason"]), ("refused", "helper_changed"))
        self.assertEqual(self.questions(), [])
        self.binary.unlink()
        self.assertEqual(self.ask()["reason"], "helper_missing")
        self.assertEqual(self.fake.calls, [])

    def test_d2_helper_swapped_after_approval_runs_nothing(self):
        asked = self.approved()
        self.binary.write_bytes(b"swapped")
        result = self.act(asked["request"])
        self.assertEqual(result["reason"], "helper_changed")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.approval(asked["request"])["state"], "approved")   # unused: a fixed helper may run it

    def test_d2_symlinked_binary_is_refused(self):
        real = Path(self.tmp.name) / "real"
        real.write_bytes(self.binary.read_bytes())
        self.binary.unlink()
        os.symlink(real, self.binary)
        self.assertEqual(self.ask()["reason"], "helper_missing")


class PolicyTests(DeskBase):
    def refused(self, steps, pattern, app="calculator"):
        with self.assertRaisesRegex(ValueError, pattern):
            self.ask(steps, app=app)
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.fake.calls, [])

    def test_p1_only_allow_listed_apps(self):
        self.refused(plan(), "app must be one of", app="terminal")
        self.refused(plan(), "app must be one of", app="Calculator")

    def test_floor_speech_does_not_allow_generic_unmute_in_auto(self):
        (self.home / "act-policy.json").unlink()
        steps = [{"action": "open"}, {"action": "press", "label": "Unmute"}]
        for app in ("zoom", "us.zoom.xos"):
            self.refused(steps, "app must be one of", app=app)
        self.refused(steps, "pressable labels")

    def test_p2_open_first_and_only_first(self):
        self.refused([{"action": "press", "label": "7"}], "first step")
        self.refused([{"action": "open"}, {"action": "open"}], "first step")
        self.refused([], "1 to 12")
        self.refused([{"action": "open"}] + [{"action": "read"}] * 12, "1 to 12")

    def test_p3_press_labels_are_exact_and_listed(self):
        for label in ("all clear", "7 ", "Delete", "=", ""):
            with self.subTest(label=label):
                self.refused([{"action": "open"}, {"action": "press", "label": label}], "pressable labels")

    def test_p4_typing_rules(self):
        self.refused([{"action": "open"}, {"action": "type", "text": "1" * 17}], "1 to 16")
        self.refused([{"action": "open"}, {"action": "type", "text": ""}], "1 to 16")
        self.refused([{"action": "open"}, {"action": "type", "text": "42\n"}], "Return")
        self.refused([{"action": "open"}, {"action": "type", "text": "42\r"}], "Return")
        for text in ("4a", "42 ", "rm", "⁴²", "4​2"):
            with self.subTest(text=text):
                self.refused([{"action": "open"}, {"action": "type", "text": text}], "only these characters")

    def test_p4_full_allowed_character_set_is_accepted(self):
        asked = self.ask([{"action": "open"}, {"action": "type", "text": "0123456789.+-*/="},
                          {"action": "type", "text": "%"}])
        self.assertEqual(asked["state"], "asked")

    def test_p5_unexpected_step_fields(self):
        self.refused([{"action": "open", "label": "7"}], "takes no label")
        self.refused([{"action": "open"}, {"action": "type", "text": "4", "label": "4"}], "takes no label")
        self.refused([{"action": "open"}, {"action": "click"}], "Invalid value")      # the schema's enum

    def test_p6_capture_last_and_after_a_checking_read(self):
        self.refused([{"action": "open"}, {"action": "capture", "out": "shots/a.png"}, {"action": "read"}],
                     "capture is the last")
        self.refused([{"action": "open"}, {"action": "type", "text": "4"},
                      {"action": "capture", "out": "shots/a.png"}], "needs a read")
        self.refused([{"action": "open"}, {"action": "type", "text": "4"}, {"action": "read"},
                      {"action": "press", "label": "7"}, {"action": "capture", "out": "shots/a.png"}], "needs a read")
        ok = self.ask([{"action": "open"}, {"action": "capture", "out": "shots/a.png"}])
        self.assertEqual(ok["state"], "asked")

    def test_p7_capture_path_stays_a_new_png_in_the_workspace(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        os.symlink(outside, self.home / "workspace" / "link")
        (self.home / "workspace" / "shots" / "old.png").write_bytes(PNG)
        os.symlink(outside / "x.png", self.home / "workspace" / "shots" / "dangling.png")
        for out in (str(self.home / "workspace" / "shots" / "a.png"), "../a.png", "shots/../../a.png",
                    "link/a.png", "shots/a.jpg", "shots/old.png", "shots/dangling.png", "nofolder/a.png",
                    "-a.png", "shots//a.png", "./a.png"):
            with self.subTest(out=out):
                self.refused(plan(out=out), "capture out")

    def test_p8_why_is_one_printable_line(self):
        for why in ("", "x" * 201, "line\nbreak"):
            with self.subTest(why=why):
                with self.assertRaisesRegex(ValueError, "why"):
                    self.server.call("app_act_request", {"app": "calculator", "steps": plan(), "why": why})


class AskTests(DeskBase):
    def test_a1_one_question_lists_the_whole_plan_and_nothing_runs(self):
        asked = self.ask()
        self.assertEqual(asked["state"], "asked")
        question = self.store._get("questions", asked["question_id"])
        self.assertEqual(question["to"], "david")
        body = question["body"]
        for line in ("1) open Calculator", '2) press the button "All Clear"', "3) type 42",
                     "4) read the display (must show 42)",
                     "5) capture the Calculator window to shots/calc.png in my workspace",
                     "tap Reply on this message and send: yes Calculator"):
            self.assertIn(line, body)
        approval = self.approval(asked["request"])
        self.assertEqual((approval["kind"], approval["state"]), ("app", "asked"))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(len(self.questions()), 1)

    def test_a2_waiting_until_answered(self):
        asked = self.ask()
        result = self.act(asked["request"])
        self.assertEqual((result["state"], result["reason"]), ("asked", "waiting"))
        self.assertEqual(self.fake.calls, [])

    def test_a3_second_plan_refused_while_one_is_open(self):
        self.ask()
        second = self.ask(plan(out="shots/b.png"))
        self.assertEqual((second["state"], second["reason"]), ("refused", "request_open"))
        self.assertEqual(len(self.questions()), 1)

    def test_a4_no_default_human_asks_nothing(self):
        write_humans(self.home, {"default_human": None, "senders": ["david"], "channel_prefixes": ["telegram:"]})
        asked = self.ask()
        self.assertEqual((asked["state"], asked["reason"]), ("refused", "no_human"))
        self.assertEqual(self.questions(), [])


class RunTests(DeskBase):
    def test_r1_approved_plan_runs_once_in_order_with_exact_helper_args(self):
        asked = self.approved()
        done = self.act(asked["request"])
        self.assertEqual(done["state"], "done", done)
        path = str(self.home.resolve() / "workspace" / "shots" / "calc.png")
        self.assertEqual(self.fake.calls, [["--open", BUNDLE], ["--press", BUNDLE, "--label", "All Clear"],
                                           ["--type", BUNDLE, "--text", "42"], ["--read", BUNDLE],
                                           ["--capture", BUNDLE, "--out", path]])
        sha = hashlib.sha256(PNG).hexdigest()
        self.assertEqual(done["capture"], {"path": "shots/calc.png", "sha256": sha, "bytes": len(PNG),
                                           "width": 230, "height": 408, "window_id": 4242})
        self.assertEqual(done["steps"][3]["value"], "42")
        self.assertEqual(self.approval(asked["request"])["state"], "used")
        self.assertEqual(self.lock_log, ["held", "released"])
        again = self.act(asked["request"])
        self.assertEqual(again["reason"], "already_used")
        self.assertEqual(len(self.fake.calls), 5)
        actions = [r["action"] for r in self.store.audit_list() if r.get("action", "").startswith("appact.")]
        self.assertEqual(sorted(actions), ["appact.asked", "appact.done", "appact.running"])

    def test_r2_declines(self):
        for body, reason in (("no", "declined"), ("yes Calc", "declined"), ("yes", "declined"),
                             ("yes Calculator please", "declined")):
            with self.subTest(body=body):
                asked = self.ask(plan(out="shots/%d.png" % self.n))
                self.answer(asked["question_id"], body=body)
                result = self.act(asked["request"])
                self.assertEqual((result["state"], result["reason"]), ("declined", reason))
        self.assertEqual(self.fake.calls, [])

    def test_r2_relays_operators_and_others_never_approve(self):
        cases = (dict(sender="codex-desktop", source="codex-desktop:", credential=DESKTOP_KEY),
                 dict(sender="erin"))
        for case in cases:
            with self.subTest(case=case):
                asked = self.ask(plan(out="shots/r%d.png" % self.n))
                try:
                    self.answer(asked["question_id"], **case)
                except ValueError:
                    pass                                    # the store refuses it as a reply at all
                result = self.act(asked["request"])
                self.assertNotEqual(result["state"], "done")
                self.store.db.execute("DELETE FROM app_acts")
        self.assertEqual(self.fake.calls, [])

    def test_r3_not_idle_leaves_the_approval_unused(self):
        asked = self.approved()
        self.idle_values = [30.0]
        result = self.act(asked["request"])
        self.assertEqual((result["state"], result["reason"], result["idle_s"]), ("asked", "not_idle", 30))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.lock_log, [])
        self.assertEqual(self.approval(asked["request"])["state"], "approved")
        self.assertEqual(self.act(asked["request"])["state"], "done")

    def test_r3_idle_exactly_the_bar_runs_and_unreadable_idle_refuses(self):
        asked = self.approved()
        self.idle_values = [None]
        self.assertEqual(self.act(asked["request"])["reason"], "not_idle")
        self.idle_values = [59.9]
        self.assertEqual(self.act(asked["request"])["reason"], "not_idle")
        self.idle_values = [60.0, 60.0]
        self.assertEqual(self.act(asked["request"])["state"], "done")

    def test_r3b_idle_bar_is_one_minute(self):
        # Codex event-2cbdd443 then event-ac298e47: the bar is the named constant MIN_IDLE = 60 s (was 600, then 120).
        self.assertEqual(deskhand.MIN_IDLE, 60)
        asked = self.approved()
        self.idle_values = [90.0, 90.0]
        self.assertEqual(self.act(asked["request"])["state"], "done")
        self.assertIn("last 1 minute,", deskhand.SENTENCES["not_idle"])
        act_tool = [t for t in deskhand.TOOLS if t["name"] == "app_act"][0]
        self.assertIn("for 1 minute.", act_tool["description"])

    def test_r4_human_back_while_waiting_for_the_lock_stops_before_any_step(self):
        asked = self.approved()
        self.idle_values = [900.0, 5.0]
        result = self.act(asked["request"])
        self.assertEqual((result["state"], result["reason"]), ("failed", "not_idle"))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.lock_log, ["held", "released"])

    def test_r5_lock_busy_runs_nothing(self):
        asked = self.approved()
        self.lock_error = "busy"
        result = self.act(asked["request"])
        self.assertEqual((result["state"], result["reason"]), ("asked", "busy"))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.approval(asked["request"])["state"], "approved")

    def test_r6_display_mismatch_stops_before_capture(self):
        asked = self.approved()
        self.fake.display = "420"
        result = self.act(asked["request"])
        self.assertEqual((result["state"], result["reason"]), ("failed", "display_mismatch"))
        self.assertEqual(self.actions(), ["--open", "--press", "--type", "--read"])
        self.assertFalse((self.home / "workspace" / "shots" / "calc.png").exists())

    def test_r6_explicit_expect_is_what_must_show(self):
        steps = [{"action": "open"}, {"action": "type", "text": "6*7"}, {"action": "type", "text": "="},
                 {"action": "read", "expect": "42"}, {"action": "capture", "out": "shots/c.png"}]
        asked = self.approved(steps)
        self.assertEqual(self.act(asked["request"])["state"], "done")

    def test_r7_failing_step_stops_the_plan(self):
        asked = self.approved()
        self.fake.fail = {"type": {"exit": 3, "reason": "not_frontmost"}}
        result = self.act(asked["request"])
        self.assertEqual((result["state"], result["reason"]), ("failed", "not_frontmost"))
        self.assertEqual(self.actions(), ["--open", "--press", "--type"])

    def test_r7b_focus_change_mid_plan_aborts_the_remaining_steps(self):
        # D7 (Codex event-2f9cb196): mid-run, an app or window switch is what stops a plan. The first type burst
        # lands; focus moves away during the second, so the helper refuses it (after 1 key) and nothing else runs:
        # no further type, press, read or capture launch, and no picture is written.
        steps = [{"action": "open"}, {"action": "type", "text": "6*7"}, {"action": "type", "text": "=="},
                 {"action": "press", "label": "AC"}, {"action": "type", "text": "1"},
                 {"action": "read", "expect": "1"}, {"action": "capture", "out": "shots/c.png"}]
        asked = self.approved(steps)
        fake, bursts = self.fake, []

        def helper(args):
            if args[0] == "--type":
                bursts.append(args[args.index("--text") + 1])
                if len(bursts) == 2:
                    fake.calls.append(list(args))
                    return {"exit": 3, "reason": "not_frontmost", "typed": 1}
            return FakeHelper.__call__(fake, args)

        self.fake = helper
        result = self.act(asked["request"])
        self.assertEqual((result["state"], result["reason"]), ("failed", "not_frontmost"))
        self.assertEqual(bursts, ["6*7", "=="])
        self.assertEqual([c[0] for c in fake.calls], ["--open", "--type", "--type"])
        self.assertEqual([s["action"] for s in result["steps"]], ["open", "type", "type"])
        self.assertFalse((self.home / "workspace" / "shots" / "c.png").exists())

    def test_r7_helper_reasons_are_codes_only(self):
        asked = self.approved()
        self.fake.fail = {"open": {"exit": 2, "reason": "Secret window title: bank"}}
        self.assertEqual(self.act(asked["request"])["reason"], "helper_failed")

    def test_r7_secure_field_refusal_is_relayed(self):
        asked = self.approved()
        self.fake.fail = {"type": {"exit": 4, "reason": "secure_field"}}
        self.assertEqual(self.act(asked["request"])["reason"], "secure_field")

    def test_r8_capture_must_be_the_png_the_helper_reported(self):
        for image, sha in ((PNG, "0" * 64), (b"GIF89a" + b"\x00" * 10, None)):
            with self.subTest(image=image[:4]):
                self.fake.image, self.fake.report_sha = image, sha
                asked = self.approved(plan(out="shots/m%d.png" % self.n))
                result = self.act(asked["request"])
                self.assertEqual((result["state"], result["reason"]), ("failed", "capture_mismatch"))

    def test_r8_capture_replaced_by_symlink_is_refused(self):
        asked = self.approved()
        target = Path(self.tmp.name) / "elsewhere.png"
        target.write_bytes(PNG)

        def capture_link(args):
            self.fake.calls.append(list(args))
            if args[0] == "--capture":
                os.symlink(target, args[-1])
                return {"exit": 0, "sha256": hashlib.sha256(PNG).hexdigest()}
            return {"exit": 0, "value": "42"} if args[0] == "--read" else {"exit": 0}
        deskhand.launcher = lambda cfg: capture_link
        self.assertEqual(self.act(asked["request"])["reason"], "capture_mismatch")

    def test_r8_capture_link_inside_the_workspace_is_refused_too(self):
        asked = self.approved()
        real = self.home / "workspace" / "shots" / "real.png"
        real.write_bytes(PNG)

        def capture_link(args):
            self.fake.calls.append(list(args))
            if args[0] == "--capture":
                os.symlink(real, args[-1])
                return {"exit": 0, "sha256": hashlib.sha256(PNG).hexdigest()}
            return {"exit": 0, "value": "42"} if args[0] == "--read" else {"exit": 0}
        deskhand.launcher = lambda cfg: capture_link
        self.assertEqual(self.act(asked["request"])["reason"], "capture_mismatch")

    def test_r8b_a_concurrent_caller_that_won_leaves_nothing_to_run(self):
        asked = self.approved()

        def winner():
            record = self.record(asked["request"])
            record.update(state="done")
            self.store.db.execute("UPDATE app_acts SET data=? WHERE id=?", (json.dumps(record), record["id"]))
            return Held(self.lock_log)
        deskhand.lock = winner
        self.assertEqual(self.act(asked["request"])["reason"], "already_used")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.approval(asked["request"])["state"], "approved")

    def test_r9_plan_changed_after_approval_runs_nothing(self):
        asked = self.approved()
        record = self.record(asked["request"])
        record["plan"][2]["text"] = "666"
        self.store.db.execute("UPDATE app_acts SET data=? WHERE id=?", (json.dumps(record), record["id"]))
        result = self.act(asked["request"])
        self.assertEqual((result["state"], result["reason"]), ("refused", "args_changed"))
        self.assertEqual(self.fake.calls, [])

    def test_r10_expired_approval_runs_nothing(self):
        asked = self.approved()
        approval = self.approval(asked["request"])
        approval["use_by"] = "2020-01-01T00:00:00.000000Z"
        self.store.db.execute("UPDATE approvals SET data=? WHERE id=?", (json.dumps(approval), approval["id"]))
        result = self.act(asked["request"])
        self.assertEqual((result["state"], result["reason"]), ("expired", "expired"))
        self.assertEqual(self.fake.calls, [])

    def test_r11_crash_mid_plan_is_unknown_and_never_retried(self):
        asked = self.approved()
        self.fake.raise_on = "type"
        result = self.act(asked["request"])
        self.assertEqual((result["state"], result["reason"]), ("unknown", "unknown"))
        self.fake.raise_on = None
        self.assertEqual(self.act(asked["request"])["reason"], "already_used")
        self.assertEqual(self.actions(), ["--open", "--press", "--type"])
        self.assertEqual(self.lock_log, ["held", "released"])

    def test_r12_stale_running_record_becomes_unknown(self):
        asked = self.approved()
        record = self.record(asked["request"])
        record.update(state="running", running_at="2020-01-01T00:00:00.000000Z")
        self.store.db.execute("UPDATE app_acts SET data=? WHERE id=?", (json.dumps(record), record["id"]))
        self.assertEqual(self.act(asked["request"])["state"], "unknown")
        self.assertEqual(self.fake.calls, [])

    def test_r13_open_plan_blocks_while_running_but_not_after(self):
        asked = self.approved()
        self.act(asked["request"])
        second = self.ask(plan(out="shots/next.png"))
        self.assertEqual(second["state"], "asked")


class GrantTests(DeskBase):
    def test_g1_press_and_type_grants_approve_the_plan_with_no_question(self):
        self.grants(app_grant("app_press"), app_grant("app_type"))
        asked = self.ask()
        self.assertEqual((asked["state"], asked["question_id"]), ("asked", None))
        self.assertEqual(asked["granted"], ["calc-press", "calc-type"])
        self.assertEqual(self.questions(), [])
        approval = self.approval(asked["request"])
        self.assertEqual((approval["state"], approval["decided_by_event"]), ("approved", "grant:calc-press+calc-type"))
        self.assertEqual(self.act(asked["request"])["state"], "done")

    def test_g2_a_missing_kind_asks(self):
        self.grants(app_grant("app_type"))
        asked = self.ask()                                  # plan presses All Clear: needs app_press too
        self.assertIsNotNone(asked["question_id"])
        self.assertIsNone(asked.get("granted"))
        typed_only = [{"action": "open"}, {"action": "type", "text": "42"}, {"action": "read"},
                      {"action": "capture", "out": "shots/t.png"}]
        self.store.db.execute("DELETE FROM app_acts")
        self.assertEqual(self.ask(typed_only)["granted"], ["calc-type"])

    def test_g2_open_read_capture_only_plans_always_ask(self):
        self.grants(app_grant("app_press"), app_grant("app_type"))
        self.assertIsNone(countersign.app_grants_for(self.store, "calculator", {"open", "read", "capture"}))
        asked = self.ask([{"action": "open"}, {"action": "capture", "out": "shots/o.png"}])
        self.assertIsNotNone(asked["question_id"])

    def test_g3_uses_count_for_every_grant_a_plan_takes(self):
        self.grants(app_grant("app_press", max_uses=1), app_grant("app_type", max_uses=5))
        first = self.ask()
        self.act(first["request"])
        self.assertEqual(countersign.grant_uses(self.store, "calc-press"), 1)
        self.assertEqual(countersign.grant_uses(self.store, "calc-type"), 1)
        second = self.ask(plan(out="shots/2.png"))
        self.assertIsNotNone(second["question_id"])        # press grant used up: asks

    def test_g4_expired_grant_asks(self):
        self.grants(app_grant("app_press", until="2020-01-01T00:00:00Z"), app_grant("app_type"))
        self.assertIsNotNone(self.ask()["question_id"])

    def test_g5_grant_file_rules(self):
        now = datetime.now(timezone.utc)
        ok = countersign.validate_grants({"grants": [app_grant("app_press"), app_grant("app_type")]}, now)
        self.assertEqual(len(ok), 2)
        bad = (app_grant(app="terminal"), app_grant(host="127.0.0.1"), dict(app_grant(), names=["7"]),
               app_grant(kind="app_click"), app_grant(until=_until(24 * 8)), app_grant(max_uses=101))
        for entry in bad:
            with self.subTest(entry=entry):
                with self.assertRaises(countersign.GrantError):
                    countersign.validate_grants({"grants": [entry]}, now)
        with self.assertRaises(countersign.GrantError):
            countersign.validate_grants({"grants": [{"id": "x", "kind": "click", "app": "calculator",
                                                     "until": _until(), "max_uses": 1}]}, now)

    def test_g6_an_invalid_file_grants_nothing(self):
        self.grants(app_grant("app_press"), app_grant("app_type", app="terminal"))
        self.assertIsNotNone(self.ask()["question_id"])

    def test_g7_click_grants_never_cover_an_app_plan(self):
        self.grants({"id": "fixture-local", "kind": "click", "host": "127.0.0.1", "names": ["All Clear", "42"],
                     "until": _until(), "max_uses": 3})
        self.assertIsNotNone(self.ask()["question_id"])

    def test_g8_grants_view_lists_app_grants(self):
        self.grants(app_grant("app_press"))
        view = countersign.grants_view(self.store)
        self.assertTrue(view["valid"])
        self.assertEqual(view["grants"][0]["app"], "calculator")
        self.assertEqual(view["grants"][0]["used"], 0)


class SatchelTests(DeskBase):
    def test_s1_a_home_that_ran_a_plan_still_extracts_and_recreates_with_the_record(self):
        from synthetics import satchel
        asked = self.approved()
        self.assertEqual(self.act(asked["request"])["state"], "done")
        out = Path(self.tmp.name) / "out"
        out.mkdir()
        temp = Path(self.tmp.name) / "satchel-temp"
        temp.mkdir()
        made = satchel.extract(self.home, out, temp_base=temp)
        self.assertTrue(satchel.verify(made["archive"], temp_base=temp)["ok"])
        again = Path(self.tmp.name) / "again"
        satchel.recreate(made["archive"], again, source_lost=True, attest="test", temp_base=temp)
        self.assertTrue((again / OPT_IN).is_file())
        back = Store(again)
        self.addCleanup(back.close)
        self.assertEqual(back._get("app_acts", asked["request"])["state"], "done")


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.opener = Path(self.tmp.name) / "fake-open"
        self.argv = Path(self.tmp.name) / "argv.json"
        self.opener.write_text(
            "#!%s\nimport json, sys\nargs = sys.argv[1:]\nopen(%r, 'w').write(json.dumps(args))\n"
            "out = args[args.index('-o') + 1]\nopen(out, 'w').write('noise\\n{\"exit\": 0, \"value\": \"42\"}\\n')\n"
            % (sys.executable, str(self.argv)))
        self.opener.chmod(0o700)

    def test_l1_launches_through_open_and_reads_the_last_json_line(self):
        run = deskhand.Launcher("/Apps/Deskhand.app", opener=str(self.opener), processes=lambda: [])
        self.assertEqual(run(["--read", BUNDLE]), {"exit": 0, "value": "42"})
        argv = json.loads(self.argv.read_text())
        self.assertEqual(argv[:5], ["-n", "-g", "-W", "-a", "/Apps/Deskhand.app"])
        self.assertEqual(argv[-3:], ["--args", "--read", BUNDLE])

    def test_l2_no_report_is_a_failure_never_a_success(self):
        self.assertEqual(deskhand.parse(""), {"exit": -1, "reason": "no_answer"})
        self.assertEqual(deskhand.parse('{"exit": true}'), {"exit": -1, "reason": "no_answer"})
        self.assertEqual(deskhand.parse('{"exit": 0}\n{"value": 1}'), {"exit": 0})

    def test_l3_timeout_kills_only_new_instances(self):
        killed = []
        seen = iter([[(1, "/Apps/Deskhand.app/Contents/MacOS/Deskhand --read x")],
                     [(1, "/Apps/Deskhand.app/Contents/MacOS/Deskhand --read x"),
                      (2, "/Apps/Deskhand.app/Contents/MacOS/Deskhand --type x"),
                      (3, "/Apps/Other.app/Contents/MacOS/Deskhand --type x")]])
        slow = Path(self.tmp.name) / "slow-open"
        slow.write_text("#!/bin/sh\nexec sleep 5\n")   # exec: no child is left behind
        slow.chmod(0o700)
        run = deskhand.Launcher("/Apps/Deskhand.app", timeout=0.3, opener=str(slow), processes=lambda: next(seen),
                                kill=lambda pid, sig: killed.append((pid, sig)))
        self.assertEqual(run(["--type", BUNDLE, "--text", "4"]), {"exit": -1, "reason": "timeout"})
        self.assertEqual(killed, [(2, 9)])

    def test_l4_idle_probe_reads_hid_idle_time(self):
        out = mock.Mock(stdout='  |   "HIDIdleTime" = 612000000000\n')
        with mock.patch("subprocess.run", return_value=out) as run:
            self.assertEqual(deskhand.hid_idle_seconds(), 612.0)
        self.assertEqual(run.call_args[0][0][0], "/usr/sbin/ioreg")
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout="nothing")):
            self.assertIsNone(deskhand.hid_idle_seconds())
        with mock.patch("subprocess.run", side_effect=OSError):
            self.assertIsNone(deskhand.hid_idle_seconds())


class PreflightTests(DeskBase):
    def test_f1_preflight_reports_the_helpers_grants(self):
        cfg = deskhand.config(self.home)
        self.assertEqual(deskhand.preflight(cfg), {"accessibility": True, "screen_recording": True,
                                                   "post_event": True, "ok": True})
        self.fake.fail = {"preflight": {"exit": 0, "accessibility": True, "screen_recording": False,
                                        "post_event": True}}
        self.assertFalse(deskhand.preflight(cfg)["ok"])
        self.binary.write_bytes(b"other")
        self.assertEqual(deskhand.preflight(cfg), {"ok": False, "reason": "helper_changed"})


if __name__ == "__main__":
    unittest.main()
