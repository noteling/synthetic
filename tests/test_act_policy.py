"""Act policy s1 (P0 r1 df400e9f, Codex GO event-217a14cc, O1 ruling event-ba9bf3f8, unpark event-4fbd1ad9).

Clicks and app acts make no question by default (mode auto). Stops: pay refuses (one line to the human), a sign-in
or password control asks, book/reserve asks, any other Noteling "confirm" control asks, a send word presses with
--named-approval while the send stop is off. Mode ask is the old flow. The policy never reads the owner's adapter or
brain-config (David's constraint, event-61c231c5)."""

import builtins
import contextlib
import io
import json
import os
import stat
import unittest
from pathlib import Path
from unittest import mock

from synthetics import actpolicy, authority, click, countersign, deskhand, doctor, satchel
from synthetics.cli import main
from tests.test_click import FIRED, ClickBase, Fake, prepared
from tests.test_deskhand import DeskBase, plan


def _messages(store, to="david"):
    rows = store.db.execute("SELECT data FROM messages").fetchall()
    return [m for m in (json.loads(r["data"]) for r in rows) if m.get("to") == to and m.get("kind") == "message"]


class ClassifyTests(unittest.TestCase):
    def policy(self, **changes):
        return actpolicy.validate(changes)

    def test_defaults_when_no_file(self):
        self.assertEqual(actpolicy.DEFAULTS["mode"], "auto")
        self.assertEqual(actpolicy.validate({}), {"mode": "auto", "stops": {
            "pay": "refuse", "credentials": "ask", "send": "off", "destructive": "off"}, "excluded_hosts": []})

    def test_plain_controls_are_auto(self):
        for name in ("Add to cart", "Next page", "Show more", "Continue", "Search", "Open settings"):
            self.assertEqual(actpolicy.classify(self.policy(), [name], guard="safe"), ("auto", None), name)

    def test_pay_words_refuse(self):
        for name in ("Pay now", "Purchase", "Buy it", "Checkout", "Check out", "Place order", "Order", "Donate $5",
                     "Subscribe", "Transfer funds", "Confirm order", "PAY"):
            self.assertEqual(actpolicy.classify(self.policy(), [name]), ("refuse", "pay"), name)

    def test_sort_by_order_is_an_accepted_false_positive(self):
        # O3: a sort/filter "Order" control is still matched (logged and refused; accepted false positive).
        self.assertEqual(actpolicy.classify(self.policy(), ["Sort by order"]), ("refuse", "pay"))

    def test_book_and_reserve_ask(self):
        for name in ("Book", "Reserve a table", "Book now"):
            self.assertEqual(actpolicy.classify(self.policy(), [name]), ("ask", "pay_ask"), name)

    def test_credentials_ask(self):
        for name in ("Sign in", "Log in", "Login", "Sign up", "Password", "Forgot password?", "Continue with Google",
                     "Create account", "Verify", "Sign"):
            self.assertEqual(actpolicy.classify(self.policy(), [name]), ("ask", "credentials"), name)

    def test_secure_field_role_asks_whatever_its_name(self):
        self.assertEqual(actpolicy.classify(self.policy(), ["Notes"], role="AXSecureTextField"),
                         ("ask", "credentials"))

    def test_word_boundaries(self):
        for name in ("Payload viewer", "Booking history page", "Sender list", "Display", "Orderly", "Repay",
                     "Signature pad", "Postcode", "Shareholders"):
            self.assertIsNone(actpolicy.category(name), name)
        self.assertIsNone(actpolicy.category("Payload"))
        self.assertIsNone(actpolicy.category("Bookmarks"))
        self.assertIsNone(actpolicy.category("Repay"))

    def test_send_and_destructive_are_off_by_default_and_configurable(self):
        self.assertEqual(actpolicy.classify(self.policy(), ["Send"], guard="confirm"), ("auto", None))
        self.assertEqual(actpolicy.classify(self.policy(), ["Delete"], guard="confirm"), ("auto", None))
        on = self.policy(stops={"send": "ask", "destructive": "refuse"})
        self.assertEqual(actpolicy.classify(on, ["Reply all"]), ("ask", "send"))
        self.assertEqual(actpolicy.classify(on, ["Delete item"]), ("refuse", "destructive"))

    def test_leftover_words_placement(self):
        # Departure named in the freeze: approve/accept/agree/confirm/place -> send; reject -> destructive.
        for word in ("Approve", "Accept", "Agree", "Confirm", "Place", "Submit", "Post", "Publish", "Share"):
            self.assertEqual(actpolicy.category(word), "send", word)
        for word in ("Reject", "Remove", "Discard", "Unsubscribe", "Delete"):
            self.assertEqual(actpolicy.category(word), "destructive", word)

    def test_other_confirm_asks(self):
        # O1: Noteling says confirm and no word explains it (e.g. a "Continue" with id checkout-btn): ask once.
        self.assertEqual(actpolicy.classify(self.policy(), ["Continue"], guard="confirm"), ("ask", "confirm"))

    def test_order_excluded_then_pay_then_credentials(self):
        p = self.policy(excluded_hosts=["intranet.example.com"])
        self.assertEqual(actpolicy.classify(p, ["Next"], host="intranet.example.com"), ("refuse", "excluded_host"))
        self.assertEqual(actpolicy.classify(p, ["Sign in to pay"]), ("refuse", "pay"))
        self.assertEqual(actpolicy.classify(p, ["Sign in and send"]), ("ask", "credentials"))

    def test_place_alone_is_send_but_place_order_is_pay(self):
        # d1 ruling (Codex event-19918938): pay is checked before send, so "place order" refuses even when send asks.
        p = self.policy(stops={"send": "ask"})
        self.assertEqual(actpolicy.classify(p, ["Place"]), ("ask", "send"))
        self.assertEqual(actpolicy.classify(p, ["Place order"]), ("refuse", "pay"))
        # One act pressing both labels: pay still wins over send (pins the check order, mutant m32).
        self.assertEqual(actpolicy.classify(p, ["Place", "Place order"]), ("refuse", "pay"))
        self.assertEqual(actpolicy.classify(p, ["Place order", "Place"]), ("refuse", "pay"))

    def test_typed_text_goes_by_its_target_field_only(self):
        # d11 (Codex event-19918938): typed text is never word-classified; only where it goes can ask.
        p = self.policy(stops={"send": "ask", "destructive": "refuse"})
        self.assertEqual(actpolicy.classify(p, [], typed_into=[("Description", "AXTextArea")]), ("auto", None))
        self.assertEqual(actpolicy.classify(p, [], typed_into=[("Notes", "AXSecureTextField")]),
                         ("ask", "credentials"))
        self.assertEqual(actpolicy.classify(p, [], typed_into=[("Password:", "AXTextField")]), ("ask", "credentials"))
        self.assertEqual(actpolicy.classify(p, [], typed_into=[("Order number", "AXTextField")]), ("auto", None))
        self.assertEqual(actpolicy.classify(p, ["Next"], typed_into=[(None, None)]), ("auto", None))

    def test_stop_off_lets_its_words_through(self):
        p = self.policy(stops={"pay": "off", "credentials": "off"})
        self.assertEqual(actpolicy.classify(p, ["Pay now"], guard="confirm"), ("auto", None))
        self.assertEqual(actpolicy.classify(p, ["Book"]), ("auto", None))
        self.assertEqual(actpolicy.classify(p, ["Sign in"]), ("auto", None))

    def test_mode_ask_asks_everything(self):
        self.assertEqual(actpolicy.classify(self.policy(mode="ask"), ["Next"]), ("ask", "mode"))

    def test_invalid_values_refused(self):
        for bad in ({"mode": "yes"}, {"stops": {"pay": "maybe"}}, {"stops": {"shop": "off"}}, {"extra": 1},
                    {"excluded_hosts": "a.com"}, {"excluded_hosts": ["https://a.com/x"]}, [], "auto"):
            with self.assertRaises(actpolicy.PolicyError, msg=bad):
                actpolicy.validate(bad)

    def test_read_fails_closed(self):
        with contextlib.ExitStack() as stack:
            import tempfile
            home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            self.assertEqual(actpolicy.read(home), (actpolicy.validate({}), None))
            (home / actpolicy.FILE).write_text("{not json", encoding="utf-8")
            policy, error = actpolicy.read(home)
            self.assertEqual(policy["mode"], "ask")
            self.assertIn("unreadable", error)
            (home / actpolicy.FILE).write_text(json.dumps({"mode": "free"}), encoding="utf-8")
            policy, error = actpolicy.read(home)
            self.assertEqual(policy["mode"], "ask")
            self.assertIn("mode", error)


