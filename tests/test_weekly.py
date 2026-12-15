"""Weekly estimates: fake clock, owner and home only."""
import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import cli
from synthetics.store import Store
from tests.test_cost_why import owner_env

NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
MON = NOW - timedelta(days=6, hours=12)
RULE = dict(version=1, scope="home", executor="all", window=dict(kind="fixed", weekday="mon",
            time="00:00", zone="UTC"), unit="sessions", allowance=100, warn_pct=80, trim_pct=90,
            action="trim_optional", notify="person")


def run(i, at=MON, **kw):
    return dict(dict(id=str(i), started_at=at.isoformat(), status="finished", executor="codex"), **kw)


class Weekly(unittest.TestCase):
    def report(self, rows, now=NOW, **changes):
        from synthetics import weekly
        rule = dict(RULE, **changes)
        weekly.validate(rule)
        return weekly.compute(rows, now, rule)

    def test_allowance_difference(self):
        from synthetics import weekly

        def summary(rows, **kw):
            return weekly.render("A", self.report(rows, **kw), dict(RULE, **kw))

        self.assertIn("\n99 sessions remaining.", summary([run(1)]))
        self.assertIn("Over by 1 session.", summary([run(1), run(2)], allowance=1))
        self.assertIn("\n0.2 USD equivalent remaining.",
                      summary([run(1, cost=0.1)], unit="usd_equivalent", allowance=0.3))
        self.assertIn("0 sessions remaining.", summary([run(1)], allowance=1))
        self.assertIn("Over by 2 sessions.", summary([run(i) for i in range(3)], allowance=1))
        self.assertIn("At most 99 sessions remaining.", summary([run(1, NOW)]))
        self.assertIn("Remaining unknown.", summary([run(1, started_at=None, created_at=MON.isoformat())]))
        tokens = dict(unit="tokens", executor="codex", token_fields=["input"])
        self.assertIn("Remaining unknown.", summary([run(1)], **tokens))
        self.assertIn("At most 80 tokens remaining.",
                      summary([run(1, tokens=dict(input=20)), run(2, status="running")], **tokens))
        self.assertIn("Over by at least 10 tokens.",
                      summary([run(1, tokens=dict(input=110)), run(2)], **tokens))
        self.assertIn("\n0.9 USD equivalent remaining.",
                      summary([run(1, cost=0.1)], unit="usd_equivalent", allowance=1))

    def test_edges(self):
        for count, level in [(79, None), (80, "warn"), (89, "warn"), (90, "trim"), (100, "limit"), (101, "limit")]:
            rows = [run(i) for i in range(count)]
            rows.extend([run(-1, MON - timedelta(microseconds=1)), rows[0]])
            r = self.report(rows)
            self.assertEqual((r["sessions"], r["level"]), (count, level))
        self.assertEqual(self.report([run(1)], MON + timedelta(days=7))["sessions"], 0)

    def test_rolling(self):
        edge = NOW - timedelta(days=7)
        at = edge + timedelta(microseconds=1)
        r = self.report([run(1, edge), run(2, at, status="failed"), run(3, NOW, status="interrupted"),
                         run(4, NOW + timedelta(seconds=1)), run(5, started_at="bad")], window=dict(kind="rolling7d"))
        self.assertEqual((r["sessions"], r["invalid_time"], r["next"]), (2, 2, at + timedelta(days=7)))

    def test_calendar(self):
        for month, day, hour, duration in [(3, 8, 7, 167.5), (11, 1, 5.5, 169)]:
            window = dict(kind="fixed", weekday="sun", time="02:30" if month == 3 else "01:30",
                          zone="America/New_York")
            now = NOW.replace(month=month, day=day)
            r = self.report([], now, window=window)
            self.assertEqual(r["start"], now.replace(hour=0) + timedelta(hours=hour))
            self.assertEqual(r["next"] - r["start"], timedelta(hours=duration))

    def test_cost(self):
        rows = [run(i) for i in range(25)]
        r = self.report(rows, unit="usd_equivalent")
        self.assertEqual((r["value"], r["unknown"], r["level"]), (None, 25, None))
        rows += [run(26, cost=0.1), run(27, cost=0.7), run(28, cost=True), run(29, status="running", cost=4),
                 run(30, cost=-1), run(31, cost=float("inf"))]
        r = self.report(rows, unit="usd_equivalent", allowance=1)
        self.assertEqual((str(r["value"]), r["level"], r["unknown"], r["running"]), ("0.8", "warn", 28, 1))
        r = self.report([run(0, cost=0.79999999)], unit="usd_equivalent", allowance=1)
        self.assertIsNone(r["level"])

    def test_mixed(self):
        config = dict(executor="configured", executor_config=dict(adapter="codex-cli"))
        rows = [run(1), run(2, executor="configured"), run(3, **config, tokens=dict(input=20)),
                run(4, **config, started_at=None, created_at=MON.isoformat(),
                    tokens=dict(input=40, cached_input=30, output=50))]
        r = self.report(rows, executor="configured:codex-cli", unit="tokens", token_fields=["input", "output"])
        self.assertEqual((r["value"], r["unknown"], r["estimated"], r["excluded"], r["unclassified"]),
                         (90, 1, 1, 1, 1))
        self.assertEqual(self.report(rows)["sessions"], 4)

    def test_validation(self):
        for fields in [["input", "cached_input"], ["reasoning_output", "output"], ["cache_write"],
                       ["input", "input"], [], ["bogus"]]:
            with self.assertRaises(ValueError):
                self.report([], executor="codex", unit="tokens", token_fields=fields)
        for bad in [dict(extra=1), dict(version=True), dict(allowance=True), dict(allowance=1.1),
                    dict(warn_pct=90), dict(trim_pct=100), dict(unit="tokens", token_fields=["input"]),
                    dict(window=dict(RULE["window"], zone="No/Such")), dict(window=dict(RULE["window"], time="24:00"))]:
            with self.assertRaises(ValueError):
                self.report([], **bad)


