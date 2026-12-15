"""Browser forms f2 (Formhand): form_fill_request / form_fill over Deskhand's --fields / --fill / --capture, with the
act policy (P0 r0 GO event-9241eaf1, Q1-Q5; f1 GO event-0b7e9f37 d1; s1 d11 event-19918938). Temp homes only; the
helper is a fake launcher (no AX, no TCC, nothing on screen)."""

import hashlib
import json
import unittest
from pathlib import Path
from unittest import mock

from synthetics import countersign, deskhand
from synthetics.mcp import offered
from tests.test_deskhand import PNG, DeskBase, FakeHelper

SAFARI = "com.apple.Safari"


def element(label, role="AXTextField", subrole=None, visible=True, enabled=True, value_len=0):
    return {"role": role, "subrole": subrole, "labels": {"title": label}, "visible": visible, "enabled": enabled,
            "value_len": value_len}


def page(*elements, host="intranet.example.com", secure_visible=0, secure_hidden=0):
    return {"exit": 0, "host": host, "fields": list(elements), "more": 0, "secure_visible": secure_visible,
            "secure_hidden": secure_hidden}


class FormHelper(FakeHelper):
    """Deskhand's browser modes: --fields answers ``page``; --fill fills every field (or answers ``fill_report``)."""

    def __init__(self):
        super().__init__()
        self.page = page(element("Caller *"), element("Short description:", value_len=5),
                         element("Details", role="AXTextArea"), element("Password"))
        self.fill_report = None

    def __call__(self, args):
        action = args[0][2:]
        if action == "fields":
            self.calls.append(list(args))
            return dict(self.page)
        if action == "fill":
            self.calls.append(list(args))
            if self.fill_report is not None:
                return dict(self.fill_report)
            labels = [args[i + 1] for i in range(4, len(args), 6)]
            texts = [args[i + 5] for i in range(4, len(args), 6)]
            return {"exit": 0, "host": args[3], "fields": [
                {"label": lb, "role": "AXTextField", "typed": len(t), "prior_len": 5 if lb.startswith("Short") else 0,
                 "replaced": lb.startswith("Short"), "read_back_ok": True} for lb, t in zip(labels, texts)]}
        return super().__call__(args)


class FormBase(DeskBase):
    def setUp(self):
        super().setUp()
        (self.home / "act-policy.json").unlink()          # the default: mode auto
        self.fake = FormHelper()

    def request(self, fields=None, browser="safari", **extra):
        fields = fields if fields is not None else [{"label": "Caller", "value": "Erin Moss"},
                                                     {"label": "Short description", "value": "please order more paper"}]
        return self.server.call("form_fill_request", dict({"browser": browser, "fields": fields,
                                                           "why": "File David's paper ticket."}, **extra))

    def fill(self, request):
        return self.server.call("form_fill", {"request": request})

    def record(self, request):
        return self.store._find(deskhand.TABLE, request)

    def approval(self, request):
        return countersign.get(self.store, self.record(request)["approval_id"])

    def questions(self):
        return [json.loads(r["data"]) for r in self.store.db.execute("SELECT data FROM questions").fetchall()]

    def messages(self):
        rows = self.store.db.execute("SELECT data FROM messages").fetchall()
        return [m for m in (json.loads(r["data"]) for r in rows) if m.get("kind") == "message"]


class OfferTests(FormBase):
    def test_offered_only_with_the_deskhand_opt_in(self):
        names = {t["name"] for t in offered(self.home)}
        self.assertTrue({"form_fill_request", "form_fill"} <= names)
        (self.home / "deskhand.json").unlink()
        names = {t["name"] for t in offered(self.home)}
        self.assertFalse({"form_fill_request", "form_fill"} & names)
        with self.assertRaisesRegex(ValueError, "Unknown tool"):
            self.request()