class AutoClickBase(ClickBase):
    """ClickBase with no act-policy.json: the default, mode auto."""

    def setUp(self):
        super().setUp()
        (self.home / actpolicy.FILE).unlink()
        self.idle = [900.0]
        click.idle = lambda: self.idle.pop(0) if self.idle else 900.0
        self.addCleanup(setattr, click, "idle", None)

    def confirm(self, name):
        self.fake.prepare = prepared(guard="confirm")
        return self.ask(name)


class AutoClickTests(AutoClickBase):
    def test_safe_control_needs_no_question_and_presses_once(self):
        asked = self.ask()
        self.assertEqual((asked["state"], asked["reason"], asked["policy"]), ("asked", "policy_auto", "auto"))
        self.assertIsNone(asked["question_id"])
        self.assertEqual(self.questions(), [])
        approval = self.store._get("approvals", self.record(asked["request"])["approval_id"])
        self.assertEqual((approval["state"], approval["decided_by_event"], approval["question_id"]),
                         ("approved", "policy:auto", None))
        self.assertEqual(approval["policy"], {"mode": "auto", "stop": None})
        done = self.fire(asked["request"])
        self.assertEqual((done["state"], done["pressed"]), ("done", True))
        self.assertEqual(self.store._get("approvals", approval["id"])["state"], "used")
        self.assertEqual(self.fire(asked["request"])["reason"], "already_used")
        self.assertEqual(len(self.fake.fires()), 1)
        self.assertEqual(_messages(self.store), [])

    def test_send_word_confirm_presses_with_named_approval(self):
        asked = self.confirm("Send")
        self.assertEqual((asked["state"], asked["policy"], asked["guard"]), ("asked", "auto", "confirm"))
        self.assertEqual(self.questions(), [])
        done = self.fire(asked["request"])
        self.assertEqual(done["state"], "done")
        fire = self.fake.fires()[0]
        self.assertEqual(fire[fire.index("--named-approval") + 1], "Send")

    def test_pay_word_is_refused_and_the_human_told_once(self):
        asked = self.confirm("Pay now")
        self.assertEqual((asked["state"], asked["reason"], asked["policy"], asked["stop"]),
                         ("refused", "stop_pay", "stopped", "pay"))
        self.assertTrue(asked["told_human"])
        self.assertEqual(self.questions(), [])
        lines = _messages(self.store)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["body"], 'Rowan was stopped before pressing "Pay now" on www.example-shop.test: '
                                           'payments are a hard stop. Nothing was pressed.')
        approval = self.store._get("approvals", self.record(asked["request"])["approval_id"])
        self.assertEqual((approval["state"], approval["reason"], approval["decided_by_event"]),
                         ("declined", "stop_pay", "policy:stop:pay"))
        self.assertEqual(self.fire(asked["request"])["state"], "refused")
        self.assertEqual(self.fake.fires(), [])
        audits = [r["action"] for r in self.store.db.execute("SELECT action FROM audit").fetchall()]
        self.assertIn("approval.refused", audits)

    def test_pay_word_on_a_safe_control_is_refused_too(self):
        self.assertEqual(self.ask("Buy now")["reason"], "stop_pay")
        self.assertEqual(self.ask("Sort by order")["reason"], "stop_pay")

    def test_other_confirm_asks_david(self):
        asked = self.confirm("Continue")
        self.assertEqual(asked["state"], "asked")
        self.assertIsNotNone(asked["question_id"])
        question = self.store._get("questions", asked["question_id"])
        self.assertEqual(question["to"], "david")
        self.assertIn("It asks because Noteling marks this control as one that needs confirmation.",
                      question["body"])
        self.assertEqual(self.fire(asked["request"])["reason"], "waiting")
        self.answer(asked["question_id"], body="yes Continue")
        done = self.fire(asked["request"])
        self.assertEqual(done["state"], "done")
        fire = self.fake.fires()[0]
        self.assertEqual(fire[fire.index("--named-approval") + 1], "Continue")

    def test_sign_in_asks_david(self):
        asked = self.ask("Sign in")
        self.assertIsNotNone(asked["question_id"])
        body = self.store._get("questions", asked["question_id"])["body"]
        self.assertIn("It asks because it looks like signing in or a password.", body)
        approval = self.store._get("approvals", self.record(asked["request"])["approval_id"])
        self.assertEqual(approval["policy"], {"mode": "auto", "stop": "credentials"})

    def test_password_field_asks_david_whatever_its_name(self):
        hit = dict(prepared()["find"]["hits"][0], kind="password field", role="AXTextField")
        self.fake.prepare = prepared(find={"match": "exact", "count": 1, "unique": True, "hits": [hit]})
        asked = self.ask("Notes")
        self.assertIsNotNone(asked["question_id"])
        self.assertIn("signing in or a password", self.store._get("questions", asked["question_id"])["body"])

    def test_book_asks_david(self):
        asked = self.ask("Book")
        self.assertIsNotNone(asked["question_id"])
        self.assertIn("booking or reserving", self.store._get("questions", asked["question_id"])["body"])

    def test_forbidden_and_sheet_open_are_refused(self):
        self.fake.prepare = prepared(guard="forbidden")
        self.assertEqual(self.ask("Close window")["reason"], "guard")
        self.fake.prepare = prepared(ok=False, exit=7, reason="sheet_open")
        self.assertEqual(self.ask("Next")["reason"], "sheet_open")
        self.fake.prepare = prepared(page={"site": "x", "sheetOpen": True})
        self.assertEqual(self.ask("Next")["reason"], "sheet_open")
        self.assertEqual(self.fake.fires(), [])
        self.assertEqual(self.questions(), [])

    def test_unknown_guard_is_refused(self):
        self.fake.prepare = prepared(guard="maybe")
        self.assertEqual(self.ask("Next")["reason"], "bad_report")

    def test_not_idle_leaves_the_auto_approval_unused(self):
        asked = self.ask()
        self.idle[:] = [5.0]
        out = self.fire(asked["request"])
        self.assertEqual((out["state"], out["reason"], out["idle_s"]), ("asked", "not_idle", 5))
        self.assertEqual(self.fake.fires(), [])
        self.assertEqual(self.store._get("approvals", self.record(asked["request"])["approval_id"])["state"],
                         "approved")
        self.idle[:] = [None]
        self.assertEqual(self.fire(asked["request"])["reason"], "not_idle")
        self.assertEqual(self.fire(asked["request"])["state"], "done")

    def test_answered_click_is_not_idle_checked(self):
        asked = self.ask("Sign in")
        self.answer(asked["question_id"], body="yes Sign in")
        self.idle[:] = [0.0]
        self.assertEqual(self.fire(asked["request"])["state"], "done")

    def test_one_open_request_still_holds(self):
        self.assertEqual(self.ask()["policy"], "auto")
        self.assertEqual(self.ask("Next")["reason"], "request_open")

    def test_request_opened_during_prepare_refuses_the_auto_approval(self):
        # The in-transaction re-check: another request opens after the first request_open check (here, while
        # Noteling prepares). The policy must not approve a second open request.
        from synthetics.store import timestamp
        real = self.fake

        def racing(args):
            click._save(self.bound, {"id": "click-racer", "state": "asked", "asked_at": timestamp()}, "click.asked")
            return real(args)

        click.reader = racing
        refused = self.ask()
        self.assertEqual((refused["state"], refused["reason"]), ("refused", "request_open"))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 0)

    def test_auto_approval_lapses_after_ten_minutes(self):
        asked = self.ask()
        approval = self.store._get("approvals", self.record(asked["request"])["approval_id"])
        approval["use_by"] = "2020-01-01T00:00:00.000000Z"
        self.store.db.execute("UPDATE approvals SET data=? WHERE id=?", (json.dumps(approval), approval["id"]))
        self.assertEqual(self.fire(asked["request"])["state"], "expired")
        self.assertEqual(self.fake.fires(), [])

    def test_excluded_host_refuses(self):
        (self.home / actpolicy.FILE).write_text(json.dumps({"excluded_hosts": ["www.example-shop.test"]}))
        out = self.ask()
        self.assertEqual(out["reason"], "stop_excluded_host")
        self.assertIn("this site is on the owner's excluded list", _messages(self.store)[0]["body"])

    def test_no_human_still_refuses(self):
        from synthetics.capture import write_humans
        write_humans(self.home, {"default_human": None, "senders": [], "channel_prefixes": []})
        self.assertEqual(self.ask()["reason"], "no_human")

    def test_invalid_file_fails_closed_to_asking(self):
        (self.home / actpolicy.FILE).write_text("{oops", encoding="utf-8")
        asked = self.ask()
        self.assertIsNotNone(asked["question_id"])       # mode ask: the old flow, word refusals first
        self.assertEqual(self.ask("Pay now")["reason"], "denied_word")

    def test_mode_ask_is_the_old_flow(self):
        (self.home / actpolicy.FILE).write_text(json.dumps({"mode": "ask"}))
        self.assertEqual(self.ask("Send")["reason"], "denied_word")
        self.assertEqual(self.fake.calls, [])
        self.fake.prepare = prepared(guard="confirm")
        self.assertEqual(self.ask("Continue")["reason"], "guard")
        self.fake.prepare = prepared()
        self.assertIsNotNone(self.ask()["question_id"])

    def test_auto_mode_ignores_standing_grants(self):
        grants = {"grants": [{"id": "g1", "kind": "click", "host": "127.0.0.1", "names": ["Next"],
                              "until": "2099-01-01T00:00:00Z", "max_uses": 3}]}
        (self.home / countersign.GRANTS_FILE).write_text(json.dumps(grants))
        asked = self.ask()
        self.assertNotIn("granted", asked)
        self.assertEqual(self.store._get("approvals", self.record(asked["request"])["approval_id"])
                         ["decided_by_event"], "policy:auto")

    def test_recent_lists_the_policy(self):
        self.ask()
        self.assertEqual(click.recent(self.store)[0]["policy"], {"mode": "auto", "decision": "auto", "stop": None})

    def test_lookout_shows_auto_and_stopped(self):
        from synthetics import lookout, sharedstatus
        self.fire(self.ask()["request"])
        self.ask("Pay now")
        sharedstatus.write(self.bound)
        html = lookout.team_page(self.home.parent, agents={})
        self.assertIn("<th>policy</th>", html)
        self.assertIn("<td>auto</td>", html)
        self.assertIn("<td>stopped</td>", html)

    def test_classify_is_called_for_every_click(self):
        with mock.patch.object(actpolicy, "classify", wraps=actpolicy.classify) as spy:
            self.ask()
        spy.assert_called_once()
        self.assertEqual(spy.call_args.args[1], ["Add to cart"])