class Commands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "fake"
        self.file = self.home.parent / "rule"
        self.file.write_text(json.dumps(RULE))
        with Store(self.home) as s:
            s.initialize("Nobody", "test")
            s.channel_register("fake", "a" * 64, ["fake:"], "test", ["person", "other"])
            (self.home / "humans.json").write_text('{"default_human":"person"}')
            event = s.run_begin(event_ids=[])
            s.run_finish(event["id"], "SECRET", tokens={"cached_input": 5})

    def call(self, *flags, session=False, ok=True):
        out, err = io.StringIO(), io.StringIO()
        env = owner_env()
        if session:
            env["SYNTHETICS_SESSION_RUN"] = "bogus"
        with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(self.home), "usage", *map(str, flags)])
        self.assertEqual(code == 0, ok, err.getvalue())
        return out.getvalue() if ok else err.getvalue()

    def test_off(self):
        with Store(self.home) as s:
            expected = json.dumps(cli._usage_view(s, 7), ensure_ascii=False, indent=2) + "\n"
        self.assertEqual(self.call(), expected)
        with mock.patch("synthetics.weekly.now", return_value=NOW), mock.patch("synthetics.weekly.local_zone",
                                                                             return_value=timezone.utc):
            plain = self.call("--weekly")
        for word in ("2026-12-07", "2026-12-14", "sessions", "USD", "Nobody"):
            self.assertIn(word, plain)
        for word in ("run-", "SECRET", "_", "warning", "trim", "allowance"):
            self.assertNotIn(word, plain)

    def test_control(self):
        path = self.home / "weekly.json"
        self.assertIn("100", self.call("--weekly", "--preview", self.file))
        self.assertFalse(path.exists())
        self.call("--install-weekly", self.file)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIn("weekly", json.loads(self.call()))
        with Store(self.home) as s:
            audit = [a["data"] for a in s.audit_list() if a["action"] == "weekly.install"]
            self.assertEqual(audit, [{"sha256": hashlib.sha256(self.file.read_bytes()).hexdigest()}])
            self.assertFalse(s._all("messages"))
        for text in [json.dumps(dict(RULE, notify="other")), '{"scope":"x",' + json.dumps(RULE)[1:]]:
            self.file.write_text(text)
            self.call("--install-weekly", self.file, ok=False)
            self.assertEqual(json.loads(path.read_text()), RULE)
        path.write_text("BROKEN")
        self.assertIn("invalid", self.call("--weekly"))
        self.assertIn("invalid", self.call())
        self.call("--clear-weekly")
        self.assertFalse(path.exists())

    def test_refuse(self):
        for args in [("--weekly",), ("--install-weekly", self.file), ("--clear-weekly",)]:
            self.assertIn("owner-only", self.call(*args, session=True, ok=False))
        self.call("--all-homes", "--weekly", ok=False)
        self.call("--preview", self.file, ok=False)

    def test_local_monday_and_sparse_tokens(self):
        from synthetics import weekly
        with mock.patch.dict(os.environ, {"TZ": "America/New_York"}):
            at = MON + timedelta(hours=5)
            data = weekly.compute([run(1, MON), run(2, at, tokens={"cached_input": 5}),
                                   run(3, at, status="running")], at)
        plain = weekly.render("Nobody", data, None)
        self.assertIn("2026-12-07 00:00:00-05:00", plain)
        self.assertIn("2 sessions (1 still running)", plain)
        self.assertIn("Cached input tokens: at least 5", plain)
        self.assertNotIn("_", plain)
        self.assertIn("unknown (1 unmeasured)", plain)

    def test_missing_owner_route_and_invalid_on_disk(self):
        path = self.home / "weekly.json"
        with Store(self.home) as s:
            s.channel_register("fake", "a" * 64, ["fake:"], "test", [])
        self.call("--install-weekly", self.file, ok=False)
        self.assertFalse(path.exists())
        for bad in ['{"x":' + '[' * 2000, json.dumps(RULE).replace('100', '1e9999999'), json.dumps(RULE)]:
            path.write_text(bad)
            self.assertIn("invalid", self.call("--weekly"))
        path.unlink()
        path.symlink_to(self.file)
        self.assertIn("invalid", self.call("--weekly"))
        self.call("--clear-weekly")
        self.assertTrue(self.file.is_file())
