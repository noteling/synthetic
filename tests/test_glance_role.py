"""Glance/click --role: kind words map to the AX role Noteling compares (Noteling matches the AX role only).

The fakes are faithful (tests/noteling_roles.py): a raw kind word such as "button" finds nothing, as on a real
Noteling 0.10.5-0.10.14.
"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import click, glance
from synthetics.mcp import Server
from synthetics.store import Store
from tests import noteling_roles
from tests import test_click as tc

HIT = {"role": "AXButton", "kind": "button", "label": "Add to cart", "visible": True, "enabled": True,
       "frame": [1, 2, 3, 4]}


def page_report(hit=HIT):
    return {"ok": True, "exit": 0, "page": {"site": "https://shop.test/", "elements": 2},
            "find": {"match": "exact", "count": 1, "unique": True, "hits": [dict(hit)]}}


class Fake:
    def __init__(self, report):
        self.report, self.calls = report, []

    def __call__(self, args):
        self.calls.append(list(args))
        return noteling_roles.answer(args, self.report)


def role_of(args):
    return args[args.index("--role") + 1] if "--role" in args else None


class GlanceRoleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Rowan", "maintainer")
        self.run = self.store.run_begin()["id"]
        self.bound = Store(self.home, run_id=self.run)
        self.addCleanup(self.bound.close)
        self.server = Server(self.bound, run_id=self.run)
        (self.home / glance.OPT_IN).write_text(json.dumps({"enabled": True}), encoding="utf-8")
        self.addCleanup(setattr, glance, "reader", None)

    def glance(self, role, hit=HIT):
        glance.reader = Fake(page_report(hit))
        return self.server.call("screen_glance", {"find": hit["label"], "role": role}), glance.reader

    def test_t1_kind_word_is_sent_as_the_ax_role_and_stored_as_asked(self):
        result, fake = self.glance("button")
        self.assertEqual(role_of(fake.calls[0]), "AXButton")
        self.assertEqual((result["status"], result["find"]["match"]), ("ok", "exact"))
        self.assertEqual(glance.recent(self.store)[0]["find"]["role"], "button")

    def test_t2_ax_role_passes_unchanged(self):
        result, fake = self.glance("AXButton")
        self.assertEqual(role_of(fake.calls[0]), "AXButton")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(glance.recent(self.store)[0]["find"]["role"], "AXButton")

    def test_t3_unknown_words_and_other_ax_roles_are_refused_before_any_launch(self):
        glance.reader = Fake(page_report())
        for role in ("push", "AXGroup", "AXWebArea", "axbutton", "AXbutton", "push button", "buttons", ""):
            with self.subTest(role=role):
                with self.assertRaisesRegex(ValueError, "role must be one of: button, link, text field"):
                    self.server.call("screen_glance", {"find": "Add to cart", "role": role})
        self.assertEqual(glance.reader.calls, [])
        self.assertEqual(glance.recent(self.store), [])

    def test_t4_multi_word_kinds_map(self):
        for role, ax in (("text field", "AXTextField"), ("pop-up button", "AXPopUpButton"),
                         ("Text  Field", "AXTextField"), (" combo box ", "AXComboBox"), ("text", "AXStaticText")):
            with self.subTest(role=role):
                self.assertEqual(role_of(glance.arguments(find="x", role=role)), ax)

    def test_t5_case_is_folded_for_kind_words_and_stored_as_asked(self):
        result, fake = self.glance("Button")
        self.assertEqual(role_of(fake.calls[0]), "AXButton")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(glance.recent(self.store)[0]["find"]["role"], "Button")

    def test_t10_the_map_is_noteling_s_table_and_click_uses_it(self):
        self.assertEqual(glance.AX_KINDS, noteling_roles.KINDS)
        self.assertEqual(set(glance.ROLE_WORDS), set(noteling_roles.KINDS.values()) - set(noteling_roles.SUBROLE_KINDS))
        self.assertEqual(len(glance.ROLE_WORDS), 15)
        for word, ax in glance.ROLE_WORDS.items():
            self.assertEqual(noteling_roles.KINDS[ax], word)
        with mock.patch.object(glance, "ax_role", return_value="AXLink"):
            self.assertEqual(role_of(click.prepare_arguments("A", "button", None, "t")), "AXLink")
        for name in ("screen_glance",):
            self.assertIn("text field", glance.TOOLS[0]["inputSchema"]["properties"]["role"]["description"])
        self.assertIn("text field", click.TOOLS[0]["inputSchema"]["properties"]["role"]["description"])

    def test_t11_subrole_kinds_are_refused_with_a_pointer(self):
        glance.reader = Fake(page_report())
        for role in ("tab", "switch", "search field", "Password  Field"):
            with self.subTest(role=role):
                with self.assertRaisesRegex(ValueError, "can't narrow find to a .*leave role out"):
                    self.server.call("screen_glance", {"find": "Add to cart", "role": role})
        self.assertEqual(glance.reader.calls, [])
        self.assertEqual(glance.recent(self.store), [])
        for ax in ("AXTab", "AXSearchField"):                 # still accepted as exact AX roles
            self.assertEqual(role_of(glance.arguments(find="x", role=ax)), ax)

    def test_the_fake_is_faithful(self):
        # A raw kind word finds nothing on Noteling: this is what the tests above rely on.
        raw = noteling_roles.answer(["--find", "Add to cart", "--role", "button", "--json"], page_report())
        self.assertEqual((raw["exit"], raw["find"]["match"], raw["find"]["count"]), (1, "none", 0))
        ax = noteling_roles.answer(["--find", "Add to cart", "--role", "AXButton", "--json"], page_report())
        self.assertEqual(ax["exit"], 0)


class ClickRoleTest(tc.ClickBase):
    def clicks(self):
        return [json.loads(r["data"]) for r in self.store.db.execute("SELECT data FROM clicks").fetchall()]

    def test_t6_click_request_with_a_kind_word_asks_and_stores_it(self):
        asked = self.ask(role="button")
        self.assertEqual(asked["state"], "asked")
        self.assertEqual(role_of(self.fake.calls[0]), "AXButton")
        self.assertEqual(self.record(asked["request"])["role"], "button")
        body = self.store._get("questions", asked["question_id"])["body"]
        self.assertIn('press the button "Add to cart"', body)

    def test_t7_fire_sends_the_ax_role(self):
        asked = self.ask(role="button")
        self.answer(asked["question_id"])
        done = self.fire(asked["request"])
        self.assertEqual(done["state"], "done")
        self.assertEqual(role_of(self.fake.fires()[0]), "AXButton")

    def test_t8_unknown_word_is_refused_before_noteling_and_records_nothing(self):
        for role in ("push", "AXGroup", "switch"):
            with self.subTest(role=role):
                with self.assertRaises(ValueError):
                    self.ask(role=role)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.clicks(), [])

    def test_t9_the_human_reads_the_kind_word_never_ax(self):
        for role, word, hit_role in (("AXButton", "button", "AXButton"), ("AXTab", "tab", "AXTab"),
                                     ("AXSearchField", "search field", "AXSearchField")):
            with self.subTest(role=role):
                hit = dict(tc.HIT, role=hit_role)
                self.fake.prepare = tc.prepared(find={"match": "exact", "count": 1, "unique": True, "hits": [hit]})
                asked = self.ask(role=role)
                self.assertEqual(asked["state"], "asked")
                body = self.store._get("questions", asked["question_id"])["body"]
                self.assertIn('press the %s "Add to cart"' % word, body)
                self.assertNotIn("AX", body)
                self.assertEqual(self.record(asked["request"])["role"], role)
                self.store.db.execute("DELETE FROM clicks")       # one open request per home

    def test_a1_a_stored_role_no_longer_accepted_is_refused_at_fire(self):
        asked = self.ask(role="button")
        record = self.record(asked["request"])
        record["role"] = "push"                                 # e.g. asked before the role map
        self.store.db.execute("UPDATE clicks SET data=? WHERE id=?", (json.dumps(record), asked["request"]))
        self.answer(asked["question_id"])
        out = self.fire(asked["request"])
        self.assertEqual((out["state"], out["reason"]), ("failed", "bad_role"))
        self.assertIn("leave role out", out["explanation"])
        self.assertEqual(self.fake.fires(), [])
        self.assertEqual(self.record(asked["request"])["state"], "failed")


if __name__ == "__main__":
    unittest.main()