class DeskhandContractTests(FormBase):
    def setUp(self):
        super().setUp()
        # Unedited Deskhand v2 --fields on Safari, helpers/deskhand/fixture/form.html (localhost).
        self.fake.page = json.loads(Path(__file__).with_name("deskhand-fields.json").read_bytes())

    def test_six_field_request_counts_elements_not_sources(self):
        labels = ["Caller", "Short description", "Category", "Location", "Details", "Assignment group"]
        out = self.request([{"label": name, "value": "a\nb" if name == "Details" else "x"} for name in labels])
        self.assertEqual(out["reason"], "policy_auto")
        self.assertEqual(out["host"], "127.0.0.1")
        self.assertEqual([f["role"] for f in out["fields"]], ["AXTextField"] * 4 + ["AXTextArea", "AXComboBox"])
        self.assertEqual(self.fake.calls, [["--fields", SAFARI]])

    def test_ambiguous_disabled_and_source_keys_refuse(self):
        for label in ("Phone", "Ticket number", "title", "placeholder"):
            with self.subTest(label=label):
                out = self.request([{"label": label, "value": "x"}])
                self.assertEqual(out["reason"], "not_unique_field" if label == "Phone" else "no_such_field")
        self.assertEqual(self.questions(), [])

    def test_description_can_match_when_title_differs(self):
        field = self.fake.page["fields"][0]
        field["labels"] = {"title": "Other", "description": "Caller *"}
        self.assertEqual(self.request()["reason"], "policy_auto")

    def test_flat_list_compatibility(self):
        self.fake.page["fields"][0]["labels"] = ["Caller"]
        self.assertEqual(self.request()["reason"], "policy_auto")

    def test_bare_string_is_not_a_collection_of_labels(self):
        self.fake.page["fields"][0]["labels"] = "Caller"
        self.assertEqual(self.request([{"label": "C", "value": "x"}])["reason"], "no_such_field")


class RequestTests(FormBase):
    def test_auto_reads_the_page_once_and_shows_no_value(self):
        out = self.request()
        self.assertEqual((out["state"], out["reason"], out["policy"]), ("asked", "policy_auto", "auto"))
        self.assertEqual(self.fake.calls, [["--fields", SAFARI]])
        self.assertEqual(self.lock_log, ["held", "released"])
        self.assertEqual(out["host"], "intranet.example.com")
        self.assertEqual(out["fields"], [{"label": "Caller", "role": "AXTextField", "length": 9},
                                         {"label": "Short description", "role": "AXTextField", "length": 23}])
        self.assertNotIn("paper", json.dumps(out))
        self.assertNotIn("paper", self.approval(out["request"])["action"])
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.record(out["request"])["plan"][1]["value"], "please order more paper")

    def test_typed_text_is_never_word_checked(self):
        # d11: "order", "sign off", "remove" in a value are text, not acts.
        out = self.request([{"label": "Details", "value": "please order more paper\nsign off by Friday\n"
                                                           "remove the old printer"}])
        self.assertEqual(out["reason"], "policy_auto")

    def test_a_credentials_label_asks_without_showing_the_value(self):
        out = self.request([{"label": "Password", "value": "hunter2-secret"}])
        self.assertEqual(out["state"], "asked")
        self.assertIsNotNone(out["question_id"])
        body = self.questions()[0]["body"]
        self.assertIn('type 14 characters into "Password"', body)
        self.assertIn("send: yes Safari", body)
        self.assertNotIn("hunter2", body)

    def test_pay_submit_is_refused_and_the_human_told(self):
        out = self.request(submit="Place order")
        self.assertEqual((out["state"], out["reason"], out["stop"]), ("refused", "stop_pay", "pay"))
        self.assertIn("stopped before filling a form in Safari on intranet.example.com: payments are a hard stop",
                      self.messages()[0]["body"])
        self.assertEqual([f["value"] for f in self.record(out["request"])["plan"]], ["", ""])

    def test_no_such_field_is_refused_with_its_index(self):
        out = self.request([{"label": "Caller", "value": "x"}, {"label": "Room", "value": "4"}])
        self.assertEqual((out["state"], out["reason"], out["field"], out["label"]),
                         ("refused", "no_such_field", 2, "Room"))
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.record(out["request"])["plan"][0]["value"], "")

    def test_hidden_or_disabled_fields_do_not_match(self):
        self.fake.page = page(element("Caller", visible=False), element("Ticket", enabled=False))
        self.assertEqual(self.request([{"label": "Caller", "value": "x"}])["reason"], "no_such_field")
        self.assertEqual(self.request([{"label": "Ticket", "value": "x"}])["reason"], "no_such_field")

    def test_two_fields_with_one_label_are_refused(self):
        self.fake.page = page(element("Phone"), element("Phone:"))
        self.assertEqual(self.request([{"label": "Phone", "value": "1"}])["reason"], "not_unique_field")

    def test_a_secure_target_is_refused_whatever_its_label(self):
        for role, subrole in (("AXSecureTextField", None), ("AXTextField", "AXSecureTextField")):
            self.fake.page = page(element("Notes", role=role, subrole=subrole))
            self.assertEqual(self.request([{"label": "Notes", "value": "x"}])["reason"], "secure_field", role)

    def test_a_visible_password_field_refuses_the_page_a_hidden_one_does_not(self):
        self.fake.page = page(element("Caller"), secure_visible=1)
        self.assertEqual(self.request([{"label": "Caller", "value": "x"}])["reason"], "password_page")
        self.fake.page = page(element("Caller"), secure_hidden=1)
        self.assertEqual(self.request([{"label": "Caller", "value": "x"}])["reason"], "policy_auto")

    def test_a_line_break_only_into_a_text_area(self):
        self.assertEqual(self.request([{"label": "Caller", "value": "a\nb"}])["reason"], "role_not_text_area")
        self.assertEqual(self.request([{"label": "Details", "value": "a\nb"}])["reason"], "policy_auto")

    def test_unsupported_role_is_refused(self):
        self.fake.page = page(element("Go", role="AXButton"))
        self.assertEqual(self.request([{"label": "Go", "value": "x"}])["reason"], "unsupported_role")

    def test_helper_failure_refuses(self):
        self.fake.page = {"exit": 2, "reason": "not_frontmost"}
        self.assertEqual(self.request()["reason"], "not_frontmost")

    def test_busy_screen_refuses(self):
        self.lock_error = "busy"
        self.assertEqual(self.request()["reason"], "busy")
        self.assertEqual(self.fake.calls, [])

    def test_one_open_act_at_a_time(self):
        self.request()
        self.assertEqual(self.request()["reason"], "request_open")
        self.assertEqual(len(self.fake.calls), 1)            # the second request read nothing

    def test_a_changed_helper_refuses_before_reading(self):
        self.binary.write_bytes(b"deskhand build 2")
        self.assertEqual(self.request()["reason"], "helper_changed")
        self.assertEqual(self.fake.calls, [])

    def test_plan_rules(self):
        bad = [([], "1 to 20"), ([{"label": "A%d" % n, "value": ""} for n in range(21)], "1 to 20"),
               ([{"label": "Caller *", "value": ""}, {"label": "Caller", "value": ""}], "each label once"),
               ([{"label": "x" * 121, "value": ""}], "label is"), ([{"label": "A‮B", "value": ""}], "label is"),
               ([{"label": "A", "value": "x" * 2001}], "value is"), ([{"label": "A", "value": "a\tb"}], "value is"),
               ([{"label": "A"}], "value"), ([{"label": ":", "value": ""}], "label is")]
        for fields, words in bad:
            with self.assertRaisesRegex(ValueError, words):
                self.request(fields)
        with self.assertRaisesRegex(ValueError, "browser"):
            self.request(browser="firefox")
        with self.assertRaisesRegex(ValueError, "submit"):
            self.request(submit="")
        self.assertEqual(self.fake.calls, [])

    def test_calculator_tool_refuses_a_browser(self):
        with self.assertRaisesRegex(ValueError, "app must be one of: calculator"):
            self.server.call("app_act_request", {"app": "safari", "steps": [{"action": "open"}], "why": "x"})


