"""Standing grants for the two test hosts David cleared (owner yes relayed by the manager, 2026-12-07): a grant may
name a loopback host or the public test site the-internet.herokuapp.com, and nothing else. The host list is in
reviewed code; a third host takes a change, never a file edit. Each grant still matches only its own exact host,
so look-alike hosts ask. Temp homes only; the click is driven through tests/test_click.py's fake Noteling reader."""

import contextlib
import io
import json
import os
from unittest import mock

from synthetics import authority
from synthetics.cli import main
from tests.test_click import HIT, prepared
from tests.test_i181_grants import LOCAL, GRANTS_FILE, GrantBase, _clean_env, _until, grant

SITE = "the-internet.herokuapp.com"   # literal: the tests fail on behaviour, not on a missing name
URL = "https://the-internet.herokuapp.com/add_remove_elements/"
NAME = "Add Element"


def public(**changes):
    entry = {"id": "the-internet-add", "kind": "click", "host": SITE, "names": [NAME], "until": _until(),
             "max_uses": 20}
    entry.update(changes)
    return entry


def fixture(**changes):
    return grant(**dict(dict(names=["Save for later"]), **changes))


class HostBase(GrantBase):
    def page(self, host, name=NAME):
        """A --click --prepare report shaped as Noteling v0.10.10 sends it (HeadlessClick.Report): `host` is
        page.key.host (no scheme, port or path), and the page's `site` is a kind word, `other` for a public page."""
        self.fake.prepare = prepared(host=host, find={"match": "exact", "count": 1, "unique": True,
                                                       "hits": [dict(HIT, label=name)]},
                                     page={"site": "other", "sheetOpen": False, "elements": 9})

    def fixture_page(self, name="Save for later"):
        self.fake.prepare = prepared(host=LOCAL, find={"match": "exact", "count": 1, "unique": True,
                                                        "hits": [dict(HIT, label=name)]},
                                     page={"site": LOCAL, "sheetOpen": False, "elements": 9})


