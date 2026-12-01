"""relay-answer slice 2 (Codex event-61123bed): G5 status.json + Lookout show each relay owed with its age and the
settled links; a refused Reply that is not a late reply (someone other than the recipient, an unknown question)
gets no "already closed" line; the several-managers adapter sends the same line as v1 G2b; G4 the desktop
`feed --reply-to` of a closed question keeps the words as a plain message instead of refusing them.
U1-U4, S1-S3, C1, V1-V3, G1-G5 below; guards say so in their names."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from synthetics import lookout, sharedstatus
from synthetics import telegram_homes as th
from synthetics.store import Store
from synthetics.telegram import TelegramAdapter, TelegramChannelState, UpdateProcessor

NOTICE = "That question was already closed, so your reply went to %s as a normal message."
KEY = b"k" * 40
ROOT = Path(__file__).resolve().parents[1]


def cli(home, *args, stdin=None):
    """The real CLI in a child process (as tests/test_channel_contract.py), outside any session run."""
    env = {k: v for k, v in os.environ.items() if k not in ("SYNTHETICS_SESSION_RUN", "SYNTHETICS_HOME")}
    env["PYTHONPATH"] = str(ROOT)
    return subprocess.run([sys.executable, "-m", "synthetics", "--home", str(home)] + list(args), input=stdin,
                          capture_output=True, text=True, env=env, timeout=120)


def relayed_body(sender, msg_id, question_id, to):
    return ("from: %s\nmessage-id: %s\nquestion-id: %s\nto: %s\nwork-id: -\nsent-at: 2026-11-18T10:00:00Z\n\n---\n\n"
            "Can I get a writable checkout? BODYMARK" % (sender, msg_id, question_id, to))


class LateTargetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "home")
        self.addCleanup(self.store.close)
        self.store.initialize("Codex", "manager")

    def test_u1_late_only_for_closed_question_from_its_recipient(self):
        q = self.store.question_ask("david", "Ship it?", key="q1")
        self.assertIsNone(self.store.late_reply_target(q["id"], "david"))          # still open
        self.store.question_close(q["id"], "not needed")
        self.assertEqual(self.store.late_reply_target(q["id"], "david"), q["message_id"])
        self.assertIsNone(self.store.late_reply_target(q["id"], "rowan"))          # someone else
        self.assertIsNone(self.store.late_reply_target("question-" + "e" * 32, "david"))  # unknown

    def test_u2_answered_question_is_late_for_its_recipient(self):
        q = self.store.question_ask("david", "Second?", key="q2")
        self.store.feed("david", "yes", reply_to=q["id"], external_id="a1")
        self.assertEqual(self.store.late_reply_target(q["id"], "david"), q["message_id"])


class MismatchV1Tests(unittest.TestCase):
    """Codex nit: the v1 fallback also caught a sender mismatch, which got the "already closed" line."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "home")
        self.addCleanup(self.store.close)
        self.store.initialize("Codex", "manager")
        self.state = TelegramChannelState(Path(self.tmp.name) / "telegram.state.json")
        self.state.bot_id, self.state.paired, self.state.bound_user_id, self.state.bound_chat_id = 7, True, 42, 42
        self.proc = UpdateProcessor(self.state, "david")

    def tg(self, update_id, text, reply_to):
        m = dict(message_id=500 + update_id, date=1764600000 + update_id, chat=dict(id=42, type="private"),
                 text=text, reply_to_message=dict(message_id=reply_to), **{"from": dict(id=42, is_bot=False)})
        result = self.proc.process(dict(update_id=update_id, message=m), self.store)
        return result, self.store._get("events", result["event_id"])

    def test_s1_reply_to_open_question_for_someone_else_gets_no_line(self):
        q = self.store.question_ask("rowan", "Rowan, ok?", key="qr")
        self.state.add_question_mapping(301, q["id"])
        result, event = self.tg(1, "david says hi", 301)
        self.assertNotIn("late_question", result)
        self.assertIsNone(event["reply_to"])
        self.assertEqual(event["in_reply_to"], q["message_id"])                     # context still kept
        self.assertEqual(self.store._get("questions", q["id"])["status"], "open")

    def test_s2_reply_to_closed_question_for_someone_else_gets_no_line(self):
        q = self.store.question_ask("rowan", "Rowan, ok?", key="qr2")
        self.store.question_close(q["id"], "not needed")
        self.state.add_question_mapping(302, q["id"])
        result, event = self.tg(2, "late, but not mine", 302)
        self.assertNotIn("late_question", result)
        self.assertEqual(event["in_reply_to"], q["message_id"])

    def test_s3_unknown_question_gets_no_line_but_keeps_its_id(self):
        self.state.add_question_mapping(303, "question-" + "e" * 32)
        result, event = self.tg(3, "late", 303)
        self.assertNotIn("late_question", result)
        self.assertEqual(event["in_reply_to"], "question-" + "e" * 32)

    def test_s4_guard_closed_question_from_recipient_still_late(self):
        q = self.store.question_ask("david", "Ship it?", key="qd")
        self.store.question_close(q["id"], "not needed")
        self.state.add_question_mapping(304, q["id"])
        result, event = self.tg(4, "yes", 304)
        self.assertEqual(result["late_question"], q["id"])
        self.assertEqual(event["in_reply_to"], q["message_id"])


