"""Relay R3 (synthetics-relay P0-r3.1 §3/§5): channel contract additions a remote relay client needs.

G1 `inbound.level` + `level` in the pending view; G2 `channel hop` (Store.question_hop over the contract);
G3 a doctor check that no human/operator prefix matches relay sources; G4 `routed_to` on a delivered ack
(Store.question_routed), so an alias-addressed question accepts its canonical recipient's reply.
"""
import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.humans_fixture import HOST_HUMANS
from synthetics import doctor
from synthetics.store import ChannelError, Store

ROOT = Path(__file__).resolve().parents[1]
CANON = "employee-0dd65b419de4483a8cefd6899bea5fa8"


def line(**fields):
    return dict({"v": 1, "kind": "message", "thread": None}, **fields)


class RelayR3ContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.home = base / "home"
        self.key = base / "relay.key"
        self.key.write_text("r" * 40 + "\n")
        self.key.chmod(0o600)
        with Store(self.home) as store:
            store.initialize("Rowan", "maintainer")
        self.env = {k: v for k, v in os.environ.items() if k != "SYNTHETICS_SESSION_RUN"}
        self.env["PYTHONPATH"] = str(ROOT)
        out = self.cli("channel", "register", "relay", "--source-prefix", "relay:", "--key-file", str(self.key),
                       "--route", "vesper", "--route", CANON)
        self.assertEqual(out.returncode, 0, out.stderr)

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *args, stdin=None, env=None):
        return subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.home)] + list(args),
                              input=stdin, capture_output=True, text=True, env=env or self.env, timeout=60)

    def contract(self, command, *args, lines=None, env=None):
        stdin = "".join(json.dumps(item) + "\n" for item in lines) if lines is not None else None
        out = self.cli("channel", command, "--key-file", str(self.key), *args, stdin=stdin, env=env)
        rows = [json.loads(text) for text in out.stdout.splitlines() if text.strip()]
        return out.returncode, rows

    # -- version ------------------------------------------------------------------------------------------

    def test_version_lists_new_features_and_keeps_old(self):
        out = self.cli("channel", "version")
        self.assertEqual(out.returncode, 0, out.stderr)
        features = json.loads(out.stdout)["features"]
        for name in ("inbound.provider", "identity", "inbound.level", "hop", "ack.routed_to"):
            self.assertIn(name, features)

    # -- G1 -----------------------------------------------------------------------------------------------

    def test_inbound_level_is_stored(self):
        code, rows = self.contract("inbound", lines=[
            line(external_id="l1", sender="vesper", body="fyi", source="relay:t", level="background"),
            line(external_id="l2", sender="vesper", body="now", source="relay:t", level="urgent"),
            line(external_id="l3", sender="vesper", body="plain", source="relay:t", level="normal"),
            line(external_id="l4", sender="vesper", body="bad", source="relay:t", level="loud"),
            line(external_id="l5", sender="vesper", body="bad", source="relay:t", level=3)])
        self.assertEqual(code, 0)
        self.assertEqual([r["result"] for r in rows], ["accepted"] * 3 + ["rejected"] * 2, rows)
        self.assertEqual([r["error"]["code"] for r in rows[3:]], ["bad_line", "bad_line"])
        with Store(self.home) as store:
            levels = [store._get("events", r["event_id"]).get("level") for r in rows[:3]]
            # Match the rejected lines exactly (#193): a LIKE over the whole row also matched a random event id
            # whose uuid4 hex contained "bad".
            count = store.db.execute("SELECT COUNT(*) FROM events WHERE json_extract(data, '$.external_id') IN "
                                     "('l4', 'l5') OR json_extract(data, '$.body') = 'bad'").fetchone()[0]
        self.assertEqual(levels, ["background", "urgent", None])  # normal is never stored (#170)
        self.assertEqual(count, 0)

    def test_inbound_level_redelivery_with_other_level_conflicts(self):
        first = line(external_id="d1", sender="vesper", body="x", source="relay:t", level="background")
        code, rows = self.contract("inbound", lines=[first, dict(first), dict(first, level="urgent")])
        self.assertEqual([r["result"] for r in rows], ["accepted", "duplicate", "rejected"], rows)
        self.assertEqual(rows[2]["error"]["code"], "conflict")

    def test_old_adapter_lines_unaffected(self):
        # A line with only the pre-R3 fields is accepted as before and stored normal.
        code, rows = self.contract("inbound", lines=[line(external_id="o1", sender="vesper", body="hi",
                                                          source="relay:t")])
        self.assertEqual(rows[0]["result"], "accepted", rows)
        with Store(self.home) as store:
            self.assertNotIn("level", store._get("events", rows[0]["event_id"]))
        # An ack without routed_to behaves exactly as before.
        with Store(self.home) as store:
            message = store.message_send("vesper", "report", key="m0")
        self.contract("claim", "--message", message["id"])
        ack = {"v": 1, "message_id": message["id"], "outcome": "delivered", "receipt": "relay:t:1"}
        code, rows = self.contract("ack", lines=[ack, ack])
        self.assertEqual([r["result"] for r in rows], ["recorded", "duplicate"], rows)

    def test_pending_view_carries_level(self):
        with Store(self.home) as store:
            quiet = store.message_send("vesper", "fyi", key="m1", level="background")
            loud = store.message_send("vesper", "now", key="m2", level="urgent")
            plain = store.message_send("vesper", "hi", key="m3")
            question = store.question_ask("vesper", "ok?", key="q1")
        code, rows = self.contract("pending")
        by_id = {r["message_id"]: r for r in rows}
        self.assertEqual(by_id[quiet["id"]]["level"], "background")
        self.assertEqual(by_id[loud["id"]]["level"], "urgent")
        self.assertEqual(by_id[plain["id"]]["level"], "normal")
        asked = [r for r in rows if r["kind"] == "question"]
        self.assertEqual([r["question_id"] for r in asked], [question["id"]])
        self.assertEqual(asked[0]["level"], "normal")
        # claim returns the same view
        code, rows = self.contract("claim", "--message", quiet["id"])
        self.assertEqual((rows[0]["state"], rows[0]["level"]), ("claimed", "background"))

    # -- G2 -----------------------------------------------------------------------------------------------

    def _asked(self, to=CANON, key="qh", deliver=False):
        with Store(self.home) as store:
            work = store.work_put(title="needs an answer", key="w-" + key)
            question = store.question_ask(to, "ok?", work_id=work["id"], key=key)
            work = store.work_put(id=work["id"], status="waiting", waiting_for="answer")
        if deliver:  # lows L2: a hop is accepted only on a channel that delivered the question
            rows = self._deliver(question["message_id"])
            self.assertEqual(rows[0]["result"], "recorded", rows)
        return work, question

    def hop(self, question_id, **fields):
        return dict({"v": 1, "question_id": question_id, "hop": "with-manager", "since": "2026-12-03T22:00:00Z",
                     "via": "question-onward1", "sender": CANON}, **fields)

    def test_hop_recorded_once_and_never_an_event(self):
        work, question = self._asked(deliver=True)
        with Store(self.home) as store:
            before = store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        notice = self.hop(question["id"])
        code, rows = self.contract("hop", lines=[notice, dict(notice)])
        self.assertEqual(code, 0)
        self.assertEqual([r["result"] for r in rows], ["recorded", "duplicate"], rows)
        self.assertEqual([r["question_id"] for r in rows], [question["id"]] * 2)
        with Store(self.home) as store:
            stored = store._get("questions", question["id"])
            self.assertEqual((stored["status"], stored["hop"], stored["hop_via"]),
                             ("open", "with-manager", "question-onward1"))
            self.assertEqual(store._get("works", work["id"])["status"], "waiting")
            self.assertEqual(store.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], before)
            actions = [r[0] for r in store.db.execute("SELECT action FROM audit ORDER BY seq")]
        self.assertEqual(actions.count("question.hop"), 1)

    def test_hop_older_notice_is_stale(self):
        _, question = self._asked(deliver=True)
        code, rows = self.contract("hop", lines=[
            self.hop(question["id"], hop="with-person", person="david", via="question-onward2"),
            self.hop(question["id"], since="2026-12-03T21:00:00Z", via="question-onward3")])
        self.assertEqual([r["result"] for r in rows], ["recorded", "stale"], rows)
        with Store(self.home) as store:
            self.assertEqual(store._get("questions", question["id"])["hop_person"], "david")

    def test_hop_rejections(self):
        _, question = self._asked(deliver=True)
        qid = question["id"]
        code, rows = self.contract("hop", lines=[
            self.hop(qid, sender="mallory"),                     # not the recipient
            self.hop("question-" + "0" * 32),                    # unknown question
            self.hop(qid, hop="with-everyone"),                  # unknown hop
            self.hop(qid, hop="with-person"),                    # person missing
            self.hop(qid, person="david"),                       # person on a non-person hop
            self.hop(qid, since="yesterday"),                    # bad time
            self.hop(qid, via=""),                               # empty via
            {"v": 1, "question_id": qid},                        # missing fields
            dict(self.hop(qid), v=2)])
        self.assertEqual(code, 0)
        self.assertEqual({r["result"] for r in rows}, {"rejected"}, rows)
        self.assertEqual([r["error"]["code"] for r in rows],
                         ["invalid_state", "unknown_message"] + ["bad_line"] * 6 + ["bad_version"])
        with Store(self.home) as store:
            self.assertIsNone(store._get("questions", qid).get("hop"))
            actions = [r[0] for r in store.db.execute("SELECT action FROM audit ORDER BY seq")]
        self.assertNotIn("question.hop", actions)

    def test_hop_on_answered_question_rejected(self):
        _, question = self._asked(deliver=True)
        code, rows = self.contract("inbound", lines=[line(external_id="a1", sender=CANON, body="yes",
                                                          source="relay:t", question_id=question["id"])])
        self.assertEqual(rows[0]["result"], "accepted", rows)
        code, rows = self.contract("hop", lines=[self.hop(question["id"])])
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "invalid_state"), rows)

    def test_hop_bound_to_the_channel_that_delivered_the_question(self):
        # Vesper R3 L2: a keyed channel records a hop only for a question whose message it delivered.
        other = Path(self.tmp.name) / "other.key"
        other.write_text("o" * 40 + "\n")
        other.chmod(0o600)
        out = self.cli("channel", "register", "other", "--source-prefix", "other:", "--key-file", str(other),
                       "--route", CANON)
        self.assertEqual(out.returncode, 0, out.stderr)
        _, question = self._asked(key="qbind")
        qid, mid = question["id"], question["message_id"]
        code, rows = self.contract("hop", lines=[self.hop(qid)])                  # nobody delivered it yet
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "invalid_state"), rows)
        self.contract("claim", "--message", mid)
        code, rows = self.contract("ack", lines=[{"v": 1, "message_id": mid, "outcome": "failed",
                                                  "retryable": True}])
        self.assertEqual(rows[0]["result"], "recorded", rows)
        code, rows = self.contract("hop", lines=[self.hop(qid)])                  # a failed attempt isn't delivery
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "invalid_state"), rows)
        out = self.cli("channel", "claim", "--key-file", str(other), "--message", mid)
        self.assertEqual(json.loads(out.stdout)["state"], "claimed", out.stdout)
        out = self.cli("channel", "ack", "--key-file", str(other),
                       stdin=json.dumps({"v": 1, "message_id": mid, "outcome": "delivered", "receipt": "o:1"}) + "\n")
        self.assertEqual(json.loads(out.stdout)["result"], "recorded", out.stdout)
        code, rows = self.contract("hop", lines=[self.hop(qid)])                  # delivered elsewhere, not here
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "invalid_state"), rows)
        with Store(self.home) as store:
            self.assertIsNone(store._get("questions", qid).get("hop"))
        out = self.cli("channel", "hop", "--key-file", str(other), stdin=json.dumps(self.hop(qid)) + "\n")
        self.assertEqual(json.loads(out.stdout)["result"], "recorded", out.stdout)

    def test_hop_accepted_after_reconciled_delivery(self):
        _, question = self._asked(key="qrec")
        mid = question["message_id"]
        self.contract("claim", "--message", mid)
        code, rows = self.contract("ack", lines=[{"v": 1, "message_id": mid, "outcome": "uncertain"}])
        self.assertEqual(rows[0]["state"], "uncertain", rows)
        code, rows = self.contract("hop", lines=[self.hop(question["id"])])
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "invalid_state"), rows)
        code, rows = self.contract("reconcile", "--message", mid, "--outcome", "delivered")
        self.assertEqual(code, 0, rows)
        code, rows = self.contract("hop", lines=[self.hop(question["id"])])
        self.assertEqual(rows[0]["result"], "recorded", rows)

    def test_hop_refused_in_session(self):
        _, question = self._asked(deliver=True)
        code, rows = self.contract("hop", lines=[self.hop(question["id"])],
                                   env=dict(self.env, SYNTHETICS_SESSION_RUN="run-x"))
        self.assertEqual((code, rows[0]["error"]["code"]), (2, "in_session"))

    # -- G4 -----------------------------------------------------------------------------------------------

    def _deliver(self, message_id, **ack):
        code, rows = self.contract("claim", "--message", message_id)
        self.assertEqual(rows[0]["state"], "claimed", rows)
        code, rows = self.contract("ack", lines=[dict({"v": 1, "message_id": message_id, "outcome": "delivered",
                                                       "receipt": "relay:t:ev1"}, **ack)])
        return rows

    def test_alias_question_routed_to_canonical_accepts_canonical_reply(self):
        _, question = self._asked(to="vesper", key="qa")
        rows = self._deliver(question["message_id"], routed_to=CANON)
        self.assertEqual((rows[0]["result"], rows[0]["state"]), ("recorded", "delivered"), rows)
        with Store(self.home) as store:
            stored = store._get("questions", question["id"])
            self.assertEqual((stored["to_id"], stored["routed_by"]), (CANON, "channel:relay"))
        code, rows = self.contract("inbound", lines=[line(external_id="a2", sender=CANON, body="yes",
                                                          source="relay:t", question_id=question["id"])])
        self.assertEqual(rows[0]["result"], "accepted", rows)
        with Store(self.home) as store:
            self.assertEqual(store._get("questions", question["id"])["status"], "answered")

    def test_alias_question_without_routed_to_refuses_canonical_reply(self):
        _, question = self._asked(to="vesper", key="qb")
        rows = self._deliver(question["message_id"])
        self.assertEqual(rows[0]["result"], "recorded", rows)
        code, rows = self.contract("inbound", lines=[line(external_id="a3", sender=CANON, body="yes",
                                                          source="relay:t", question_id=question["id"])])
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "invalid_state"), rows)

    def test_routed_to_rejections_leave_no_stamp(self):
        _, question = self._asked(to="vesper", key="qc")
        with Store(self.home) as store:
            message = store.message_send("vesper", "plain", key="m4")
        mid, qmid = message["id"], question["message_id"]
        self.contract("claim", "--message", mid)
        self.contract("claim", "--message", qmid)
        base = {"v": 1, "outcome": "delivered", "receipt": "relay:t:ev2"}
        code, rows = self.contract("ack", lines=[
            dict(base, message_id=mid, routed_to=CANON),                                    # not a question
            dict(base, message_id=qmid, outcome="failed", routed_to=CANON),                 # not delivered
            dict(base, message_id=qmid, outcome="uncertain", routed_to=CANON),              # not delivered
            dict(base, message_id=qmid, routed_to=""),                                      # empty
            dict(base, message_id=qmid, routed_to=7)])                                      # not text
        self.assertEqual({r["result"] for r in rows}, {"rejected"}, rows)
        self.assertEqual({r["error"]["code"] for r in rows}, {"bad_line"}, rows)
        with Store(self.home) as store:
            stored = store._get("questions", question["id"])
            self.assertIsNone(stored.get("to_id"))
            states = [store._get("messages", x)["channel_states"]["relay"]["state"] for x in (mid, qmid)]
        self.assertEqual(states, ["claimed", "claimed"])

    def test_routed_to_must_be_an_employee_id(self):
        # Vesper R3 n1: routed_to names the canonical employee, never an alias or free text.
        _, question = self._asked(to="vesper", key="qn1")
        qmid = question["message_id"]
        self.contract("claim", "--message", qmid)
        base = {"v": 1, "message_id": qmid, "outcome": "delivered", "receipt": "relay:t:ev3"}
        code, rows = self.contract("ack", lines=[dict(base, routed_to=bad) for bad in (
            "vesper", "employee-" + "A" * 32, "employee-" + "1" * 31, CANON + "x", " " + CANON, "david")])
        self.assertEqual({r["result"] for r in rows}, {"rejected"}, rows)
        self.assertEqual({r["error"]["code"] for r in rows}, {"bad_line"}, rows)
        with Store(self.home) as store:
            self.assertIsNone(store._get("questions", question["id"]).get("to_id"))
            self.assertEqual(store._get("messages", qmid)["channel_states"]["relay"]["state"], "claimed")
            for bad in ("vesper", CANON + "x", "x" + CANON):   # the store refuses it too, not only the CLI
                with self.assertRaises(ChannelError) as caught:
                    store.channel_ack("r" * 40, qmid, "delivered", receipt="x", routed_to=bad)
                self.assertEqual(caught.exception.code, "bad_line")
                self.assertIn("routed_to", str(caught.exception))
            self.assertIsNone(store._get("questions", question["id"]).get("to_id"))

    def test_routed_to_conflict_rolls_back_the_ack(self):
        _, question = self._asked(to="vesper", key="qd")
        with Store(self.home) as store:
            store.question_routed(question["id"], "employee-" + "1" * 32, "fieldpost")
        rows = self._deliver(question["message_id"], routed_to=CANON)
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", "conflict"), rows)
        with Store(self.home) as store:
            message = store._get("messages", question["message_id"])
            stored = store._get("questions", question["id"])
        self.assertEqual(message["channel_states"]["relay"]["state"], "claimed")
        self.assertEqual(message.get("deliveries") or [], [])
        self.assertEqual(stored["to_id"], "employee-" + "1" * 32)

    def test_routed_to_repeat_is_duplicate_and_same_stamp(self):
        _, question = self._asked(to="vesper", key="qe")
        rows = self._deliver(question["message_id"], routed_to=CANON)
        self.assertEqual(rows[0]["result"], "recorded", rows)
        ack = {"v": 1, "message_id": question["message_id"], "outcome": "delivered", "receipt": "relay:t:ev1"}
        code, rows = self.contract("ack", lines=[dict(ack, routed_to=CANON),
                                                 dict(ack, routed_to="employee-" + "2" * 32)])
        self.assertEqual([r["result"] for r in rows], ["duplicate", "rejected"], rows)
        self.assertEqual(rows[1]["error"]["code"], "conflict")
        with Store(self.home) as store:
            self.assertEqual(store._get("questions", question["id"])["to_id"], CANON)