class AutoDeskTests(DeskBase):
    def setUp(self):
        super().setUp()
        (self.home / actpolicy.FILE).unlink()

    def test_plan_runs_with_no_question(self):
        asked = self.ask()
        self.assertEqual((asked["state"], asked["reason"], asked["policy"]), ("asked", "policy_auto", "auto"))
        self.assertIsNone(asked["question_id"])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM questions").fetchone()[0], 0)
        self.assertEqual(self.approval(asked["request"])["decided_by_event"], "policy:auto")
        done = self.act(asked["request"])
        self.assertEqual(done["state"], "done", done)
        self.assertEqual(self.approval(asked["request"])["state"], "used")

    def test_idle_check_still_applies(self):
        asked = self.ask()
        self.idle_values = [3.0]
        self.assertEqual(self.act(asked["request"])["reason"], "not_idle")
        self.assertEqual(self.fake.calls, [])

    def test_every_press_is_classified_and_typed_text_is_not(self):
        # d11: press labels are classified; typed text is not (its target is the app, not a field).
        with mock.patch.object(actpolicy, "classify", wraps=actpolicy.classify) as spy:
            self.ask()
        spy.assert_called_once()
        self.assertEqual(spy.call_args.args[1], ["All Clear"])

    def test_typed_order_more_paper_into_a_plain_field_is_auto(self):
        # d11 (Codex event-19918938): ticket text such as "please order more paper" must not refuse or ask.
        real = deskhand.check

        def check(*args):
            steps = real(*args)
            for s in steps:
                if s["action"] == "type":
                    s["text"] = "please order more paper, sign off by Friday, remove the old printer"
            return steps
        with mock.patch.object(deskhand, "check", side_effect=check):
            asked = self.ask()
        self.assertEqual((asked["state"], asked["reason"], asked["policy"]), ("asked", "policy_auto", "auto"))
        self.assertEqual(_messages(self.store), [])

    def test_a_stop_word_in_a_plan_refuses_and_tells_the_human(self):
        with mock.patch.object(deskhand, "plan_texts", return_value=["Pay"]):
            asked = self.ask()
        self.assertEqual((asked["state"], asked["reason"]), ("refused", "stop_pay"))
        self.assertIn("Vesper was stopped before using Calculator: payments are a hard stop.",
                      _messages(self.store)[0]["body"])
        self.assertEqual(self.approval(asked["request"])["decided_by_event"], "policy:stop:pay")

    def test_mode_ask_asks(self):
        (self.home / actpolicy.FILE).write_text(json.dumps({"mode": "ask"}))
        self.assertIsNotNone(self.ask()["question_id"])


