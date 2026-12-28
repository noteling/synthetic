import json
import tempfile
import unittest
from pathlib import Path

from synthetics import capture, channel
from synthetics.store import ChannelError, Store


class History(unittest.TestCase):
    def test_timeline_ties_across_connectors(self):
        from unittest.mock import patch
        with patch("synthetics.store.timestamp", return_value="2026-12-01T00:00:00.000000Z"):
            self.incoming("one")
            self.incoming("two", name="mail")
            self.incoming("private", direct_chat=False)
            self.incoming("three")
        history = self.history()
        rows = {row["id"]: row for group in history["messages"].values() for row in group}
        self.assertEqual([rows[mid]["text"] for mid in history.get("timeline", [])],
                         ["three", "two", "one"])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Store(Path(tmp.name) / "home")
        self.addCleanup(self.s.close)
        self.s.initialize("Fern", "maintainer")
        self.keys = {"desk": b"d"*64, "mail": b"m"*64}
        for name, key in self.keys.items():
            self.s.channel_register(name, Store.credential_hash(key), ["chat:"], "test")
        capture.write_humans(self.s.home, dict(default_human="human", senders=["human"]))
        self.policy = dict(employee=self.s.identity()["id"], human="human", reader="desk",
                           connectors={"desk": "Desk", "mail": "Mail"})
        self.path = self.s.home / "desk-chat.json"
        self.enable()

    def enable(self, **changes):
        self.path.write_text(json.dumps(dict(self.policy, **changes)))

    def history(self, key="desk", human="human"):
        return channel.chat_history(self.s, self.keys[key], human)

    def incoming(self, body, name="desk", **changes):
        return self.s.feed(**dict(dict(sender="human", body=body, thread="secret7", source="chat:1",
                                      credential=self.keys[name], direct_chat=True), **changes))

    def test_processing_batch(self):
        self.incoming("one")
        self.incoming("two", "mail")
        self.incoming("hidden", direct_chat=False)
        history = self.history()
        latest = history["messages"][history["threads"][0]["id"]][0]["id"]
        self.assertEqual(history.get("processing"), dict(state="queued", started_at=None, message_id=latest))
        run = self.s.run_begin()
        self.assertEqual(self.history().get("processing"),
                         dict(state="running", started_at=run["started_at"], message_id=latest))
        self.enable(connectors={"desk": "Desk"})
        history = self.history()
        old = history["messages"][history["threads"][0]["id"]][0]["id"]
        self.assertEqual(history["processing"]["message_id"], old)
        self.assertNotIn(latest, json.dumps(history))
        self.enable(connectors={})
        self.assertIsNone(self.history()["processing"])
        self.s.run_finish(run["id"], "done")
        self.enable()
        self.assertIsNone(self.history()["processing"])

    def test_processing_failure_and_retry(self):
        event = self.incoming("retry")
        run = self.s.run_begin()
        self.assertEqual((self.history().get("processing") or {}).get("state"), "running")
        self.s.run_fail(run["id"], "failure")
        self.assertIsNone(self.history()["processing"])
        unrelated = self.s.run_begin(event_ids=[])
        self.assertIsNone(self.history()["processing"])
        self.s.run_finish(unrelated["id"], "done")
        retry = self.s.run_begin(event_ids=[event["id"]])
        self.assertEqual(self.history()["processing"]["started_at"], retry["started_at"])

    def test_processing_arrival_during_run(self):
        self.incoming("active")
        run = self.s.run_begin()
        self.incoming("later")
        history = self.history()
        later, active = next(iter(history["messages"].values()))
        self.assertEqual(history.get("processing"),
                         dict(state="running", started_at=run["started_at"], message_id=active["id"]))
        self.s.run_finish(run["id"], "ok")
        self.assertEqual(self.history()["processing"],
                         dict(state="queued", started_at=None, message_id=later["id"]))

    def test_missing(self):
        self.path.unlink()
        with self.assertRaises(ChannelError):
            self.history()

    def test_reader(self):
        with self.assertRaises(ChannelError):
            self.history("mail")

    def test_owner(self):
        with self.assertRaises(ChannelError):
            self.history(human="other")

    def test_identity(self):
        self.enable(employee="other")
        with self.assertRaises(ChannelError):
            self.history()

    def test_policy_human(self):
        self.enable(human="other")
        with self.assertRaises(ChannelError):
            self.history()

    def test_default(self):
        capture.write_humans(self.s.home, dict(default_human="other", senders=["other"]))
        with self.assertRaises(ChannelError):
            self.history()

    def test_session(self):
        self.s.run_id = "run-test"
        with self.assertRaises(ChannelError):
            self.history()

    def test_filter_before_grouping(self):
        self.incoming("ok")
        before = self.history()
        self.incoming("group", direct_chat=False)
        self.incoming("other", sender="other")
        self.s.message_send("other", "peer", key="p", thread="secret7")
        self.s.feed("human", "unverified", thread="secret7")
        self.assertEqual(self.history(), before)
        self.assertNotIn("secret7", json.dumps(before))

    def test_only_the_owners_messages_are_decoded(self):
        from unittest.mock import patch
        from synthetics import chat_history
        self.incoming("mine")
        self.s.message_send("human", "reply", key="reply")
        before = self.history()
        self.incoming("PRIVATE group", direct_chat=False)
        self.incoming("PRIVATE other", sender="other")
        self.s.message_send("other", "PRIVATE peer", key="peer")
        decoded = []

        class Recorder:
            def __getattr__(self, name):
                return getattr(json, name)

            def loads(self, text, **kwargs):
                decoded.append(text)
                return json.loads(text, **kwargs)

        with patch.object(chat_history, "json", Recorder()):
            self.assertEqual(self.history(), before)
        self.assertTrue(any("mine" in text for text in decoded))
        self.assertFalse([text for text in decoded if "PRIVATE" in text])

    def test_the_checks_do_not_lean_on_the_query(self):
        """A row the query lets through is still judged by the checks in Python."""
        self.incoming("mine")
        event = self.incoming("ODD")
        for change in (dict(direct_chat=1), dict(auth=None), dict(auth=dict(channel="unknown"))):
            with self.subTest(change=change):
                self.s.db.execute("UPDATE events SET data=? WHERE id=?",
                                  (json.dumps(dict(event, **change)), event["id"]))
                self.assertNotIn("ODD", json.dumps(self.history()))

    def test_connector_revoke(self):
        self.incoming("ok", "mail")
        self.enable(connectors={"desk": "Desk"})
        self.assertEqual(self.history()["threads"], [])

    def test_collision_and_link(self):
        root = self.incoming("ok")
        self.incoming("different", "mail")
        self.s.message_send("human", "reply", key="r", thread="secret7", in_reply_to=root["id"])
        result = self.history()
        self.assertEqual(len(result["threads"]), 2)
        rows = result["messages"][result["threads"][0]["id"]]
        self.assertEqual([m["text"] for m in rows], ["reply", "ok"])
        self.assertEqual(rows[0]["parent"], rows[1]["id"])
        self.assertEqual(rows[0]["receipt"], "unavailable")
        self.assertEqual(rows[1]["receipt"], "accepted")

    def test_outbox_hold_and_drop(self):
        mid = self.s.message_send("human", "withheld", key="hold")["id"]
        visible = self.history()
        self.assertTrue(visible["threads"])
        self.assertEqual(self.s.outbox_hold_unfinished("restore"), [mid])
        with self.subTest(state="held"):
            self.assertEqual(self.history()["threads"], [])
        self.s.outbox_release(mid, "operator")
        self.assertEqual(self.history(), visible)
        self.s.outbox_drop(mid, "operator", "never send")
        with self.subTest(state="dropped"):
            self.assertEqual(self.history()["threads"], [])

    def test_claim_controls_projection(self):
        for state in ("awaiting_claim", "cancelled"):
            with self.subTest(state=state):
                mid = self.s.message_send("human", "withheld", key=state)["id"]
                with self.s._tx():
                    message = self.s._get("messages", mid)
                    message[state] = {"by": "claim"}
                    self.s._save("messages", message, "message.claim_" + state)
                self.assertEqual(self.history()["threads"], [])

    def test_no_thread(self):
        self.incoming("a", thread=None)
        self.incoming("b", thread=None)
        self.assertEqual(len(self.history()["threads"]), 2)

    def test_hidden_parent(self):
        hidden = self.incoming("hidden", sender="other")
        self.incoming("ok", in_reply_to=hidden["id"])
        result = self.history()
        self.assertIsNone(next(iter(result["messages"].values()))[0]["parent"])
        self.assertNotIn(hidden["id"], json.dumps(result))

    def test_route(self):
        msg = self.s.message_send("human", "pending", key="m")
        self.s.channel_register("mail", Store.credential_hash(self.keys["mail"]), ["chat:"], "test",
                                routes=["human"])
        self.assertEqual(self.history()["route"], "configured")
        self.assertEqual(next(iter(self.history()["messages"].values()))[0]["receipt"], "pending")
        self.s.delivery_record(msg["id"], self.keys["mail"])
        self.assertEqual(next(iter(self.history()["messages"].values()))[0]["receipt"], "delivered")

    def compose(self, **changes):
        self.enable(compose=True, **changes)
        self.s.channel_register("desk", Store.credential_hash(self.keys["desk"]), ["lookout:", "chat:"], "test")

    def send(self, **changes):
        request = dict(employee=self.policy["employee"], thread=None, text=" yes ",
                       request_id="d5467782-925c-4fd0-80c4-b8d1d36a7ba9")
        request.update(changes)
        return channel.chat_send(self.s, self.keys["desk"], "human", request)

    def test_send(self):
        self.compose()
        result = self.send()
        self.assertEqual(result, self.send())
        row, = self.history()["messages"][result["thread"]]
        self.assertEqual(row["id"], result["id"])
        self.assertEqual(row["text"], " yes ")
        self.assertEqual(row["request_id"], "d5467782-925c-4fd0-80c4-b8d1d36a7ba9")
        self.assertEqual(result["receipt"], "accepted")
        self.enable()
        with self.assertRaises(ChannelError):
            self.send()

    def test_worker_continuity(self):
        self.compose()
        tid = self.send(text="start")["thread"]
        root, = self.s.event_pending()
        self.s.message_send("human", "reply", key="reply", thread=root["thread"])
        self.send(thread=tid, text="continue", request_id="de4728a9-7937-4518-8015-be2350338255")
        follow, = [e for e in self.s.event_pending() if e["body"] == "continue"]
        with self.subTest(view="worker"):
            self.assertEqual([m["body"] for m in self.s.thread_history(follow["thread"])["items"]],
                             ["start", "reply", "continue"])
        with self.subTest(view="desk"):
            self.assertEqual([m["text"] for m in self.history()["messages"][tid]],
                             ["continue", "reply", "start"])

    def test_reply_retry(self):
        self.compose()
        self.incoming("root", "mail")
        tid = self.history()["threads"][0]["id"]
        result = self.send(thread=tid)
        self.assertEqual(result["thread"], tid)
        self.incoming("new", "mail")
        self.assertEqual(result, self.send(thread=tid))
        with self.assertRaisesRegex(ChannelError, "conflict"):
            self.send(thread=tid, text="yes")
        with self.assertRaisesRegex(ChannelError, "conflict"):
            self.send()
        self.enable(compose=True, connectors={"desk": "Desk"})
        with self.assertRaises(ChannelError):
            self.send(thread=tid)

    def test_invalid(self):
        self.compose()
        for change in [dict(text=" "), dict(text="é"*4097), dict(text="a\0"), dict(text=3), dict(text="\ud800"),
                       dict(request_id=4), dict(request_id="bad"), dict(thread="hidden"), dict(employee="other"), dict(extra=1)]:
            with self.subTest(change=list(change)), self.assertRaises(ChannelError):
                self.send(**change)
        self.assertEqual(self.history()["threads"], [])

    def test_no_compose(self):
        self.compose()
        for opts in [{}, dict(compose=1), dict(compose=True, connectors={})]:
            self.enable(**opts)
            with self.assertRaises(ChannelError):
                self.send()
        self.assertEqual(self.history()["threads"], [])

        self.assertEqual(self.s.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

    def test_send_session(self):
        self.compose()
        self.s.run_id = "run-test"
        with self.assertRaises(ChannelError) as err:
            self.send()
        self.assertEqual(err.exception.code, "in_session")

    def test_compose_requires_source_permission(self):
        self.enable(compose=True)
        self.assertIs(self.history().get("compose", False), False)
        self.compose()
        self.assertIs(self.history().get("compose", False), True)

    def test_receipts_follow_route_without_exposing_provider_detail(self):
        key = self.keys["mail"]

        def routes(addresses):
            self.s.channel_register("mail", Store.credential_hash(key), ["chat:"], "test",
                                    routes=addresses)

        routes(["human"])
        self.s.question_ask("human", "private question", key="q")
        for outcome in ("failed", "uncertain", "delivered"):
            msg = self.s.message_send("human", outcome, key=outcome)
            self.s.channel_claim(key, msg["id"])
            self.s.channel_ack(key, msg["id"], outcome, receipt="private receipt",
                               detail={"private": "detail"})

        def receipts():
            before = self.s.db.total_changes
            history = self.history()
            self.assertEqual(before, self.s.db.total_changes)
            self.assertNotIn("private", json.dumps(history))
            return {row["text"]: row["receipt"] for rows in history["messages"].values()
                    for row in rows}

        active = dict(failed="failed", uncertain="pending", delivered="delivered")
        self.assertEqual(receipts(), active)
        routes([])
        self.assertEqual(receipts(), dict.fromkeys(active, "unavailable"))
        routes(["human"])
        self.assertEqual(receipts(), active)

    def display_fixture(self):
        self.compose()
        self.send()
        root, = self.s.event_pending()
        msg = self.s.message_send("human", "desk", key="desk", thread=root["thread"])
        return root, msg

    def display_rows(self):
        return {r["text"]: r for rows in self.history()["messages"].values() for r in rows}

    def display(self, row, **changes):
        request = dict(employee=self.policy["employee"], id=row["id"])
        request.update(changes)
        return channel.chat_display(self.s, self.keys["desk"], "human", request)

    def test_display_only_explicit_verified_threads(self):
        root, msg = self.display_fixture()
        self.incoming("mail", "mail", thread="desk:fake")
        self.s.message_send("human", "implicit", key="i", in_reply_to=root["id"])
        self.s.message_send("human", "fake", key="f", thread="desk:fake")
        self.s.question_ask("human", "question", key="q", thread=root["thread"])
        before = self.s.db.total_changes
        rows = self.display_rows()
        self.assertEqual(self.s.db.total_changes, before)
        self.assertEqual([k for k, v in rows.items() if v.get("display_ack")], ["desk"])
        for text in ("implicit", "fake", "mail", " yes "):
            with self.assertRaises(ChannelError):
                self.display(rows[text])
        self.assertEqual(self.s.delivery_summary(self.s._get("messages", msg["id"])), "pending")

    def test_display_idempotent_no_generic_route(self):
        _, msg = self.display_fixture()
        row = self.display_rows()["desk"]
        self.assertTrue(row.get("display_ack"))
        for _ in range(2):
            self.assertEqual(self.display(row)["receipt"], "delivered")
        saved = self.s._get("messages", msg["id"])
        self.assertEqual(self.s.delivery_summary(saved), "delivered")
        self.assertEqual(len(saved["deliveries"]), 1)
        self.assertFalse(self.s.routed_by("human"))
        new = self.display_rows()["desk"]
        self.assertFalse(new.get("display_ack"))
        self.assertEqual(new["receipt"], "delivered")

    def test_display_rechecks_claims(self):
        _, msg = self.display_fixture()
        key = self.keys["mail"]
        self.s.channel_register("mail", Store.credential_hash(key), ["chat:"], "test", routes=["human"])
        row = self.display_rows()["desk"]
        self.assertTrue(row.get("display_ack"))
        self.s.channel_claim(key, msg["id"])
        for state in ("claimed", "uncertain"):
            if state == "uncertain":
                self.s.channel_ack(key, msg["id"], state)
            self.assertFalse(self.display_rows()["desk"].get("display_ack"))
            with self.assertRaises(ChannelError):
                self.display(row)
            self.assertEqual(self.s._get("messages", msg["id"])["channel_states"]["mail"]["state"], state)

    def test_display_rechecks_scope(self):
        self.display_fixture()
        row = self.display_rows()["desk"]
        self.assertTrue(row.get("display_ack"))
        with self.assertRaises(ChannelError):
            self.display(row, employee="other")
        self.enable()
        with self.assertRaises(ChannelError):
            self.display(row)
