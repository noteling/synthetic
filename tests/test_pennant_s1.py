"""Slack slice S1: Pennant posts each employee's messages under their own name and icon, against an in-process
fake Slack Web API on 127.0.0.1. No real workspace and no real token."""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synthetics import pennant
from synthetics.store import Store

ROOT = Path(__file__).resolve().parents[1]
KEY = "k" * 40
TOKEN = "xoxb-1111-2222-fakeTESTtoken"


class FakeSlack:
    """chat.postMessage and auth.test. Each post takes the next scripted answer (default: ok)."""

    def __init__(self):
        self.posts, self.calls, self.script = [], [], []
        self.lock = threading.Lock()
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                method = self.path.rsplit("/", 1)[-1]
                with fake.lock:
                    fake.calls.append(dict(method=method, auth=self.headers.get("Authorization"), body=body))
                    answer = ("ok",)
                    if method == "chat.postMessage":
                        fake.posts.append(body)
                        answer = fake.script.pop(0) if fake.script else ("ok",)
                kind = answer[0]
                if kind == "hang":
                    time.sleep(answer[1])
                    kind = "ok"
                if kind == "http":
                    self.send_response(answer[1])
                    for name, value in (answer[2] if len(answer) > 2 else {}).items():
                        self.send_header(name, value)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if kind == "error":
                    data = dict(ok=False, error=answer[1])
                elif method == "apps.connections.open":
                    data = dict(ok=True, url="wss://127.0.0.1/fake")
                elif method == "auth.test":
                    data = dict(ok=True, team_id="T0TEST", user_id="U0BOT", bot_id="B0BOT")
                else:
                    data = dict(ok=True, channel=body.get("channel"), ts="1700000000.%06d" % len(fake.posts))
                raw = json.dumps(data).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except OSError:
                    pass  # the client gave up (timeout test)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d/api" % self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)