def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
    env.update(extra)
    return env


class CliTests(ClickBase):
    def cli(self, *argv, session=False):
        env = _clean_env(**({authority.SESSION_ENV: self.run, authority.HOME_ENV: str(self.home)} if session else {}))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(["--home", str(self.home)] + list(argv))
        self.err = err.getvalue()
        return code, out.getvalue()

    def test_show_set_and_file_mode(self):
        (self.home / actpolicy.FILE).unlink()
        code, out = self.cli("act-policy", "show")
        shown = json.loads(out)
        self.assertEqual((code, shown["mode"], shown["valid"], shown["configured"]), (0, "auto", True, False))
        self.assertEqual(self.cli("act-policy", "stop", "send", "ask")[0], 0)
        self.assertEqual(self.cli("act-policy", "hosts", "add", "Intranet.Example.com")[0], 0)
        self.assertEqual(self.cli("act-policy", "mode", "ask")[0], 0)
        written = json.loads((self.home / actpolicy.FILE).read_text())
        self.assertEqual(written, {"mode": "ask", "stops": {"pay": "refuse", "credentials": "ask", "send": "ask",
                                                            "destructive": "off"},
                                   "excluded_hosts": ["intranet.example.com"]})
        self.assertEqual(stat.S_IMODE(os.stat(self.home / actpolicy.FILE).st_mode), 0o600)
        self.cli("act-policy", "hosts", "remove", "intranet.example.com")
        self.assertEqual(json.loads((self.home / actpolicy.FILE).read_text())["excluded_hosts"], [])

    def test_invalid_file_is_shown_and_replaced_from_defaults(self):
        (self.home / actpolicy.FILE).write_text("{bad", encoding="utf-8")
        shown = json.loads(self.cli("act-policy", "show")[1])
        self.assertEqual((shown["mode"], shown["valid"]), ("ask", False))
        self.cli("act-policy", "stop", "pay", "ask")
        self.assertEqual(actpolicy.read(self.home)[0]["stops"]["pay"], "ask")
        self.assertEqual(actpolicy.read(self.home)[0]["mode"], "auto")

    def test_a_session_cannot_change_its_policy(self):
        before = (self.home / actpolicy.FILE).read_text()
        for argv in (("mode", "auto"), ("stop", "pay", "off"), ("hosts", "add", "a.com")):
            code, _ = self.cli("act-policy", *argv, session=True)
            self.assertNotEqual(code, 0, argv)
            self.assertIn("owner_only", self.err)
        self.assertEqual((self.home / actpolicy.FILE).read_text(), before)
        code, out = self.cli("act-policy", "show", session=True)
        self.assertEqual((code, json.loads(out)["mode"]), (0, "ask"))
        for op in ("act-policy mode", "act-policy stop", "act-policy hosts"):
            self.assertIn(op, authority.OWNER_ONLY)