class RelayR3DoctorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        with Store(self.home) as store:
            store.initialize("Rowan", "maintainer")

    def tearDown(self):
        self.tmp.cleanup()

    def findings(self, cfg):
        (self.home / "humans.json").write_text(json.dumps(cfg), encoding="utf-8")
        report = doctor.diagnose(self.home, launchd=lambda label: (False, None))
        return {p["code"]: p for p in report["findings"]}

    def test_host_config_has_no_relay_finding(self):
        self.assertNotIn("relay_prefix_as_human", self.findings(copy.deepcopy(HOST_HUMANS)))

    def test_relay_prefix_as_human_is_an_error(self):
        cases = (("channel_prefixes", "relay:"), ("channel_prefixes", "relay:acme"), ("channel_prefixes", "rel"),
                 ("limit_bypass", "relay:"), ("operators", "relay:acme"),
                 ("secretary_prefixes", "relay:"), ("secretary_prefixes", "relay:acme"))  # Vesper R3 L1
        for where, prefix in cases:
            cfg = copy.deepcopy(HOST_HUMANS)
            if where == "limit_bypass":
                cfg["limit_bypass"]["channel_prefixes"].append(prefix)
            elif where == "operators":
                cfg.setdefault("operators", {"senders": [], "source_prefixes": []})
                cfg["operators"].setdefault("source_prefixes", []).append(prefix)
            else:
                cfg[where].append(prefix)
            found = self.findings(cfg)
            self.assertIn("relay_prefix_as_human", found, (where, prefix))
            self.assertEqual(found["relay_prefix_as_human"]["level"], "error")
            self.assertIn(prefix, found["relay_prefix_as_human"]["detail"])

    def test_unrelated_prefixes_not_flagged(self):
        cfg = copy.deepcopy(HOST_HUMANS)
        cfg["channel_prefixes"] += ["relayed-mail:", "telegram:"]
        self.assertNotIn("relay_prefix_as_human", self.findings(cfg))


if __name__ == "__main__":
    unittest.main()