class FillTests(FormBase):
    def test_fills_in_one_launch_then_captures(self):
        out = self.request()
        done = self.fill(out["request"])
        self.assertEqual(done["state"], "done", done)
        self.assertEqual(self.fake.calls[1], ["--fill", SAFARI, "--host", "intranet.example.com",
                                              "--label", "Caller", "--role", "AXTextField", "--text", "Erin Moss",
                                              "--label", "Short description", "--role", "AXTextField",
                                              "--text", "please order more paper"])
        self.assertEqual(self.fake.calls[2][:2], ["--capture", SAFARI])
        self.assertEqual(done["fields"][1], {"label": "Short description", "typed": 23, "prior_len": 5,
                                             "replaced": True, "read_back_ok": True})
        self.assertEqual(done["capture"]["sha256"], hashlib.sha256(PNG).hexdigest())
        self.assertTrue(done["capture"]["path"].startswith("form-"))
        self.assertEqual(self.approval(out["request"])["state"], "used")
        self.assertEqual([f["value"] for f in self.record(out["request"])["plan"]], ["", ""])
        self.assertIsNone(done["submit"])
        self.assertEqual(self.fill(out["request"])["reason"], "already_used")

    def test_a_helper_refusal_names_the_field_and_what_was_filled(self):
        self.fake.fill_report = {"exit": 2, "reason": "focus_moved", "field": 2, "done": [
            {"label": "Caller", "role": "AXTextField", "typed": 9, "prior_len": 0, "replaced": False,
             "read_back_ok": True}]}
        done = self.fill(self.request()["request"])
        self.assertEqual((done["state"], done["reason"], done["field"]), ("failed", "focus_moved", 2))
        self.assertEqual([f["label"] for f in done["fields"]], ["Caller"])
        self.assertEqual(len(self.fake.calls), 2)            # no capture after a refusal

    def test_a_read_back_mismatch_fails(self):
        self.fake.fill_report = {"exit": 0, "host": "intranet.example.com", "fields": [
            {"label": "Caller", "typed": 9, "read_back_ok": True},
            {"label": "Short description", "typed": 23, "read_back_ok": False}]}
        self.assertEqual(self.fill(self.request()["request"])["reason"], "value_mismatch")

    def test_not_idle_leaves_the_approval_unused(self):
        out = self.request()
        self.idle_values = [3.0]
        self.assertEqual(self.fill(out["request"])["reason"], "not_idle")
        self.assertEqual(self.approval(out["request"])["state"], "approved")
        self.assertEqual(len(self.fake.calls), 1)

    def test_submit_without_clicks_is_refused_in_plain_words(self):
        done = self.fill(self.request(submit="Submit")["request"])
        self.assertEqual(done["submit"]["reason"], "no_click_path")
        self.assertFalse(done["submit"]["pressed"])

    def test_submit_with_clicks_goes_to_screen_click(self):
        (self.home / "click.json").write_text(json.dumps({"enabled": True}))
        done = self.fill(self.request(submit="Submit")["request"])
        self.assertEqual((done["submit"]["next"], done["submit"]["name"]), ("screen_click_request", "Submit"))
        self.assertFalse(any(c[0] == "--press" for c in self.fake.calls))

    def test_ids_do_not_cross(self):
        with self.assertRaisesRegex(ValueError, "formfill-"):
            self.fill("appact-" + "0" * 32)
        with self.assertRaisesRegex(ValueError, "appact-"):
            self.server.call("app_act", {"request": "formfill-" + "0" * 32})

    def test_the_fill_timeout_grows_with_the_text(self):
        out = self.request([{"label": "Details", "value": "x" * 2000}])
        record = self.record(out["request"])
        self.assertGreaterEqual(__import__("synthetics.formhand", fromlist=["x"]).fill_timeout(record), 2000 * 0.016)
        with mock.patch.object(deskhand, "launcher", None), \
                mock.patch.object(deskhand, "Launcher", return_value=self.fake) as made:
            self.fill(out["request"])
        self.assertGreater(made.call_args_list[0].kwargs["timeout"], 60)

    def test_ask_mode_answer_yes_safari_approves(self):
        (self.home / "act-policy.json").write_text(json.dumps({"mode": "ask"}))
        out = self.request()
        self.answer(out["question_id"], body="yes Safari")
        done = self.fill(out["request"])
        self.assertEqual(done["state"], "done", done)