class MismatchV1LoopTests(unittest.TestCase):
    def test_s5_adapter_loop_sends_no_line_for_mismatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "employee"
            with Store(home) as store:
                identity = store.initialize("Aster", "Colleague")
                other = store.question_ask("rowan", "For Rowan?", key="q1", thread="conversation")
            state_path = home / "telegram.json"
            state = TelegramChannelState(state_path)
            state.employee_id = identity["id"]
            state.bot_id, state.bot_username = 123, "test_bot"
            state.paired, state.bound_user_id, state.bound_chat_id = True, 42, 42
            state.outbox_baseline_at = "2999-01-01T00:00:00.000000Z"
            state.add_question_mapping(201, other["id"])
            state.save()
            config = root / "config.json"
            config.write_text(json.dumps(dict(token_file=str(root / "unused-token"), employee_home=str(home),
                                              state_file=str(state_path), colleague_id="david",
                                              local_thread="conversation")))
            sent = []
            batches = [[dict(update_id=11, message=dict(
                message_id=711, date=1764600011, chat=dict(id=42, type="private"), text="hi",
                reply_to_message=dict(message_id=201), **{"from": dict(id=42, is_bot=False)}))]]

            class Provider:
                def get_me(self):
                    return dict(id=123, username="test_bot", is_bot=True)

                def get_webhook_info(self):
                    return dict(url="")

                def get_updates(self, offset=None, timeout=30):
                    if not batches:
                        raise KeyboardInterrupt()
                    return batches.pop(0)

                def send_message(self, chat_id, text, **kwargs):
                    sent.append(text)
                    return dict(message_id=900 + len(sent))

                def send_chat_action(self, *a, **kw):
                    return True

            adapter = TelegramAdapter(str(config))
            with patch.object(adapter, "_make_client", return_value=Provider()):
                try:
                    adapter.run()
                except KeyboardInterrupt:
                    pass
            self.assertEqual([t for t in sent if "already closed" in t], [])
            self.assertEqual(json.loads(state_path.read_text()).get("update_cursor"), 11)


