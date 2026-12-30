"""form_prepare: whose message counts, one fill per message, and what blocks a page. Temp homes only. The worker is the real
one; the helper behind it, the page reader, the idle check and the lock are stand-ins. Nothing opens Chrome."""
import contextlib
import hashlib
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from synthetics import deskhand, deskhand_chrome as worker, formprepare as f, spyglass
from synthetics.mcp import offered
from tests.test_deskhand import DESKTOP_KEY, TELEGRAM_KEY, DeskBase

SHA = "a" * 64
POST = b"fieldpost-key-for-tests"
URL = "https://example.com/contact"
TRIAL = "http://127.0.0.1:50123/deskhand/" + "b" * 32
FIELDS = [{"label": "Name *", "value": "Cedar"}, {"label": "Message", "value": "one\ntwo"},
          {"label": "Send me a copy", "value": "on"}, {"label": "Topic", "value": "Billing"}]


def control(role, *labels, secure=False):
    return dict(role=role, labels={str(n): x for n, x in enumerate(labels)}, secure=secure)


CONTROLS = [control("AXTextField", "Name *"), control("AXTextArea", "Message"), control("AXCheckBox", "Send me a copy"),
            control("AXPopUpButton", "Topic"), control("AXTextField", "Phone"), control("AXTextField", "Phone"),
            control("AXRadioButton", "Small"), control("AXButton", "Send"), control("AXTextField", "Password hint")]


class Base(DeskBase):
    def setUp(self):
        super().setUp()
        (self.home / "act-policy.json").unlink()
        self.allow()
        (self.home / "runtime.json").write_text(json.dumps({"limit_notify": "manager-1"}))
        self.store.channel_register("fieldpost", hashlib.sha256(POST).hexdigest(), ["fieldpost:"], "test")
        self.calls, self.source, self.controls, self.change = [], "<form></form>", CONTROLS, {}
        self.idle, self.frames, self.reads, self.access = True, 0, [], {"exit": 0, "accessibility": True}
        test = self

        class Launcher:
            def __init__(self, app, **kw):
                pass

            def __call__(self, args):
                return test.access if args[0] == "--preflight" else test.helper(args)

        def read(url, rules, bypass):
            self.reads.append(url)
            if isinstance(self.source, Exception):
                raise self.source
            return self.source, 1

        for target, name, value in (
                (worker.d, "Launcher", Launcher), (worker, "keeper", self.helper), (worker.d, "helper_check", lambda cfg: None),
                (worker.t, "signed", lambda: True), (worker, "CHROME", str(self.home)),
                (worker.t, "agenda_idle", lambda: self.idle), (spyglass, "reader", read),
                (spyglass, "resolve", lambda host, port: ["127.0.0.1" if host == "127.0.0.1" else "93.184.216.34"])):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def allow(self, **change):
        (self.home / f.OPT_IN).write_text(json.dumps(dict({"enabled": True, "sha256": SHA}, **change)))

    def helper(self, args):
        """The helper's report. self.change: what differs, or an exception."""
        mode, sent = args[1], json.loads(Path(args[2]).read_text())
        self.calls.append((mode, sent, args))
        self.during()
        if isinstance(self.change, BaseException):
            raise self.change
        state = "untouched" if mode == "probe" else "readBack"
        report = dict(exit=0, schema="chrome3", mode=mode, site="form", stage="complete", bound=True, done=True, marks={},
                      quit=mode == "probe", kept=mode == "fill", setter=state, frameCount=self.frames, framesChanged=False,
                      frames=[dict(host="maps.example.org")] * self.frames, formMayBeIncomplete=self.frames > 0,
                      fields=[dict(label=x["label"], state=state) for x in sent["fields"]], info=dict(controls=self.controls))
        change = dict(self.change)
        states = change.pop("states", None)
        report.update(change)
        if states:
            report["fields"] = [dict(label=x["label"], state=s) for x, s in zip(sent["fields"], states)]
        return report

    def during(self):
        pass

    def says(self, body="Please fill in %s for me" % URL, sender="david", reply=None, **kw):
        source = "telegram:" if sender == "david" else "fieldpost:"
        self.n += 1
        kw.setdefault("credential", TELEGRAM_KEY if source == "telegram:" else POST)
        return self.store.feed(sender, body, source=source + str(self.n), external_id="p%d" % self.n, reply_to=reply, **kw)["id"]

    def asks(self, body, to="david"):
        return self.bound.question_ask(to, body, key="ask-%d-%s" % (self.n, body[:9]))["id"]

    def prepare(self, request, url=URL, fields=None):
        with contextlib.redirect_stdout(None):
            return self.server.call("form_prepare", dict(dict(request=request, url=url), **({"fields": fields} if fields else {})))

    def looked(self, request=None, url=URL):
        request = request or self.says()
        out = self.prepare(request, url)
        self.assertEqual(out["state"], "looked", out)
        return request

    def refused(self, why, *args, **kw):
        before = len(self.calls)
        out = self.prepare(*args, **kw)
        self.assertEqual((out["state"], out.get("reason")), ("refused", why), out)
        self.assertEqual(len(self.calls), before)
        return out