class BatchTimingTests(FormBase):
    def test_planner_sees_grouping_and_limits(self):
        tool = next(t for t in offered(self.home) if t["name"] == "form_fill_request")
        for rule in ("one request", "independent", "same form", "60", "20", "policy"):
            self.assertIn(rule, tool["description"])

    def test_one_group_one_launch_each_and_model_gap(self):
        request = self.request()
        done = self.fill(request["request"])
        before, after = request["timing"], done["timing"]
        self.assertEqual([s["step"] for s in before["steps"]], ["fields"])
        self.assertEqual([s["step"] for s in after["steps"]], ["fill", "capture"])
        self.assertLessEqual(before["end_ms"], after["start_ms"])
        for trace in (before, after):
            self.assertLessEqual(sum(s["wall_ms"] for s in trace["steps"]), trace["end_ms"] - trace["start_ms"])
            for step in trace["steps"]:
                self.assertEqual(set(step), {"step", "wall_ms"})  # older helper, no invented breakdown
        self.assertEqual(self.fill(request["request"])["timing"]["steps"], [])

    def test_native_split_is_bounded_and_numeric_only(self):
        def timed(args):
            result = self.fake(args)
            result["timing"] = dict(native_ms=7, typing_ms=5, sleep_ms=3, secret="never")
            if args[0] == "--capture":
                result["timing"]["sleep_ms"] = True
            return result

        request = self.request()
        with mock.patch.object(deskhand, "launcher", lambda cfg: timed), \
                mock.patch("synthetics.formhand._ms", side_effect=[0, 10, 30, 40, 60, 70]):
            done = self.fill(request["request"])
        self.assertEqual(done["timing"]["steps"], [
            dict(step="fill", wall_ms=20, launch_overhead_ms=13, native_ms=7, typing_ms=5, sleep_ms=3),
            dict(step="capture", wall_ms=20)])
        self.assertEqual(done["state"], "done")


if __name__ == "__main__":
    unittest.main()
