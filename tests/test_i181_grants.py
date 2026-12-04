"""#181 s3 Countersign standing grants (ruling e): an owner-written countersign.json approves a matching loopback
fixture click at ask time, with no question and no message, and counts it down. Anything outside a grant asks as
before. Temp homes only; the click is driven through tests/test_click.py's fake Noteling reader."""

import contextlib
import io
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from unittest import mock

from synthetics import authority, click
from synthetics.cli import main
from tests.test_click import ClickBase, prepared

GRANTS_FILE = "countersign.json"   # literal: the tests fail on behaviour, not on a missing name
LOCAL = "http://127.0.0.1:8765/fixture/cart?item=7"


def _until(hours=2):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def grant(**changes):
    entry = {"id": "fixture-local", "kind": "click", "host": "127.0.0.1", "names": ["Add to cart"],
             "until": _until(), "max_uses": 3}
    entry.update(changes)
    return entry


def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
    env.update(extra)
    return env


class GrantBase(ClickBase):
    def setUp(self):
        super().setUp()
        self.local()

    def local(self, address=LOCAL):
        self.fake.prepare = prepared(host=address, page={"site": address, "sheetOpen": False, "elements": 9})

    def grants(self, *entries, raw=None):
        path = self.home / GRANTS_FILE
        path.write_text(raw if raw is not None else json.dumps({"grants": list(entries)}), encoding="utf-8")

    def approval(self, request):
        return self.store._get("approvals", self.record(request)["approval_id"])

    def kinds(self, kind):
        rows = self.store.db.execute("SELECT data FROM events ORDER BY rowid").fetchall()
        return [e for e in (json.loads(r["data"]) for r in rows) if e.get("kind") == kind]

    def outbox(self):
        return self.store.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    def assertAsked(self, asked):
        """Outside every grant: the ordinary question path (s1)."""
        self.assertEqual(asked["state"], "asked")
        self.assertIsNotNone(asked["question_id"])
        self.assertIsNone(asked.get("granted"))
        self.assertEqual(self.approval(asked["request"])["state"], "asked")


class GrantedTests(GrantBase):
    def test_g1_matching_grant_approves_at_ask_with_no_question_message_or_event(self):
        self.grants(grant())
        work = self.server.call("work_put", {"title": "fixture run", "status": "ready", "key": "w-fixture"})
        outbox = self.outbox()
        asked = self.ask(work_id=work["id"])
        self.assertEqual((asked["state"], asked["question_id"], asked["granted"]), ("asked", None, "fixture-local"))
        self.assertEqual(self.questions(), [])
        self.assertEqual(self.outbox(), outbox)
        approval = self.approval(asked["request"])
        self.assertEqual((approval["state"], approval["decided_by_event"], approval["question_id"]),
                         ("approved", "grant:fixture-local", None))
        self.assertEqual(approval["granted"], "fixture-local")
        self.assertEqual(approval["action"], 'press the control "Add to cart" on 127.0.0.1')
        self.assertIsNotNone(approval["use_by"])
        self.assertEqual(self.kinds("countersign"), [])          # granted at ask: the asker already knows
        self.assertEqual(self.store._get("works", work["id"])["status"], "ready")
        done = self.fire(asked["request"])
        self.assertEqual((done["state"], done["pressed"]), ("done", True))
        self.assertEqual(self.approval(asked["request"])["state"], "used")
        audit = [r["action"] for r in self.store.audit_list() if r.get("action", "").startswith("approval.")]
        self.assertIn("approval.granted", audit)

    def test_g2_max_uses_counts_down_then_asks(self):
        self.grants(grant(max_uses=2))
        for _ in range(2):
            asked = self.ask()
            self.assertEqual(asked["granted"], "fixture-local")
            self.assertEqual(self.fire(asked["request"])["state"], "done")
        third = self.ask()
        self.assertAsked(third)

    def test_g2_unused_grant_approval_still_counts_and_lapses(self):
        self.grants(grant(max_uses=1))
        asked = self.ask()
        approval = self.approval(asked["request"])
        approval["use_by"] = (click._now() - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self.store.db.execute("UPDATE approvals SET data=? WHERE id=?", (json.dumps(approval), approval["id"]))
        self.store.due_events(click._now())
        self.assertEqual(self.approval(asked["request"])["state"], "lapsed")
        self.assertEqual(self.fire(asked["request"])["state"], "expired")
        self.assertAsked(self.ask())                            # the one use was spent on the lapsed approval

    def test_g3_args_still_bound_at_the_act(self):
        self.grants(grant())
        asked = self.ask()
        record = self.record(asked["request"])
        record["hit_token"] = "c" * 64
        self.store.db.execute("UPDATE clicks SET data=? WHERE id=?", (json.dumps(record), record["id"]))
        refused = self.fire(asked["request"])
        self.assertEqual((refused["state"], refused["reason"]), ("refused", "args_changed"))
        self.assertEqual(self.fake.fires(), [])

    def test_g4_localhost_and_ipv6_loopback(self):
        self.grants(grant(id="lh", host="localhost"), grant(id="v6", host="[::1]"))
        self.local("http://localhost:3000/cart")
        asked = self.ask()
        self.assertEqual(asked["granted"], "lh")
        self.assertEqual(self.fire(asked["request"])["state"], "done")
        self.local("http://[::1]:3000/cart")
        self.assertEqual(self.ask()["granted"], "v6")

    def test_g4_name_match_is_normalized(self):
        self.grants(grant(names=["add  to CART"]))
        self.assertEqual(self.ask()["granted"], "fixture-local")


class OutsideTests(GrantBase):
    def test_g5_no_file_asks(self):
        self.assertAsked(self.ask())

    def test_g5_other_name_host_kind_or_past_until_asks(self):
        self.grants(grant(names=["Remove"]), grant(id="h", host="localhost"), grant(id="old", until=_until(-1)))
        self.assertAsked(self.ask())

    def test_g5_non_loopback_host_never_granted(self):
        self.local("https://www.example-shop.test/cart")
        self.grants(grant(host="www.example-shop.test"))
        self.assertAsked(self.ask())

    def test_g5_loopback_grant_does_not_cover_a_non_loopback_page(self):
        self.local("https://127.0.0.1.example-shop.test/cart")
        self.grants(grant())
        self.assertAsked(self.ask())

    def test_g5_invalid_file_fails_closed(self):
        for raw in ("not json", "[]", json.dumps({"grants": [grant(max_uses=0)]}), json.dumps({"grants": [grant(max_uses=101)]}),
                    json.dumps({"grants": [grant(max_uses=True)]}),
                    json.dumps({"grants": [grant(kind="purchase")]}),
                    json.dumps({"grants": [grant(until="2026-12-04T10:00:00")]}),      # no timezone
                    json.dumps({"grants": [grant(until=_until(24 * 8))]}),             # past the 7-day cap
                    json.dumps({"grants": [grant(), grant()]}),                         # duplicate id
                    json.dumps({"grants": [grant(names=[])]}),
                    json.dumps({"grants": [grant(extra=1)]})):
            with self.subTest(raw=raw[:60]):
                self.grants(raw=raw)
                asked = self.ask()
                self.assertAsked(asked)
                self.store.db.execute("DELETE FROM clicks")

    def test_g6_deny_words_and_guard_refuse_first(self):
        self.grants(grant(names=["Place order", "Add to cart"]))
        refused = self.ask(name="Place order")
        self.assertEqual((refused["state"], refused["reason"]), ("refused", "denied_word"))
        self.fake.prepare = prepared(host=LOCAL, guard="confirm", page={"site": LOCAL, "sheetOpen": False})
        refused = self.ask()
        self.assertEqual((refused["state"], refused["reason"]), ("refused", "guard"))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 0)

    def test_g6_no_default_human_refuses_even_with_a_grant(self):
        from synthetics.capture import write_humans
        write_humans(self.home, {"senders": ["david"], "channel_prefixes": ["telegram:"]})
        self.grants(grant())
        refused = self.ask()
        self.assertEqual((refused["state"], refused["reason"]), ("refused", "no_human"))

    def test_g7_one_open_request_still_holds(self):
        self.grants(grant())
        first = self.ask()
        second = self.ask()
        self.assertEqual((second["state"], second["reason"]), ("refused", "request_open"))
        self.assertEqual(self.fire(first["request"])["state"], "done")

    def test_g7_request_opened_during_the_ask_refuses_the_grant(self):
        # Force the race the in-transaction re-check guards: another request opens after the first
        # request_open check but before the grant is taken. The grant must not approve a second request.
        from synthetics.store import timestamp
        self.grants(grant())
        real = click.countersign.grant_for

        def racing(store, *args):
            click._save(store, {"id": "click-racer", "state": "asked", "asked_at": timestamp()}, "click.asked")
            return real(store, *args)

        with mock.patch.object(click.countersign, "grant_for", racing):
            refused = self.ask()
        self.assertEqual((refused["state"], refused["reason"]), ("refused", "request_open"))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 0)
        self.assertEqual(self.outbox(), 0)


