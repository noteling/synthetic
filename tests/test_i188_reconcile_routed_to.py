"""Issue #188: `channel reconcile --routed-to` (feature `reconcile.routed_to`), plus the #187 review nits.

An alias-addressed question whose delivery went `uncertain` can be reconciled `delivered` by the relay. Until now
reconcile could not say who it went to, so the question was never routed and the canonical recipient's answer was
refused. `--routed-to` stamps it exactly like `routed_to` on a delivered ack (relay R3 G4), in the reconcile's own
transaction. d2: one employee-ID pattern (synthetics.ids), and the Telegram adapter still never loads the Store.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synthetics.store import ChannelError, Store

ROOT = Path(__file__).resolve().parents[1]
CANON = "employee-0dd65b419de4483a8cefd6899bea5fa8"
OTHER = "employee-" + "1" * 32


class ReconcileRoutedToTests(unittest.TestCase):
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

    def cli(self, *args, stdin=None):
        return subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.home)] + list(args),
                              input=stdin, capture_output=True, text=True, env=self.env, timeout=60)

    def contract(self, command, *args, lines=None):
        stdin = "".join(json.dumps(item) + "\n" for item in lines) if lines is not None else None
        out = self.cli("channel", command, "--key-file", str(self.key), *args, stdin=stdin)
        rows = [json.loads(text) for text in out.stdout.split("\n") if text.strip()]
        return out.returncode, rows, out

    def uncertain_question(self, key, to="vesper"):
        with Store(self.home) as store:
            work = store.work_put(title="needs an answer", key="w-" + key)
            question = store.question_ask(to, "ok?", work_id=work["id"], key=key)
            store.work_put(id=work["id"], status="waiting", waiting_for="answer")
        mid = question["message_id"]
        self.contract("claim", "--message", mid)
        _, rows, _ = self.contract("ack", lines=[{"v": 1, "message_id": mid, "outcome": "uncertain"}])
        self.assertEqual(rows[0]["state"], "uncertain", rows)
        return question

    def reconcile(self, mid, *extra, outcome="delivered"):
        return self.contract("reconcile", "--message", mid, "--outcome", outcome, *extra)

    def stored(self, question):
        with Store(self.home) as store:
            return store._get("questions", question["id"]), store._get("messages", question["message_id"])

    def answer(self, question, external_id):
        _, rows, _ = self.contract("inbound", lines=[{"v": 1, "kind": "message", "thread": None,
                                                      "external_id": external_id, "sender": CANON, "body": "yes",
                                                      "source": "relay:t", "question_id": question["id"]}])
        return rows[0]

    def assert_rejected(self, rows, out, code):
        """A refused reconcile is one `rejected` line with the error code (exit 0, as for every single-object
        command, docs/channel-contract.md)."""
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual((rows[0]["result"], rows[0]["error"]["code"]), ("rejected", code), rows)

    def assert_untouched(self, question, rows, out, code):
        """A refused reconcile stamps nothing and leaves the message uncertain."""
        self.assert_rejected(rows, out, code)
        stored, message = self.stored(question)
        self.assertIsNone(stored.get("to_id"))
        self.assertEqual(message["channel_states"]["relay"]["state"], "uncertain")
        self.assertNotIn("reconciled", message["channel_states"]["relay"])

    def test_version_lists_reconcile_routed_to(self):
        out = self.cli("channel", "version")
        features = json.loads(out.stdout)["features"]
        self.assertIn("reconcile.routed_to", features)
        self.assertIn("ack.routed_to", features)

    def test_reconciled_alias_question_is_routed_and_answered(self):
        question = self.uncertain_question("qa")
        code, rows, out = self.reconcile(question["message_id"], "--receipt", "relay:t:ev1", "--routed-to", CANON)
        self.assertEqual(code, 0, out.stderr)
        self.assertEqual((rows[0]["result"], rows[0]["state"]), ("recorded", "delivered"), rows)
        stored, message = self.stored(question)
        self.assertEqual((stored["to_id"], stored["routed_by"]), (CANON, "channel:relay"))
        self.assertEqual(message["channel_states"]["relay"]["reconciled"]["routed_to"], CANON)
        row = self.answer(question, "a1")
        self.assertEqual(row["result"], "accepted", row)
        stored, _ = self.stored(question)
        self.assertEqual(stored["status"], "answered")

    def test_without_flag_behaviour_is_unchanged(self):
        question = self.uncertain_question("qb")
        code, rows, out = self.reconcile(question["message_id"], "--receipt", "relay:t:ev1")
        self.assertEqual((code, rows[0]["result"], rows[0]["state"]), (0, "recorded", "delivered"), out.stderr)
        stored, message = self.stored(question)
        self.assertIsNone(stored.get("to_id"))
        self.assertIsNone(message["channel_states"]["relay"]["reconciled"]["routed_to"])
        row = self.answer(question, "a2")
        self.assertEqual((row["result"], row["error"]["code"]), ("rejected", "invalid_state"), row)

    def test_bad_ids_are_refused_and_stamp_nothing(self):
        question = self.uncertain_question("qc")
        for bad in ("vesper", "", " " + CANON, CANON + "\n", CANON.upper(), CANON[:-1], CANON + "0",
                    "x" + CANON, "employee-" + "g" * 32):
            with self.subTest(bad=bad):
                code, rows, out = self.reconcile(question["message_id"], "--routed-to", bad)
                self.assert_untouched(question, rows, out, "bad_line")

    def test_routed_to_only_with_delivered(self):
        question = self.uncertain_question("qd")
        code, rows, out = self.reconcile(question["message_id"], "--routed-to", CANON, outcome="failed")
        self.assert_untouched(question, rows, out, "bad_line")

    def test_routed_to_only_on_a_question(self):
        with Store(self.home) as store:
            message = store.message_send("vesper", "hello", key="m1")
        mid = message["id"]
        self.contract("claim", "--message", mid)
        self.contract("ack", lines=[{"v": 1, "message_id": mid, "outcome": "uncertain"}])
        code, rows, out = self.reconcile(mid, "--routed-to", CANON)
        self.assert_rejected(rows, out, "bad_line")
        with Store(self.home) as store:
            self.assertEqual(store._get("messages", mid)["channel_states"]["relay"]["state"], "uncertain")

    def test_conflicting_route_refused_and_reconcile_not_recorded(self):
        question = self.uncertain_question("qe")
        with Store(self.home) as store:
            store.question_routed(question["id"], OTHER, "fieldpost")
        code, rows, out = self.reconcile(question["message_id"], "--routed-to", CANON)
        self.assert_rejected(rows, out, "conflict")
        stored, message = self.stored(question)
        self.assertEqual(stored["to_id"], OTHER)
        self.assertEqual(message["channel_states"]["relay"]["state"], "uncertain")

    def test_repeat_is_duplicate_but_a_late_flag_is_not_silently_dropped(self):
        question = self.uncertain_question("qf")
        mid = question["message_id"]
        _, rows, _ = self.reconcile(mid, "--receipt", "r1", "--routed-to", CANON)
        self.assertEqual(rows[0]["result"], "recorded", rows)
        _, rows, _ = self.reconcile(mid, "--receipt", "r1", "--routed-to", CANON)
        self.assertEqual(rows[0]["result"], "duplicate", rows)
        # A conflicting id on the repeat is refused even though the message is already delivered.
        code, rows, out = self.reconcile(mid, "--receipt", "r1", "--routed-to", OTHER)
        self.assert_rejected(rows, out, "conflict")
        self.assertEqual(self.stored(question)[0]["to_id"], CANON)
        # Reconciled once without the flag: adding it later is refused, not reported as a duplicate.
        late = self.uncertain_question("qg")
        _, rows, _ = self.reconcile(late["message_id"], "--receipt", "r2")
        self.assertEqual(rows[0]["result"], "recorded", rows)
        code, rows, out = self.reconcile(late["message_id"], "--receipt", "r2", "--routed-to", CANON)
        self.assert_rejected(rows, out, "invalid_state")
        self.assertIsNone(self.stored(late)[0].get("to_id"))

    def test_store_api_validates_too(self):
        question = self.uncertain_question("qh")
        with Store(self.home) as store:
            for bad in ("vesper", 7, CANON + "\n"):
                with self.subTest(bad=bad), self.assertRaises(ChannelError) as caught:
                    store.channel_reconcile("r" * 40, question["message_id"], "delivered", routed_to=bad)
                self.assertEqual(caught.exception.code, "bad_line")
            result = store.channel_reconcile("r" * 40, question["message_id"], "delivered", routed_to=CANON)
            self.assertEqual(result, ("recorded", "delivered"))
            self.assertEqual(store._get("questions", question["id"])["to_id"], CANON)


class EmployeeIdPatternTests(unittest.TestCase):
    """#187 nit d2: one pattern; the Telegram adapter keeps off the Store (docs: F2a, contract only)."""

    def test_one_pattern(self):
        from synthetics import ids, store, telegram_homes
        self.assertIs(store.EMPLOYEE_ID, ids.EMPLOYEE_ID)
        self.assertIs(telegram_homes.EMPLOYEE_ID, ids.EMPLOYEE_ID)
        self.assertFalse(hasattr(telegram_homes, "_EMPLOYEE"))
        self.assertTrue(ids.EMPLOYEE_ID.fullmatch(CANON))
        for bad in (CANON + "\n", CANON.upper(), CANON[:-1], "x" + CANON):
            self.assertIsNone(ids.EMPLOYEE_ID.fullmatch(bad), bad)

    def test_telegram_homes_does_not_load_the_store(self):
        out = subprocess.run([sys.executable, "-c", "import sys, synthetics.telegram_homes; "
                              "print('synthetics.store' in sys.modules)"], capture_output=True, text=True,
                             env=dict(os.environ, PYTHONPATH=str(ROOT)), timeout=60)
        self.assertEqual(out.stdout.strip(), "False", out.stderr)


if __name__ == "__main__":
    unittest.main()