class PennantS1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.homes = [self.base / "alpha", self.base / "beta"]
        self.key = self.base / "pennant.key"
        self.key.write_text(KEY + "\n")
        self.key.chmod(0o600)
        self.token = self.base / "slack-bot.token"
        self.token.write_text(TOKEN + "\n")
        self.token.chmod(0o600)
        self.ids = {}
        for home in self.homes:
            with Store(home) as store:
                store.initialize(home.name, "tester")
                self.ids[home.name] = store.identity()["id"]
                store.channel_register("pennant", Store.credential_hash(KEY.encode()), ["slack:"], "test",
                                       routes=["david", "eng", "nobody"])
        self.slack = FakeSlack()
        self.addCleanup(self.slack.close)
        self.config_path = self.base / "pennant.json"
        self.write_config()
        env = {k: v for k, v in os.environ.items() if k != "SYNTHETICS_SESSION_RUN"}
        env["PYTHONPATH"] = str(ROOT)
        self.env = mock.patch.dict(os.environ, env, clear=True)
        self.env.start()
        self.now = [100.0]
        self.slept = []
        self.acks = {}

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def write_config(self, **changes):
        config = dict(v=1, channel="pennant", key_file="pennant.key", bot_token_file="slack-bot.token",
                      state_dir="state", api_base=self.slack.base, timeout=2.0,
                      employees=[dict(home="alpha", employee_id=self.ids["alpha"], name="Ada"),
                                 dict(home="beta", employee_id=self.ids["beta"], name="Bea")],
                      humans={"david": dict(slack_user="U0DAVID", real_name="David Lu")},
                      channels={"eng": "C0ENG"})
        config.update(changes)
        config = {k: v for k, v in config.items() if v is not None}
        self.config_path.write_text(json.dumps(config))

    def bridge(self, instance=None, check=True):
        def sleep(seconds):
            self.slept.append(seconds)
            self.now[0] += seconds
        bridge = pennant.Pennant(pennant.load_config(self.config_path), instance=instance,
                                 clock=lambda: self.now[0], sleep=sleep, check=check)
        real_ack = bridge._ack

        def ack(home, message_id, outcome, receipt=None, retryable=False, detail=None):
            self.acks[message_id] = dict(outcome=outcome, receipt=receipt, retryable=retryable, detail=detail or {})
            return real_ack(home, message_id, outcome, receipt=receipt, retryable=retryable, detail=detail)
        bridge._ack = ack
        return bridge

    def send(self, home, to, body, key):
        with Store(home) as store:
            return store.message_send(to, body, key=key)["id"]

    def state(self, home, message_id):
        with Store(home) as store:
            row = [m for m in store.outbox_list() if m["id"] == message_id][0]
        return row["delivery"], (row.get("channel_states") or {}).get("pennant") or {}

    def cli(self, *args, env=None):
        argv = [sys.executable, "-m", "synthetics", "pennant"] + list(args) + ["--config", str(self.config_path)]
        return subprocess.run(argv, capture_output=True, text=True, timeout=120, env=env, stdin=subprocess.DEVNULL)

    # -- outbound ----------------------------------------------------------------
    def test_each_employee_posts_under_own_name_and_icon_emoji(self):
        a = self.send(self.homes[0], "david", "hello from Ada", "a1")
        b = self.send(self.homes[1], "eng", "hello from Bea", "b1")
        report = self.bridge().cycle()
        self.assertEqual(sorted(d["message_id"] for d in report["delivered"]), sorted([a, b]))
        posts = {p["text"]: p for p in self.slack.posts}
        self.assertEqual(posts["hello from Ada"]["username"], "Ada (Synthetics)")
        self.assertEqual(posts["hello from Ada"]["channel"], "U0DAVID")
        self.assertEqual(posts["hello from Bea"]["username"], "Bea (Synthetics)")
        self.assertEqual(posts["hello from Bea"]["channel"], "C0ENG")
        for post in posts.values():
            self.assertEqual(post["icon_emoji"], pennant.DEFAULT_ICON)
            self.assertNotIn("icon_url", post)
        self.assertTrue(all(c["auth"] == "Bearer " + TOKEN for c in self.slack.calls))
        delivery, channel_state = self.state(self.homes[0], a)
        self.assertEqual(delivery, "delivered")
        self.assertTrue(json.dumps(channel_state).find("slack:U0DAVID:1700000000.") >= 0, channel_state)
        sent = [json.loads(t) for t in (self.base / "state" / "sent" / "alpha.jsonl").read_text().splitlines()]
        self.assertEqual([(r["message_id"], r["channel"]) for r in sent], [(a, "U0DAVID")])
        self.assertTrue(sent[0]["receipt"].startswith("slack:U0DAVID:"))
        self.assertEqual(self.bridge().cycle()["delivered"], [])  # nothing posts twice
        self.assertEqual(len(self.slack.posts), 2)

    def test_explicit_icon_url_is_used_only_when_set(self):
        self.write_config(employees=[dict(home="alpha", employee_id=self.ids["alpha"], name="Ada",
                                          icon_url="https://example.com/ada.png")])
        self.send(self.homes[0], "david", "with url", "u1")
        self.bridge().cycle()
        self.assertEqual(self.slack.posts[0]["icon_url"], "https://example.com/ada.png")
        self.assertNotIn("icon_emoji", self.slack.posts[0])

    def test_one_gate_per_slack_channel_shared_by_every_employee(self):
        self.send(self.homes[0], "eng", "first", "g1")
        self.send(self.homes[1], "eng", "second", "g2")
        self.send(self.homes[1], "david", "elsewhere", "g3")
        self.bridge().cycle()
        self.assertEqual(len(self.slack.posts), 3)
        self.assertEqual(self.slept, [pennant.CHANNEL_GAP])  # only beta's eng post waited, after alpha's

    def test_429_is_a_retryable_failure_and_never_resent(self):
        self.slack.script = [("http", 429, {"Retry-After": "7"})]
        m = self.send(self.homes[0], "eng", "throttled", "r1")
        bridge = self.bridge()
        report = bridge.cycle()
        self.assertEqual([d["message_id"] for d in report["failed"]], [m])
        self.assertEqual(len(self.slack.posts), 1)
        delivery, channel_state = self.state(self.homes[0], m)
        self.assertNotEqual(delivery, "delivered")
        self.assertEqual(self.acks[m], dict(outcome="failed", receipt=None, retryable=True,
                                            detail=dict(error="http_429")))
        self.assertEqual(bridge._next["C0ENG"], self.now[0] + 7.0)
        self.assertEqual(bridge.cycle()["failed"] + bridge.cycle()["delivered"], [])
        self.assertEqual(len(self.slack.posts), 1)  # retry waits for the contract's 60 s, never a blind resend

    def test_ratelimited_error_body_holds_the_channel(self):
        self.slack.script = [("error", "ratelimited")]
        self.send(self.homes[0], "eng", "x", "r2")
        bridge = self.bridge()
        self.assertEqual(len(bridge.cycle()["failed"]), 1)
        self.assertEqual(bridge._next["C0ENG"], self.now[0] + 1.0)

    def test_timeout_is_uncertain_and_not_resent(self):
        self.write_config(timeout=0.3)
        self.slack.script = [("hang", 1.5)]
        m = self.send(self.homes[0], "david", "slow", "t1")
        bridge = self.bridge()
        report = bridge.cycle()
        self.assertEqual([d["message_id"] for d in report["uncertain"]], [m])
        self.assertEqual(bridge.cycle()["delivered"], [])
        self.assertEqual(len(self.slack.posts), 1)
        self.assertEqual(bridge.status()["uncertain"], 1)

    def test_errors_that_may_have_posted_are_uncertain(self):
        for error in ("internal_error", "fatal_error"):
            self.slack.script = [("error", error)]
            m = self.send(self.homes[0], "david", "maybe " + error, "e-" + error)
            report = self.bridge().cycle()
            self.assertEqual([d["message_id"] for d in report["uncertain"]], [m], error)
        self.assertEqual(len(self.slack.posts), 2)

    def test_server_5xx_is_uncertain_and_4xx_fails_final(self):
        self.slack.script = [("http", 503), ("http", 400)]
        m1 = self.send(self.homes[0], "david", "five", "h1")
        report = self.bridge().cycle()
        self.assertEqual([d["message_id"] for d in report["uncertain"]], [m1])
        m2 = self.send(self.homes[1], "david", "four", "h2")
        report = self.bridge().cycle()
        self.assertEqual([d["message_id"] for d in report["failed"]], [m2])
        self.assertEqual((self.acks[m2]["retryable"], self.acks[m2]["detail"]), (False, dict(error="http_400")))
        self.assertEqual(self.acks[m1]["outcome"], "uncertain")

    def test_connection_refused_is_retryable_not_uncertain(self):
        import socket
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()  # nothing listens there now
        self.write_config(api_base="http://127.0.0.1:%d/api" % port)
        m = self.send(self.homes[0], "david", "x", "cr1")
        report = self.bridge().cycle()
        self.assertEqual([d["message_id"] for d in report["failed"]], [m])
        self.assertEqual((self.acks[m]["retryable"], self.acks[m]["detail"]), (True, dict(error="connection_refused")))

    def test_other_slack_error_fails_with_its_code(self):
        self.slack.script = [("error", "not_in_channel")]
        m = self.send(self.homes[0], "eng", "x", "n1")
        self.assertEqual(len(self.bridge().cycle()["failed"]), 1)
        self.assertEqual((self.acks[m]["retryable"], self.acks[m]["detail"]), (False, dict(error="not_in_channel")))
        self.assertIsNone(pennant.off_state(self.base / "state"))

    def test_uncertain_claim_in_the_sent_log_is_reconciled_without_posting(self):
        m = self.send(self.homes[0], "david", "posted then crashed", "c1")
        with Store(self.homes[0]) as store:
            store.channel_claim(KEY.encode(), m, instance="pennant-dead")
        sent = self.base / "state" / "sent"
        sent.mkdir(parents=True)
        (sent / "alpha.jsonl").write_text(json.dumps(dict(message_id=m, receipt="slack:U0DAVID:1.2")) + "\n")
        report = self.bridge(instance="pennant-new").cycle()
        self.assertEqual(report["reconciled"], [dict(home="alpha", message_id=m)])
        self.assertEqual(self.slack.posts, [])
        self.assertEqual(self.state(self.homes[0], m)[0], "delivered")

    def test_uncertain_claim_not_in_the_sent_log_stays_for_the_operator(self):
        m = self.send(self.homes[0], "david", "maybe posted", "c2")
        with Store(self.homes[0]) as store:
            store.channel_claim(KEY.encode(), m, instance="pennant-dead")
        bridge = self.bridge(instance="pennant-new")
        report = bridge.cycle()
        self.assertEqual(report["reconciled"] + report["delivered"], [])
        self.assertEqual(self.slack.posts, [])
        self.assertEqual(bridge.status()["uncertain"], 1)

    def test_status_does_not_take_over_a_live_instance_claims(self):
        m = self.send(self.homes[0], "david", "in flight", "s1")
        with Store(self.homes[0]) as store:
            store.channel_claim(KEY.encode(), m, instance="pennant-live")
        out = self.cli("status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["uncertain"], 0)
        self.assertEqual(self.state(self.homes[0], m)[1].get("state"), "claimed")

    def test_unmapped_address_fails_final_without_posting(self):
        m = self.send(self.homes[0], "nobody", "to no one", "u1")
        report = self.bridge().cycle()
        self.assertEqual([d["message_id"] for d in report["failed"]], [m])
        self.assertEqual(self.slack.posts, [])
        self.assertEqual((self.acks[m]["retryable"], self.acks[m]["detail"]["reason"]), (False, "unmapped_address"))
        self.assertEqual(self.state(self.homes[0], m)[1]["state"], "failed")
        rows = (self.base / "state" / "unrouted.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(rows[0])["message_id"], m)
        self.assertEqual(self.bridge().status()["unrouted"], 1)

    def test_unsupported_kind_is_failed_not_posted(self):
        bridge = self.bridge(check=False)
        acks = []
        bridge._ack = lambda home, message_id, outcome, **kw: acks.append((message_id, outcome, kw))
        outcome = bridge._send(bridge.employees[0], bridge.employees[0]["home"],
                               dict(message_id="message-x", kind="hop", to="david", body="b"))
        self.assertEqual(outcome, "failed")
        self.assertEqual(acks[0][2]["detail"]["reason"], "unsupported_kind")
        self.assertEqual(self.slack.posts, [])

    def test_thread_ts_only_for_a_known_slack_thread_in_the_same_channel(self):
        self.assertEqual(pennant._thread_ts("slack:C0ENG:171.5", "C0ENG"), "171.5")
        self.assertIsNone(pennant._thread_ts("slack:C0OTHER:171.5", "C0ENG"))
        self.assertIsNone(pennant._thread_ts("thread-abc", "C0ENG"))
        self.assertIsNone(pennant._thread_ts("slack:C0ENG:", "C0ENG"))

    # -- off switch ------------------------------------------------------------------
    def test_off_stops_every_claim_and_on_resumes(self):
        m = self.send(self.homes[0], "david", "held", "o1")
        env = dict(os.environ, SYNTHETICS_SESSION_RUN="run-x")
        out = self.cli("off", "--reason", "IT asked", env=env)  # off is allowed even from a session
        self.assertEqual(out.returncode, 0, out.stderr)
        report = self.bridge().cycle()
        self.assertEqual(report["off"], "IT asked")
        self.assertEqual(self.slack.posts, [])
        delivery, channel_state = self.state(self.homes[0], m)
        self.assertEqual(delivery, "pending")
        self.assertNotIn("claimed", json.dumps(channel_state))
        refused = self.cli("on", env=env)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(self.cli("on").returncode, 0)
        self.assertEqual([d["message_id"] for d in self.bridge().cycle()["delivered"]], [m])

    def test_off_between_claim_and_post_posts_nothing(self):
        bridge = self.bridge(check=False)
        acks = []
        bridge._ack = lambda home, message_id, outcome, **kw: acks.append((outcome, kw))
        pennant.set_off(self.base / "state", "now", "test")
        outcome = bridge._send(bridge.employees[0], bridge.employees[0]["home"],
                               dict(message_id="message-y", kind="message", to="david", body="b"))
        self.assertEqual(outcome, "failed")
        self.assertEqual(acks, [("failed", dict(retryable=True, detail=dict(reason="pennant_off")))])
        self.assertEqual(self.slack.posts, [])

    def test_off_stops_the_rest_of_a_home_batch(self):
        self.send(self.homes[0], "david", "one", "b1")
        self.send(self.homes[0], "david", "two", "b2")
        self.slack.script = [("error", "token_revoked")]
        report = self.bridge().cycle()
        self.assertEqual(len(self.slack.posts), 1)
        self.assertEqual(len(report["failed"]), 1)

    def test_dead_token_turns_pennant_off_and_keeps_the_message(self):
        self.slack.script = [("error", "invalid_auth")]
        m = self.send(self.homes[0], "david", "x", "d1")
        bridge = self.bridge()
        report = bridge.cycle()
        self.assertIn("invalid_auth", report["off"])
        self.assertIn("invalid_auth", pennant.off_state(self.base / "state"))
        self.assertEqual((self.acks[m]["outcome"], self.acks[m]["retryable"]), ("failed", True))
        self.send(self.homes[1], "david", "y", "d2")
        bridge.cycle()
        self.assertEqual(len(self.slack.posts), 1)

    # -- start-up guards -------------------------------------------------------------
    def test_name_guard_refuses_a_name_that_copies_a_human(self):
        for name in ("David Lu", "david lu", "David  Lu", "david", "David Lu (Synthetics)"):
            self.write_config(employees=[dict(home="alpha", employee_id=self.ids["alpha"], name=name)])
            with self.assertRaises(pennant.PennantError, msg=name):
                pennant.load_config(self.config_path)
        self.write_config(employees=[dict(home="alpha", employee_id=self.ids["alpha"], name="Ceo")],
                          deny_names=["CEO"])
        with self.assertRaises(pennant.PennantError):
            pennant.load_config(self.config_path)

    def test_two_employees_may_not_share_a_display_name(self):
        self.write_config(employees=[dict(home="alpha", employee_id=self.ids["alpha"], name="Ada"),
                                     dict(home="beta", employee_id=self.ids["beta"], name="ada")])
        with self.assertRaises(pennant.PennantError):
            pennant.load_config(self.config_path)

    def test_suffix_is_required_but_the_word_may_change(self):
        for suffix in ("", "   ", None):
            config = json.loads(self.config_path.read_text())
            config["suffix"] = suffix
            self.config_path.write_text(json.dumps(config))
            with self.assertRaises(pennant.PennantError, msg=repr(suffix)):
                pennant.load_config(self.config_path)
        self.write_config(suffix="Bot")
        self.send(self.homes[0], "david", "x", "sfx")
        self.bridge().cycle()
        self.assertEqual(self.slack.posts[0]["username"], "Ada (Bot)")

    def test_identity_mismatch_refuses_to_start(self):
        self.write_config(employees=[dict(home="alpha", employee_id=self.ids["beta"], name="Ada")])
        with self.assertRaises(pennant.PennantError):
            self.bridge()

    def test_token_file_readable_by_others_or_not_a_bot_token_is_refused(self):
        self.token.chmod(0o640)
        with self.assertRaises(pennant.PennantError):
            self.bridge()
        self.token.chmod(0o600)
        self.token.write_text("xapp-1-not-a-bot-token\n")
        with self.assertRaises(pennant.PennantError):
            self.bridge()

    def test_api_base_must_be_https_unless_local(self):
        self.write_config(api_base="http://slack.example.com/api")
        with self.assertRaises(pennant.PennantError):
            pennant.load_config(self.config_path)
        self.write_config(api_base="https://slack.com/api")
        pennant.load_config(self.config_path)

    # -- CLI and secrets -------------------------------------------------------------
    def test_cli_run_once_sent_and_session_refusal_and_no_token_anywhere(self):
        m = self.send(self.homes[0], "david", "via cli", "cli1")
        self.slack.script = [("ok",), ("error", "token_revoked")]
        out = self.cli("run", "--once")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["delivered"][0]["message_id"], m)
        self.assertEqual(self.slack.calls[0]["method"], "auth.test")
        sent = self.cli("sent", "--employee", "Ada")
        self.assertEqual(json.loads(sent.stdout)[0]["message_id"], m)
        self.send(self.homes[0], "david", "revoked", "cli2")
        out2 = self.cli("run", "--once")
        status = self.cli("status")
        self.assertIn("token_revoked", json.loads(status.stdout)["off"])
        env = dict(os.environ, SYNTHETICS_SESSION_RUN="run-x")
        for command in (("run", "--once"), ("status",), ("sent", "--employee", "Ada")):
            self.assertNotEqual(self.cli(*command, env=env).returncode, 0, command)
        seen = out.stdout + out.stderr + out2.stdout + out2.stderr + status.stdout + status.stderr
        for path in (self.base / "state").rglob("*"):
            if path.is_file():
                seen += path.read_text()
        self.assertNotIn(TOKEN, seen)
        self.assertNotIn("fakeTESTtoken", seen)

    def test_describe_scrubs_tokens(self):
        text = pennant._describe(RuntimeError("boom " + TOKEN + " and xapp-1-A0-abc"))
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("xapp-1-A0-abc", text)


class PennantDocsTests(unittest.TestCase):
    def test_manifest_asks_only_for_the_s2_scopes(self):
        lines = (ROOT / "docs" / "pennant-manifest.yaml").read_text().splitlines()
        start = [i for i, line in enumerate(lines) if line.strip() == "bot:"]
        self.assertEqual(len(start), 1)
        scopes = []
        for line in lines[start[0] + 1:]:
            if not line.strip().startswith("- "):
                break
            scopes.append(line.strip()[2:])
        self.assertEqual(scopes, ["chat:write", "chat:write.customize", "im:history", "channels:history"])
        for value in ("socket_mode_enabled: true", "- message.im", "- message.channels"):
            self.assertIn(value, [line.strip() for line in lines])
        self.assertIn("slack_sdk", (ROOT / "pyproject.toml").read_text())
        self.assertIn("--find-links", (ROOT / "docs" / "pennant.md").read_text())

    def test_it_note_states_the_limits_plainly(self):
        note = " ".join((ROOT / "docs" / "pennant-it.md").read_text().split())
        self.assertIn("Messages already posted can't be guaranteed deletable.", note)
        self.assertIn("connections:write", note)
        self.assertIn("Not requested: `chat:write.public`", note)
        self.assertIn("it can't be removed: Pennant refuses to start without it", note)


if __name__ == "__main__":
    unittest.main()