class Offer(Base):
    def test_only_with_a_valid_opt_in(self):
        def there():
            return "form_prepare" in {t["name"] for t in offered(self.home)}
        self.assertTrue(there())
        for change in ({"enabled": False}, {"sha256": "x"}, {"frames": "yes"}, {"reviewed": "x"}, {"trial_page": URL}, {"new": 1}):
            with self.subTest(change=change):
                self.allow(**change)
                self.assertFalse(there())
                with self.assertRaisesRegex(ValueError, "Unknown tool"):
                    self.prepare("event-x")
        (self.home / f.OPT_IN).unlink()
        self.assertFalse(there())


class Look_and_fill(Base):
    def test_the_whole_way(self):
        request = self.says()
        out = self.prepare(request)
        self.assertEqual(out["state"], "looked", out)
        self.assertEqual(out["fields"][0], {"labels": ["Name *"], "kind": "text"})
        self.assertEqual(out["relied_on"]["message"], request)
        self.assertIn(URL, out["relied_on"]["text"])
        out = self.prepare(request, fields=FIELDS)
        self.assertEqual((out["state"], out["window"]), ("filled", "open"), out)
        self.assertEqual(self.calls[1][1], {"url": URL, "fields": [
            dict(label="Name", kind="line", text="Cedar"), dict(label="Message", kind="lines", text="one\ntwo"),
            dict(label="Send me a copy", kind="tick", text="on")]})
        self.assertEqual((self.calls[0][2][7:], self.calls[1][2][7:]), (["switch"], ["switch", "keep"]))
        self.assertIn('Topic = "Billing"', out["note"])
        self.assertIn("If a captcha appears", out["note"])
        self.assertEqual(len(self.reads), 2)

    def test_texts_stay_out_of_the_record_and_folders_are_private(self):
        request = self.looked()
        self.prepare(request, fields=FIELDS)
        rows = [r["data"] for r in self.store.db.execute("SELECT data FROM app_acts")]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("Cedar", rows[0])
        for path, _, files in os.walk(self.home / f.FOLDER):
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o700)
            for name in files:
                self.assertEqual(os.stat(os.path.join(path, name)).st_mode & 0o777, 0o600, name)

    def test_a_second_look_opens_nothing(self):
        request = self.looked()
        self.assertEqual(self.prepare(request)["state"], "looked")
        self.assertEqual(len(self.calls), 1)

    def test_no_fill_without_a_look(self):
        self.refused("look_first", self.says(), fields=FIELDS)

    def test_the_fields_must_fit_the_look(self):
        request = self.looked()
        for why, name, value in (("no_such_field", "name", "x"), ("not_unique_field", "Phone", "1"), ("unsupported_field", "Small", "on"),
                                 ("bad_value", "Name", "a\nb"), ("bad_value", "Name", "4111 1111 1111 1111"), ("bad_value", "Send me a copy", "yes"),
                                 ("nothing_to_fill", "Topic", "Billing")):
            with self.subTest(why=why, name=name):
                self.refused(why, request, fields=[{"label": name, "value": value}])
        self.refused("not_unique_field", request, fields=[FIELDS[0], {"label": "Name", "value": "x"}])
        self.assertEqual(self.prepare(request, fields=FIELDS)["state"], "filled")

    def test_the_policy_is_asked_first(self):
        request = self.looked()
        self.assertEqual(self.refused("policy_ask", request, fields=[{"label": "Password hint", "value": "x"}])["label"], "Password hint")
        (self.home / "act-policy.json").write_text(json.dumps({"excluded_hosts": ["example.com"]}))
        self.refused("policy_refuse", request, fields=FIELDS)
        (self.home / "act-policy.json").write_text(json.dumps({"mode": "ask"}))
        self.refused("policy_ask", request)

    def test_a_box_that_pays(self):
        self.controls = [control("AXCheckBox", "Pay now")]
        self.refused("policy_refuse", self.looked(), fields=[{"label": "Pay now", "value": "on"}])

    def test_every_label_of_a_control_counts(self):
        self.controls = [control("AXTextField", "Code", "Password"), control("AXCheckBox", "Yes", "Pay now"), control("AXTextField", "Name"),
                         control("AXCheckBox", "Fine", "x" * 200 + " pay now")]
        request = self.looked()
        for why, name, value in (("policy_ask", "Code", "x"), ("policy_refuse", "Yes", "on"), ("policy_refuse", "Fine", "on")):
            with self.subTest(name=name):
                out = self.refused(why, request, fields=[{"label": "Name", "value": "Cedar"}, {"label": name, "value": value}])
                self.assertEqual(out["label"], name)
        self.assertEqual(self.prepare(request, fields=[{"label": "Name", "value": "Cedar"}])["state"], "filled")

    def test_a_password_page(self):
        self.controls = CONTROLS + [control("AXTextField", "Secret", secure=True)]
        request = self.says()
        self.assertEqual(self.prepare(request)["reason"], "password_page")
        self.refused("password_page", request, fields=FIELDS)

    def test_the_trial_page(self):
        request = self.says("Please fill in %s." % TRIAL)
        with self.assertRaises(ValueError):
            self.prepare(request, TRIAL)
        self.allow(trial_page=TRIAL)
        self.looked(request, TRIAL)
        self.assertEqual(self.prepare(request, TRIAL, FIELDS)["state"], "filled")
        self.assertEqual((self.calls[0][1]["url"], self.reads), (TRIAL, [TRIAL, TRIAL]))
        with self.assertRaises(ValueError):
            self.prepare(request, TRIAL.replace("50123", "50124"))