class ContractLateTests(unittest.TestCase):
    """C1: channel inbound says late_reply only for a closed question answered by its recipient."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home = root / "home"
        with Store(self.home) as store:
            store.initialize("Codex", "manager")
            store.channel_register("telegram", Store.credential_hash(KEY), ["telegram:"], "test", routes=["david"])
            self.closed = store.question_ask("david", "Closed?", key="c")
            store.question_close(self.closed["id"], "not needed")
            self.other = store.question_ask("rowan", "Rowan's?", key="o")
        self.keyfile = root / "k.key"
        self.keyfile.write_bytes(KEY)
        os.chmod(self.keyfile, 0o600)

    def inbound(self, n, sender, qid):
        line = dict(v=1, external_id="tg:1:%d" % n, sender=sender, body="words", source="telegram:1",
                    question_id=qid)
        out = cli(self.home, "channel", "inbound", "--key-file", str(self.keyfile), stdin=json.dumps(line) + "\n")
        return json.loads(out.stdout.splitlines()[-1])

    def test_c1_error_late_reply_only_when_late(self):
        row = self.inbound(1, "david", self.closed["id"])
        self.assertEqual((row["result"], row["error"]["code"], row["error"].get("late_reply")),
                         ("rejected", "invalid_state", True))
        row = self.inbound(2, "david", self.other["id"])                         # open, someone else's
        self.assertEqual(row["error"]["code"], "invalid_state")
        self.assertNotIn("late_reply", row["error"])
        row = self.inbound(3, "rowan", self.closed["id"])                        # closed, not the recipient
        self.assertNotIn("late_reply", row["error"])
        row = self.inbound(4, "david", "question-" + "e" * 32)                   # unknown
        self.assertEqual(row["result"], "rejected")
        self.assertNotIn("late_reply", row["error"])


class FakeClient:
    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)
        return {"message_id": 1000 + len(self.sent)}

    def send_chat_action(self, chat_id, action="typing"):
        return True

    def edit_message_text(self, *a, **kw):
        return True

    def get_me(self):
        return {"id": 99, "username": "testbot"}

    def get_webhook_info(self):
        return {}


def tgmsg(update_id, text, reply_to=None):
    m = {"message_id": 5000 + update_id, "date": 1763650000, "text": text,
         "chat": {"id": 42, "type": "private"}, "from": {"id": 42, "is_bot": False}}
    if reply_to is not None:
        m["reply_to_message"] = {"message_id": reply_to}
    return {"update_id": update_id, "message": m}


class HomesLateTests(unittest.TestCase):
    """V1-V3: the several-managers adapter (v2) sends v1's G2b line once, after the cursor moved."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.stores, ids = {}, {}
        for key, name in (("synthetics", "Codex"), ("noteling", "Quill")):
            store = Store(root / key)
            store.initialize(name, "manager")
            store.channel_register("telegram", Store.credential_hash(KEY), ["telegram:"], "test", routes=["david"])
            self.stores[key], ids[key] = store, store.identity()["id"]
        keyfile = root / "telegram.key"
        keyfile.write_bytes(KEY)
        os.chmod(keyfile, 0o600)
        (root / "token").write_text("t")
        self.root = root
        self.config = dict(version=2, token_file="token", credential_file="telegram.key", state_file="state.json",
                           lock_file="tg.lock", homes=[
                               dict(key="synthetics", home="synthetics", employee_id=ids["synthetics"],
                                    colleague_id="david", label="🟦 Codex · Synthetics", button="Synthetics · Codex",
                                    thread="codex:1", primary=True),
                               dict(key="noteling", home="noteling", employee_id=ids["noteling"],
                                    colleague_id="david", label="🟨 Quill · Noteling", button="Noteling · Quill",
                                    thread=None)])

    def tearDown(self):
        for store in self.stores.values():
            store.close()
        self.tmp.cleanup()

    def adapter(self, updates):
        path = self.root / "telegram.json"
        path.write_text(json.dumps(self.config))
        self.client = FakeClient()
        batches = [list(updates)]
        cursors = []
        state_file = self.root / "state.json"
        client = self.client

        def get_updates(offset=None, timeout=None, allowed_updates=None):
            return batches.pop(0) if batches else []

        def send_message(chat_id, text, **kwargs):
            if "already closed" in text:
                cursors.append(json.loads(state_file.read_text()).get("update_cursor"))
            return FakeClient.send_message(client, chat_id, text, **kwargs)

        client.get_updates, client.send_message = get_updates, send_message
        a = th.HomesAdapter(str(path), client=client)
        a.state.bot_id, a.state.bot_username = 99, "testbot"
        a.state.paired, a.state.bound_user_id, a.state.bound_chat_id = True, 42, 42
        a.state.save()
        a.start()
        home = a.homes[0]
        a.d["selection"] = dict(key=home["key"], employee_id=home["employee_id"], at="2026-11-20T00:00:00Z",
                                by_update=0, via="keyboard")
        a.state.save()
        self.cursors = cursors
        return a

    def late_lines(self):
        return [t for t in self.client.sent if "already closed" in t]

    def test_v1_reply_to_closed_question_gets_one_line_after_cursor(self):
        a = self.adapter([])
        q = self.stores["noteling"].question_ask("david", "quill asks?", key="q")
        a.process_outbox()
        tg_mid = int(next(k for k, v in a.route_map.items() if v.get("question") == q["id"]))
        self.stores["noteling"].question_close(q["id"], "not needed")
        self.client.get_updates = lambda offset=None, timeout=None, allowed_updates=None: [
            tgmsg(1, "yes", reply_to=tg_mid)] if offset in (None, 1) and not self.cursors else []
        a.poll_once()
        a.poll_once()
        self.assertEqual(self.late_lines(), [th.ROUTER + "\n" + NOTICE % "Quill"])
        self.assertEqual(self.cursors, [1])
        events = [json.loads(r["data"]) for r in self.stores["noteling"].db.execute("SELECT data FROM events")]
        self.assertEqual(len(events), 1)
        self.assertIsNone(events[0].get("reply_to"))

    def test_v2_answer_plain_and_mismatch_get_no_line(self):
        a = self.adapter([])
        q = self.stores["synthetics"].question_ask("david", "codex asks?", key="q")
        other = self.stores["synthetics"].question_ask("rowan", "for rowan?", key="o")
        a.process_outbox()
        mids = {v.get("question"): int(k) for k, v in a.route_map.items() if v.get("question")}
        # A question to someone else is never routed to Telegram; map one by hand, as a stale or wrong entry would.
        a.route_map["7777"] = dict(home="synthetics", employee_id=a.homes[0]["employee_id"],
                                   message=other["message_id"], question=other["id"], kind="out")
        mids[other["id"]] = 7777
        updates = [tgmsg(1, "answer", reply_to=mids[q["id"]]), tgmsg(2, "plain"),
                   tgmsg(3, "not mine", reply_to=mids[other["id"]])]
        self.client.get_updates = lambda offset=None, timeout=None, allowed_updates=None: (
            updates if offset is None else [])
        a.poll_once()
        self.assertEqual(self.late_lines(), [])
        self.assertEqual(a.state.update_cursor, 3)

    def test_v3_older_synthetics_without_late_reply_gets_no_line(self):
        a = self.adapter([])
        q = self.stores["noteling"].question_ask("david", "quill asks?", key="q")
        a.process_outbox()
        tg_mid = int(next(k for k, v in a.route_map.items() if v.get("question") == q["id"]))
        self.stores["noteling"].question_close(q["id"], "not needed")
        real = a._inbound

        def old_inbound(home, line):
            row = real(home, line)
            if isinstance(row.get("error"), dict):
                row["error"].pop("late_reply", None)
            return row

        a._inbound = old_inbound
        r = a.process_update(tgmsg(1, "yes", reply_to=tg_mid))
        self.assertTrue(r["processed"])
        self.assertNotIn("late_question", r)