class PublicGrantTests(HostBase):
    def test_h1_the_internet_grant_approves_add_element_with_no_question(self):
        self.grants(public())
        self.page(SITE)
        outbox = self.outbox()
        asked = self.ask(name=NAME)
        self.assertEqual((asked["state"], asked["question_id"], asked["granted"]), ("asked", None, "the-internet-add"))
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.outbox(), outbox)
        approval = self.approval(asked["request"])
        self.assertEqual((approval["state"], approval["decided_by_event"]), ("approved", "grant:the-internet-add"))
        self.assertEqual(approval["action"], 'press the control "Add Element" on the-internet.herokuapp.com')
        done = self.fire(asked["request"])
        self.assertEqual((done["state"], done["pressed"]), ("done", True))

    def test_h1_recorded_r3_click_fields_are_what_a_grant_matches_and_stores(self):
        """Pinned on the stored record of the live r3 press (click-d748299b, manager home, read 2026-12-07 02:19Z,
        relayed verbatim by the manager): host "the-internet.herokuapp.com", guard "safe", find exact/1/unique,
        role "button", name "Add Element", state "done". page.site is not in that record, so nothing is asserted
        about it here."""
        self.grants(public())
        self.page(SITE)
        asked = self.ask(name=NAME, role="button")         # the role the r3 kit's S-fire session passed
        self.assertEqual(asked["granted"], "the-internet-add")
        self.assertEqual(self.fire(asked["request"])["state"], "done")
        row = self.store._get("clicks", asked["request"])
        found = row["find"]
        self.assertEqual((row["host"], row["guard"], row["role"], row["name"], row["state"]),
                         ("the-internet.herokuapp.com", "safe", "button", "Add Element", "done"))
        self.assertEqual((found["match"], found["count"], found["unique"]), ("exact", 1, True))

    def test_h1_report_host_with_scheme_port_or_case_still_matches(self):
        self.grants(public())
        for reported in (URL, "https://the-internet.herokuapp.com:443/", "The-Internet.HerokuApp.com"):
            with self.subTest(reported=reported):
                self.page(reported)
                asked = self.ask(name=NAME)
                self.assertEqual(asked["granted"], "the-internet-add")
                self.assertEqual(self.fire(asked["request"])["state"], "done")

    def test_h2_look_alike_hosts_ask(self):
        self.grants(public())
        for reported in ("www.the-internet.herokuapp.com", "the-internet.herokuapp.com.evil.test", "herokuapp.com",
                         "the-internet.herokuapp.co", "evil-the-internet.herokuapp.com", "127.0.0.1"):
            with self.subTest(reported=reported):
                self.page(reported)
                self.assertAsked(self.ask(name=NAME))
                self.store.db.execute("DELETE FROM clicks")

    def test_h2_grant_matches_its_exact_host_even_if_a_longer_host_were_allowed(self):
        """The exact match in grant_for is a second guard, not only the GRANT_HOSTS gate: were a longer host ever
        added to the list, a the-internet grant must still not cover it."""
        from synthetics import countersign
        self.grants(public())
        with mock.patch.object(countersign, "GRANT_HOSTS", countersign.GRANT_HOSTS + ("www." + SITE,)):
            self.page("www." + SITE)
            self.assertAsked(self.ask(name=NAME))

    def test_h2_other_control_on_the_site_asks(self):
        self.grants(public())
        self.page(SITE, name="Elemental Selenium")
        self.assertAsked(self.ask(name="Elemental Selenium"))

    def test_h3_mixed_file_is_valid_and_each_grant_covers_only_its_own_host(self):
        self.grants(fixture(), public())
        self.page(SITE)
        asked = self.ask(name=NAME)
        self.assertEqual(asked["granted"], "the-internet-add")
        self.assertEqual(self.fire(asked["request"])["state"], "done")
        self.fixture_page()
        asked = self.ask(name="Save for later")
        self.assertEqual(asked["granted"], "fixture-local")
        self.assertEqual(self.fire(asked["request"])["state"], "done")
        self.page(SITE, name="Save for later")              # fixture's name on the public site: not covered
        self.assertAsked(self.ask(name="Save for later"))
        self.store.db.execute("DELETE FROM clicks")
        self.fixture_page(NAME)                                # the public site's name on the fixture: not covered
        self.assertAsked(self.ask(name=NAME))

    def test_h4_any_other_host_still_makes_the_whole_file_invalid(self):
        for other in ("www.the-internet.herokuapp.com", "herokuapp.com", "www.example-shop.test",
                      "https://the-internet.herokuapp.com", "THE-INTERNET.HEROKUAPP.COM"):
            with self.subTest(other=other):
                self.grants(fixture(), public(host=other))
                self.fixture_page()
                self.assertAsked(self.ask(name="Save for later"))   # fails closed: the fixture grant is off too
                self.store.db.execute("DELETE FROM clicks")


class PublicCliTests(HostBase):
    def cli(self, *argv, session=False):
        env = _clean_env(**({authority.SESSION_ENV: self.run, authority.HOME_ENV: str(self.home)} if session else {}))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(["--home", str(self.home), *argv])
        return code, out.getvalue(), err.getvalue()

    def source(self, data):
        path = self.home.parent / "grants-in.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def test_h5_owner_sets_a_two_host_file_and_show_lists_both(self):
        code, _, err = self.cli("countersign", "grants", "set", "--file",
                                self.source({"grants": [fixture(), public()]}))
        self.assertEqual(code, 0, err)
        code, out, _ = self.cli("countersign", "grants", "show", session=True)
        shown = json.loads(out)
        self.assertEqual((shown["valid"], [g["host"] for g in shown["grants"]]), (True, ["127.0.0.1", SITE]))

    def test_h5_owner_set_rejects_a_third_host_and_names_the_allowed_ones(self):
        code, _, err = self.cli("countersign", "grants", "set", "--file",
                                self.source({"grants": [public(host="www.example-shop.test")]}))
        self.assertNotEqual(code, 0)
        self.assertIn(SITE, err)
        self.assertFalse((self.home / GRANTS_FILE).exists())