class Whose_request(Base):
    def test_the_whole_address(self):
        same = ("example.com/contact", "https://example.com/contact/", "Example.com/contact.", "(https://example.com/contact)",
                "<https://example.com/contact>", "[here](https://example.com/contact)", "HTTPS://example.com/contact,")
        other = ("example.com/contact-sales", "notexample.com/contact", "www.example.com/contact", "example.com/contact/us",
                 "example.com/contact?a=1", "example.com/Contact", "example.com", "http://example.com/contact", "their contact page",
                 "x@example.com/contact", "https://evil.org/https://example.com/contact", "example.com/contact#form")
        for text in same:
            with self.subTest(text=text):
                self.assertIn(f.same(URL), f.addresses("Fill in %s please" % text))
        for text in other:
            with self.subTest(text=text):
                self.refused("no_address", self.says("Fill in %s please" % text))
        self.looked(self.says("example.com/contact please"))

    def test_the_address_given_to_the_tool(self):
        request = self.says()
        for url in ("https://example.com/contact-sales", "https://www.example.com/contact", "https://example.com/contact?a=1"):
            self.refused("no_address", request, url)
        for url in ("http://example.com/contact", "https://example.com:444/contact", "https://localhost/x", "https://10.0.0.1/x"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.prepare(request, url)
        self.looked(request, "Example.com/contact/")
        self.assertEqual(self.calls[0][1]["url"], URL + "/")

    def test_who_may_ask(self):
        self.refused("no_request", "event-" + "0" * 32)
        self.refused("not_authenticated", self.says(credential=None))
        self.refused("not_from_person", self.says(sender="colleague"))
        self.refused("not_from_person", self.says(sender="erin"))      # human, but not this home's person
        self.refused("not_from_person", self.store.feed("codex-desktop", URL, source="codex-desktop:1", external_id="d",
                                                        credential=DESKTOP_KEY)["id"])
        # The person's name, but relayed by an operator's channel.
        self.refused("not_from_person", self.store.feed("david", URL, source="codex-desktop:2", external_id="r",
                                                        credential=DESKTOP_KEY)["id"])
        self.looked(self.says(sender="manager-1"))

    def test_an_answer_to_our_question(self):
        self.refused("no_address", self.says("yes"))
        event = self.says("yes", reply=self.asks("This one? %s" % URL))
        out = self.prepare(event)
        self.assertEqual(out["state"], "looked", out)
        self.assertEqual(out["relied_on"]["text"], "yes")
        self.assertIn(URL, out["relied_on"]["question_text"])
        self.refused("no_address", self.says("yes", reply=self.asks("This one? %s-sales" % URL)))

    def test_an_answer_to_a_need(self):
        self.assertIn("need_open", self.refused("no_address", self.says("yes"))["explanation"])
        need = self.server.call("need_open", dict(kind="decide", title="Fill in the form at %s?" % URL, recommendation="Yes.", impact="I fill it in.",
                                                  done_when="You say yes or no.", key="form-1"))
        out = self.prepare(self.says("yes", reply=need["question_id"]))
        self.assertEqual((out["state"], out["relied_on"]["question"]), ("looked", need["question_id"]), out)
        self.assertIn(URL, out["relied_on"]["question_text"])

    def test_a_cut_text_says_so(self):
        out = self.prepare(self.says(URL + " " + "x" * 600 + " but don't fill it in yet"))["relied_on"]
        self.assertEqual(len(out["text"]), 500)
        self.assertIn("event_get", out.get("text_cut", ""))
        out = self.prepare(self.says("yes", reply=self.asks("%s? %s" % (URL, "x" * 600))))["relied_on"]
        self.assertIn("outbox_list", out.get("question_text_cut", ""))
        self.assertNotIn("text_cut", out)

    def test_an_answer_linked_by_hand(self):
        question = self.asks("This one? %s" % URL)
        event = self.says("yes")
        self.bound.question_resolve(question, event)
        self.refused("no_address", event)

    def test_an_answer_to_someone_elses_question(self):
        with self.assertRaises(ValueError):     # one that this home never asked doesn't even arrive
            self.says("yes", reply="question-" + "1" * 32)
        question = self.asks("This one? %s" % URL, to="colleague")
        with self.assertRaises(ValueError):
            self.says("yes", reply=question)
        self.refused("not_from_person", self.says("yes", sender="colleague", reply=question))
        # And if such an event were there after all:
        event, find = self.says("yes"), self.bound._find
        for asked in (question, "question-" + "1" * 32):
            with mock.patch.object(self.bound, "_find", lambda table, key: dict(find(table, key), reply_to=asked)
                                   if key == event else find(table, key)):
                self.refused("no_address", event)
        # A real answer passes; the same records with one thing changed don't.
        question = self.asks("Or this one? %s" % URL)
        event = self.says("yes", reply=question)
        for change in ({"to": "colleague", "to_id": None}, {"resolved_by_run": "run-1"}, {"secondhand": True}, {"answer_event_id": "event-1"}):
            with self.subTest(change=change), mock.patch.object(self.bound, "_find", lambda table, key: dict(find(table, key), **change)
                                                                if key == question else find(table, key)):
                self.refused("no_address", event)
        self.looked(event)

    def test_no_is_only_understood_when_it_stands_alone(self):
        self.refused("said_no", self.says("No.", reply=self.asks("This one? %s" % URL)))
        # Documented in docs/forms.md: the engine can't tell. The employee must read the answer that the result shows.
        out = self.prepare(self.says("No, not that page", reply=self.asks("Or this one? %s" % URL)))
        self.assertEqual((out["state"], out["relied_on"]["text"]), ("looked", "No, not that page"))


class Once(Base):
    def test_one_fill_for_each_new_message(self):
        first = self.says("Fill in %s" % URL)
        yes = self.says("yes", reply=self.asks("This one? %s" % URL))
        self.looked(first)
        self.assertEqual(self.prepare(first, fields=FIELDS)["state"], "filled")
        self.refused("request_used", first)
        self.refused("request_used", yes)
        self.refused("request_used", yes, URL + "/", FIELDS)
        new = self.looked(self.says("Once more: %s" % URL))
        self.assertEqual(self.prepare(new, fields=FIELDS)["state"], "filled")

    def test_the_fill_is_used_before_the_helper_starts(self):
        request = self.looked()
        seen = []

        def during():
            row = json.loads(self.store.db.execute("SELECT data FROM app_acts").fetchone()["data"])
            seen.append((row["state"], (row.get("spent_seq") or 0) >= 1))
        self.during = during
        self.prepare(request, fields=FIELDS)
        self.assertEqual(seen, [("running", True)])

    def test_a_call_that_never_came_back(self):
        request = self.looked()
        self.change = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.prepare(request, fields=FIELDS)
        self.change = {}
        self.refused("running", request, fields=FIELDS)
        with mock.patch.object(f, "RUN_STALE", -f.RUN_STALE):
            self.refused("blocked", self.says())
        self.unblock()
        self.refused("request_used", request)

    def unblock(self):
        row = json.loads(self.store.db.execute("SELECT data FROM app_acts").fetchone()["data"])
        self.allow(reviewed=[row["block"]])

    def test_a_refusal_before_the_helper_uses_nothing(self):
        request = self.looked()
        self.idle = False
        self.assertIn("still stands", self.refused("not_idle", request, fields=FIELDS)["explanation"])
        self.idle = True
        with mock.patch.object(worker.d, "_lock", side_effect=deskhand.Refused("busy")):
            self.refused("busy", request, fields=FIELDS)
        answers = iter((True, False))
        with mock.patch.object(worker.t, "agenda_idle", lambda: next(answers)):     # used between our check and the worker's
            self.refused("not_idle", request, fields=FIELDS)
        self.assertEqual(self.prepare(request, fields=FIELDS)["state"], "filled")

    def test_what_the_mac_lacks_uses_nothing(self):
        """Told before any Chrome opens, also the one that reads the source. No block, no try used, the look stays."""
        def row():
            return self.store.db.execute("SELECT data FROM app_acts").fetchone()
        missing = [("no_chrome", mock.patch.object(worker, "CHROME", "/none"), "Applications"),
                   ("helper_missing", mock.patch.object(worker.d, "helper_check", lambda cfg: "helper_missing"), "docs/forms.md"),
                   ("helper_changed", mock.patch.object(worker.d, "helper_check", lambda cfg: "helper_changed"), "sha256"),
                   ("helper_unsigned", mock.patch.object(worker.t, "signed", lambda: False), "download"),
                   ("no_accessibility", mock.patch.object(self, "access", dict(exit=0, accessibility=False)), "Accessibility"),
                   ("helper_moved", mock.patch.object(self, "access", dict(exit=5, reason="parent_identity")), "Finder"),
                   ("helper_silent", mock.patch.object(self, "access", dict(exit=-1, reason="timeout")), "Finder"),
                   ("folder_name", mock.patch.object(f, "FOLDER", "form prepare"), "blank")]
        request = self.says()
        for fields in (None, FIELDS):
            before, read = row(), len(self.reads)
            for why, patch, word in missing * 2:      # more often than a message has tries
                with self.subTest(why=why, fill=bool(fields)), patch:
                    said = self.refused(why, request, fields=fields)
                    self.assertIn(word, said["explanation"])
                    self.assertIn("still stands", said["explanation"])
                    self.assertNotIn("block", said)
            self.assertEqual((row(), len(self.reads)), (before, read))
            self.assertEqual(self.prepare(request, fields=fields)["state"], "filled" if fields else "looked")

    def test_a_permission_taken_away_in_between(self):
        """Gone between our check and the worker's: the record is as it was."""
        request = self.looked()
        answers = iter((dict(exit=0, accessibility=True), dict(exit=0, accessibility=False)))
        with mock.patch.object(worker.d, "Launcher", lambda app, **kw: lambda args: next(answers)):
            self.refused("no_accessibility", request, fields=FIELDS)
        self.assertEqual(self.prepare(request, fields=FIELDS)["state"], "filled")

    def test_a_block_says_who_lifts_it_and_how(self):
        for config, sender, who in (({"limit_notify": "manager-1"}, "your manager", "your person"), ({}, "your person", "your manager")):
            with self.subTest(config=config):
                (self.home / "runtime.json").write_text(json.dumps(config))
                self.change = dict(failure="restChanged", done=False)
                out = self.prepare(self.says())
                self.change = {}
                again = self.refused("blocked", self.says())
                for said in (out, again):
                    self.assertIn(sender, said["explanation"])
                    self.assertNotIn(who, said["explanation"])
                    self.assertNotIn("{", said["explanation"])
                    self.assertIn('"%s"' % out["block"], said["lift"])
                    self.assertIn(str(self.home / f.OPT_IN), said["lift"])
                self.allow(reviewed=[out["block"]])         # what `lift` says is enough
                request = self.looked(self.says())
                self.change = dict(framesChanged=True)
                out = self.prepare(request, fields=FIELDS)      # filled, and blocked
                self.assertEqual((out["state"], sender in out["explanation"], out["block"] in out["lift"]), ("filled", True, True), out)
                self.change = {}
                self.allow(reviewed=[out["block"]])
        for text in f.SENTENCES.values():
            self.assertNotIn("{", text.replace("{who}", ""))

    def test_a_known_stop_with_nothing_typed_gives_the_fill_back(self):
        request = self.looked()
        for reason, change in (("notIdle", dict(failure="notIdle")), ("noMatch", dict(failure="noMatch"))):
            self.change = dict(change, stage="fields", done=False, quit=True, kept=False, setter="untouched", states=["untouched"] * 3)
            out = self.prepare(request, fields=FIELDS)
            self.assertEqual((out["reason"], "still stands" in out["explanation"]), (reason, True), out)
        # The front app changed: that run folder is over, so a new look comes first.
        self.change.update(failure=None, end="foreground")
        self.assertIn("look again", self.prepare(request, fields=FIELDS)["explanation"])
        self.change = {}
        self.refused("look_first", request, fields=FIELDS)
        self.looked(request)
        self.assertEqual(self.prepare(request, fields=FIELDS)["state"], "filled")

    def test_a_known_stop_after_typing_needs_a_new_message(self):
        for reason in ("notIdle", "deadline", "notShown"):
            with self.subTest(reason=reason):
                self.change = {}
                request = self.looked(self.says())
                self.change = dict(failure=reason, done=False, setter="partial", states=["readBack", "untouched", "untouched"])
                out = self.prepare(request, fields=FIELDS)
                self.assertEqual((out["reason"], out["window"]), (reason, "open"), out)
                self.assertIn("new message", out["explanation"])
                self.assertIn("belongs to the helper", out["note"])
                self.refused("request_used", request)

    def test_what_blocks_the_page(self):
        touched, clean = ["readBack", "untouched", "untouched"], ["untouched"] * 3
        cases = [dict(failure=why, setter="partial", states=touched) for why in ("frameCovers", "restChanged", "somethingNew", "otherPage", "noMatch")]
        cases += [dict(failure=why, setter="untouched", states=clean, quit=True, kept=False) for why in ("frameCovers", "restChanged")]
        cases += [dict(failure="notIdle", setter="uncertain", states=["uncertain", "untouched", "untouched"]),
                  dict(schema="old"), dict(fields=None), RuntimeError("boom"),
                  dict(failure="notIdle", setter="untouched", states=clean, quit=False, kept=False)]
        for change in cases:
            with self.subTest(change=change):
                self.change = {}
                request = self.looked(self.says())
                self.change = change if isinstance(change, Exception) else dict(change, done=False)
                out = self.prepare(request, fields=FIELDS)
                self.assertEqual(out["reason"], "blocked", out)
                self.change = {}
                later = self.says()
                self.assertEqual(self.refused("blocked", later)["block"], out["block"])
                self.allow(reviewed=["block-other"])
                self.refused("blocked", later)
                self.allow(reviewed=[out["block"]])
        self.looked(self.says())

    def test_osascript_switched_on(self):
        """The helper refuses to start Chrome. The person learns which switch to turn off, then lifts the block."""
        for fill in (False, True):
            with self.subTest(fill=fill):
                self.change = {}
                request = self.looked(self.says()) if fill else self.says()
                self.change = dict(end="trustShared", ends=["trustShared"], stage="launch", bound=False, done=False, quit=True, kept=False,
                                   setter="untouched", **(dict(states=["untouched"] * 3) if fill else {}))
                out = self.prepare(request, fields=FIELDS if fill else None)
                for row in (out, self.refused("blocked", self.says())):     # also each later request
                    self.assertEqual((row["reason"], row["why"]), ("blocked", "trustShared"), row)
                    text = row["explanation"]
                    self.assertIn("switch \"osascript\" off in System Settings > Privacy & Security > Accessibility", text)
                    self.assertLess(text.index("osascript"), text.index("Then lift the block"))
                    self.assertNotIn("unexpected", text)
                    self.assertNotIn("{who}", text)
                    self.assertIn(out["block"], row["lift"])
                self.change = {}
                self.allow(reviewed=[out["block"]])
                self.looked(self.says())
        for n, ends in enumerate((["trustUnclear"], ["trustShared", "restChanged"], ["restChanged", "trustShared"])):
            with self.subTest(ends=ends):       # another reason needs a person's look, so it is never hidden
                self.change = dict(end=ends[0], ends=ends, stage="launch", bound=False, done=False)
                page = "%s?other%d" % (URL, n)
                out = self.prepare(self.says("Please fill in %s for me" % page), url=page)
                self.assertEqual((out["reason"], out["why"]), ("blocked", " + ".join(ends)), out)
                self.assertIn("unexpected", out["explanation"])
                self.assertNotIn("osascript", out["explanation"])

    def test_a_known_reason_hides_no_other(self):
        """The helper can report why the try stopped and, after it, why the kit ended."""
        touched, clean = ["readBack", "untouched", "untouched"], ["untouched"] * 3
        for hidden in ("frameCovers", "restChanged", 7):
            for setter, states in (("partial", touched), ("untouched", clean), (None, None)):
                with self.subTest(hidden=hidden, setter=setter):
                    self.change = {}
                    request = self.says() if setter is None else self.looked(self.says())
                    self.change = dict(failure=hidden, end="foreground", done=False, quit=True, kept=False)
                    if setter:
                        self.change.update(setter=setter, states=states)
                    out = self.prepare(request, fields=FIELDS if setter else None)
                    self.assertEqual((out["reason"], out.get("why")), ("blocked", "foreground + %s" % ("unknown" if hidden == 7 else hidden)), out)
                    self.change = {}
                    self.refused("blocked", self.says())
                    self.allow(reviewed=[out["block"]])
        # Everything that ended the kit counts, not only the first.
        request = self.looked(self.says())
        self.change = dict(end="foreground", ends=["foreground", "listener"], done=False, quit=True, kept=False, setter="untouched", states=clean)
        out = self.prepare(request, fields=FIELDS)
        self.assertEqual((out["reason"], out["why"]), ("blocked", "foreground + listener"), out)
        self.change = {}
        self.allow(reviewed=[out["block"]])
        # Two known ones stay known.
        request = self.looked(self.says())
        self.change = dict(failure="notIdle", end="foreground", done=False, quit=True, kept=False, setter="untouched", states=clean)
        self.assertEqual(self.prepare(request, fields=FIELDS)["reason"], "foreground")

    def test_a_profile_that_stays_blocks(self):
        self.change = dict(failure="noPage", done=False)
        with mock.patch.object(worker.shutil, "rmtree"):
            out = self.prepare(self.says())
        self.assertEqual((out["reason"], out["why"]), ("blocked", "noPage + profile_left"), out)

    def test_a_look_that_goes_elsewhere(self):
        self.change = dict(end="otherPage", done=False)
        request = self.says()
        out = self.prepare(request)
        self.assertEqual(out["reason"], "otherPage", out)
        self.change = {}
        self.looked(request, URL + "/")

    def test_tries_for_one_message_end(self):
        request = self.says()
        self.change = dict(failure="noPage", done=False)
        for _ in range(f.TRIES):
            self.assertEqual(self.prepare(request)["reason"], "noPage")
        self.refused("too_many_tries", request)
        other = self.says()
        self.assertEqual(self.prepare(other)["reason"], "noPage")
        self.refused("too_many_tries", request)     # another message's try doesn't start the count again
        self.change = {}
        self.looked(self.says())


class Page(Base):
    def test_captchas(self):
        for source in ('<script src="https://www.google.com/recaptcha/api.js"></script>', '<IFRAME data-lazy-src="//x.hcaptcha.com/1">',
                       '<script data-src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>', '<div class="x g-recaptcha">'):
            with self.subTest(source=source):
                self.source = source
                self.refused("captcha", self.says())
        self.source = '<p>recaptcha</p><img src="/recaptcha.png"><script src="/app.js"></script>'
        request = self.looked()
        self.source = '<script src="https://js.hcaptcha.com/1/api.js"></script>'
        self.refused("captcha", request, fields=FIELDS)

    def test_a_source_that_cannot_be_read(self):
        for source in ("", '<div id="main-frame-error">', spyglass.PageError("timeout", "x")):
            with self.subTest(source=source):
                self.source = source
                self.assertIn("address and the texts", self.refused("source_unread", self.says())["explanation"])

    def test_frames_need_the_managers_setting(self):
        self.frames = 2
        request = self.says()
        out = self.prepare(request)
        self.assertEqual(out["embedded"], dict(count=2, hosts=["maps.example.org"] * 2, changed=False, form_may_be_incomplete=True))
        self.assertIn("Part of the form may be", out["tell_the_person"])
        self.refused("frames", request, fields=FIELDS)
        self.allow(frames=["https://example.com/other"])
        self.refused("frames", request, fields=FIELDS)
        self.allow(frames=["example.com/contact/"])
        out = self.prepare(request, fields=FIELDS)
        self.assertEqual(out["state"], "filled", out)
        self.assertIn("Part of the form may be", out["note"])
        self.allow(frames=True)
        self.assertEqual(self.prepare(self.looked(), fields=FIELDS)["state"], "filled")

    def later(self, change, why, **kw):
        """A fill whose report shows what the look didn't: the person keeps the window, the page is blocked."""
        request = self.looked(self.says())
        self.change = change
        out = self.prepare(request, fields=FIELDS)
        self.change = {}
        self.assertEqual((out["state"], out["window"], out.get("why")), ("filled", "open", why), out)
        self.assertIn("is blocked until", out["explanation"])
        self.assertIn("The page changed after", out["note"])
        self.assertEqual(self.refused("blocked", self.says())["block"], out["block"])
        self.allow(reviewed=[out["block"]], **kw)
        self.refused("request_used", request)

    def test_what_appears_after_the_look(self):
        frame = dict(frameCount=1, frames=[dict(host="maps.example.org")])
        secret = dict(info=dict(controls=CONTROLS + [control("AXTextField", "Secret", secure=True)]))
        planned = dict(info=dict(controls=[control("AXTextField", "Name", secure=True)] + CONTROLS[1:]))     # the helper drops the star
        for change, why in ((frame, "newFrames"), (dict(framesChanged=True), "newFrames"), (secret, "newPassword"), (planned, "newPassword"),
                            (dict(frame, **secret), "newFrames + newPassword"), (dict(info={}), "unclear"), (dict(frameCount=None), "unclear")):
            with self.subTest(why=why, change=list(change)):
                self.later(change, why)
        request = self.looked(self.says())
        self.allow(frames=True)
        self.change = frame
        self.assertNotIn("block", self.prepare(request, fields=FIELDS))
        self.change = {}
        self.later(secret, "newPassword", frames=True)

    def test_what_appears_before_a_stop(self):
        frame = dict(failure="notIdle", done=False, frameCount=1, frames=[dict(host="maps.example.org")])
        request = self.looked()
        self.change = dict(frame, quit=True, kept=False, setter="untouched", states=["untouched"] * 3)
        self.assertIn("look again", self.prepare(request, fields=FIELDS)["explanation"])
        self.change = {}
        self.refused("look_first", request, fields=FIELDS)      # the old look would have let it through again
        self.looked(request)
        self.change = dict(frame, setter="partial", states=["readBack", "untouched", "untouched"])
        out = self.prepare(request, fields=FIELDS)
        self.assertEqual((out["reason"], out["why"], out["window"]), ("blocked", "notIdle + newFrames", "open"), out)
        self.assertIn("The page changed after", out["note"])


if __name__ == "__main__":
    unittest.main()