class HomeFileTests(ClickBase):
    def test_doctor_reports_an_invalid_file(self):
        (self.home / actpolicy.FILE).write_text(json.dumps({"mode": "sometimes"}))
        report = doctor.diagnose(self.home)
        self.assertEqual(report["act_policy"]["mode"], "ask")
        self.assertFalse(report["act_policy"]["valid"])
        self.assertIn("act_policy_invalid", [f["code"] for f in report["findings"]])

    def test_doctor_quiet_on_a_valid_or_missing_file(self):
        (self.home / actpolicy.FILE).unlink()
        report = doctor.diagnose(self.home)
        self.assertEqual((report["act_policy"]["mode"], report["act_policy"]["valid"]), ("auto", True))
        self.assertNotIn("act_policy_invalid", [f["code"] for f in report["findings"]])

    def test_satchel_carries_the_policy(self):
        self.assertIn(actpolicy.FILE, satchel.CONFIG_JSON)
        self.assertNotIn(actpolicy.FILE, satchel.EXCLUDED_FILES)

    def test_policy_reads_only_its_own_file(self):
        # David's constraint (event-61c231c5): never read, block or inspect the adapter or brain-config.
        opened = []
        real = builtins.open

        def spy(path, *args, **kwargs):
            opened.append(str(path))
            return real(path, *args, **kwargs)

        with mock.patch("builtins.open", spy):
            actpolicy.read(self.home)
            actpolicy.classify(actpolicy.read(self.home)[0], ["Sign in"])
        self.assertTrue(opened)
        self.assertTrue(all(p == str(self.home / actpolicy.FILE) for p in opened), opened)
        source = Path(actpolicy.__file__).read_text(encoding="utf-8")
        code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
        body = code.split('"""', 2)[2]        # past the module docstring, which names what is never read
        for word in ("brainconfig", "brain-config", "keychain", "security ", "adapter", "sso", "postern",
                     "telegram", "channel"):
            self.assertNotIn(word, body.lower(), word)


class SetupWritesDefaultsTests(unittest.TestCase):
    def test_new_home_gets_the_default_file_through_the_owner_cli(self):
        from synthetics import setup
        calls = []

        class S(setup.Setup):
            def __init__(self):
                self.home, self.owner, self.name, self.role, self.purpose = Path("/x"), "david", "N", "r", ""
                self.prefix, self.steps, self.identity, self.out = "postern:", [], None, None
                self._ids = [None, {"id": "e1", "name": "N"}]

            def _read_identity(self):
                return self._ids.pop(0)

            def cli(self, *argv, check=True):
                calls.append(argv)

        s = S()
        s.employee()
        self.assertIn(("act-policy", "mode", "auto"), calls)
        self.assertEqual(calls[0][0], "init")


if __name__ == "__main__":
    unittest.main()