class CliTests(GrantBase):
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

    def test_g8_session_cannot_set_or_clear(self):
        code, _, err = self.cli("countersign", "grants", "set", "--file", self.source({"grants": [grant()]}),
                                session=True)
        self.assertNotEqual(code, 0)
        self.assertIn("owner_only", err)
        self.assertFalse((self.home / GRANTS_FILE).exists())
        self.grants(grant())
        code, _, err = self.cli("countersign", "grants", "clear", session=True)
        self.assertNotEqual(code, 0)
        self.assertIn("owner_only", err)
        self.assertTrue((self.home / GRANTS_FILE).exists())
        self.assertIn("countersign grants set", authority.OWNER_ONLY)

    def test_g8_owner_sets_0600_shows_and_clears(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        code, out, err = self.cli("countersign", "grants", "set", "--file", self.source({"grants": [grant()]}))
        self.assertEqual(code, 0, err)
        path = self.home / GRANTS_FILE
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text())["grants"][0]["id"], "fixture-local")
        code, out, _ = self.cli("countersign", "grants", "show", session=True)
        self.assertEqual(code, 0)
        shown = json.loads(out)
        self.assertEqual((shown["valid"], shown["grants"][0]["id"], shown["grants"][0]["used"]),
                         (True, "fixture-local", 0))
        self.assertEqual(self.ask()["granted"], "fixture-local")
        code, out, _ = self.cli("countersign", "grants", "show")
        self.assertEqual(json.loads(out)["grants"][0]["used"], 1)
        code, _, err = self.cli("countersign", "grants", "clear")
        self.assertEqual(code, 0, err)
        self.assertFalse(path.exists())

    def test_g8_owner_set_rejects_invalid(self):
        code, _, err = self.cli("countersign", "grants", "set", "--file",
                                self.source({"grants": [grant(host="www.example-shop.test")]}))
        self.assertNotEqual(code, 0)
        self.assertIn("loopback", err)
        self.assertFalse((self.home / GRANTS_FILE).exists())

    def test_g8_show_reports_an_invalid_file(self):
        self.grants(raw="not json")
        code, out, _ = self.cli("countersign", "grants", "show")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["valid"], False)