class RelayViewTests(unittest.TestCase):
    """G5: status.json relays and the Lookout lines."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.mgr = Store(self.root / "manager")
        self.addCleanup(self.mgr.close)
        self.mgr.initialize("Codex", "manager")
        self.rowan = Store(self.root / "rowan")
        self.addCleanup(self.rowan.close)
        self.rowan.initialize("Rowan", "maintainer")
        self.rowan_id = self.rowan.identity()["id"]
        key = "k" * 64
        self.mgr.channel_register("fieldpost", Store.credential_hash(key), ["fieldpost"], "test",
                                  routes=[self.rowan_id])
        self.rq = self.rowan.question_ask("codex-manager", "Writable checkout?", key="rq")
        self.rq2 = self.rowan.question_ask("codex-manager", "Second disk?", key="rq2")
        for n, q in enumerate((self.rq, self.rq2)):
            self.mgr.feed(self.rowan_id, relayed_body(self.rowan_id, q["message_id"], q["id"], "codex-manager"),
                          source="fieldpost", external_id="m%d" % n, credential=key)
        self.dq = self.mgr.question_ask("david", "Rowan asks two things; OK?", key="dq",
                                        relays=[self.rq["id"], self.rq2["id"]])
        self.mgr.feed("david", "Yes to both. ANSWERMARK", reply_to=self.dq["id"], external_id="d1")

    def status(self):
        self.assertTrue(sharedstatus.write(self.mgr, paused=None))
        return sharedstatus.read(self.root / "manager")

    def backdate(self, hours):
        q = self.mgr._get("questions", self.dq["id"])
        q["answered_at"] = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self.mgr.db.execute("UPDATE questions SET data=? WHERE id=?", (json.dumps(q), q["id"]))
        self.mgr.db.commit()

    def test_g1_status_lists_owed_then_settled_ids_and_times_only(self):
        self.mgr.question_relays(self.dq["id"], settle=[self.rq["id"]], reason="SETTLEMARK told Rowan directly")
        status = self.status()
        rows = status["relays"]
        self.assertEqual([(r["question_id"], r["state"]) for r in rows],
                         [(self.rq2["id"], "owed"), (self.rq["id"], "settled")])
        self.assertEqual(set(rows[0]), set(sharedstatus.RELAY_KEYS))
        self.assertEqual(rows[0]["via"], self.dq["id"])
        self.assertIsNone(rows[0]["settled_at"])
        self.assertTrue(rows[1]["settled_at"])
        text = json.dumps(status)
        for mark in ("SETTLEMARK", "BODYMARK", "ANSWERMARK"):
            self.assertNotIn(mark, text)

    def test_g2_lookout_shows_owed_with_age_and_settled(self):
        self.mgr.question_relays(self.dq["id"], settle=[self.rq["id"]], reason="told directly")
        self.status()
        html = lookout.team_page(self.root, agents={})
        self.assertIn("id='relays'", html)
        self.assertIn("owes", html)
        self.assertIn(self.rq2["id"], html)
        self.assertIn("settled", html)
        self.assertIn(self.rq["id"], html)
        self.assertNotIn("told directly", html)

    def test_g3_problems_line_only_after_four_hours(self):
        self.status()
        self.assertNotIn("relayed answer", lookout.overview_page(self.root, agents={}))
        self.backdate(37)
        self.status()
        html = lookout.overview_page(self.root, agents={})
        self.assertIn("Codex owes 2 relayed answers for over 4 h (oldest 1d 13h).", html)
        self.assertIn("#relays", html)

    def test_g4_settled_only_gives_no_problems_line(self):
        self.backdate(37)
        self.mgr.question_relays(self.dq["id"], settle=[self.rq["id"], self.rq2["id"]], reason="closed")
        self.status()
        self.assertNotIn("relayed answer", lookout.overview_page(self.root, agents={}))
        self.assertIn("id='relays'", lookout.team_page(self.root, agents={}))

    def test_g5_guard_old_status_without_relays_renders(self):
        self.backdate(37)
        value = self.status()
        value.pop("relays", None)
        sharedstatus.path(self.root / "manager").write_text(json.dumps(value))
        self.assertNotIn("id='relays'", lookout.team_page(self.root, agents={}))
        self.assertNotIn("relayed answer", lookout.overview_page(self.root, agents={}))


class DesktopFeedTests(unittest.TestCase):
    """G4: `feed --reply-to` of a question that has since closed, from its recipient, is kept as a plain message."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        with Store(self.home) as store:
            store.initialize("Codex", "manager")
            self.q = store.question_ask("david", "Ship it?", key="q")
            store.question_close(self.q["id"], "not needed")
            self.open = store.question_ask("david", "Still open?", key="o")
            self.other = store.question_ask("rowan", "Rowan's?", key="r")
            store.question_close(self.other["id"], "not needed")

    def feed(self, *args):
        out = cli(self.home, "feed", *args)
        return out.returncode, out.stdout

    def events(self):
        with Store(self.home) as store:
            return store._all("events")

    def test_g4a_closed_question_kept_as_plain_message(self):
        rc, out = self.feed("late yes", "--from", "david", "--reply-to", self.q["id"], "--external-id", "x1")
        self.assertEqual(rc, 0)
        shown = json.loads(out)
        self.assertEqual(shown["late_reply"]["question_id"], self.q["id"])
        self.assertEqual(shown["late_reply"]["in_reply_to"], self.q["message_id"])
        (event,) = self.events()
        self.assertIsNone(event["reply_to"])
        self.assertEqual(event["in_reply_to"], self.q["message_id"])
        rc, out = self.feed("late yes", "--from", "david", "--reply-to", self.q["id"], "--external-id", "x1")
        self.assertEqual(len(self.events()), 1)                                    # redelivery: same event

    def test_g4b_explicit_in_reply_to_kept(self):
        self.feed("late", "--from", "david", "--reply-to", self.q["id"], "--in-reply-to", "message-abc",
                  "--external-id", "x2")
        (event,) = self.events()
        self.assertEqual(event["in_reply_to"], "message-abc")

    def test_g4c_other_sender_still_refused_and_nothing_stored(self):
        rc, _ = self.feed("not mine", "--from", "david", "--reply-to", self.other["id"], "--external-id", "x3")
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.events(), [])

    def test_g4d_guard_open_question_answered_as_before(self):
        rc, out = self.feed("yes", "--from", "david", "--reply-to", self.open["id"], "--external-id", "x4")
        shown = json.loads(out)
        self.assertNotIn("late_reply", shown)
        self.assertEqual(shown["reply_to"], self.open["id"])
        with Store(self.home) as store:
            self.assertEqual(store._get("questions", self.open["id"])["status"], "answered")


if __name__ == "__main__":
    unittest.main()
