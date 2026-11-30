"""#144: one owner notice per expired Claude sign-in per recipient, across the homes of one roster root (Codex GO
event-0c55a0e1: per recipient, resume deduped too, failed resume neither sends nor closes, host wording, each home
keeps its own paused state). Fail-first on a9e9ca47. The 401 shape is SYNTHETIC (as #138)."""

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import authority, runtime, sharedstatus
from synthetics.brain import ProviderUnavailable
from synthetics.engine import Engine, ProviderStep
from synthetics.store import Store
from tests.humans_fixture import write_host_humans
from tests.test_i138_auth import auth
from tests.test_i98_engine import Seq, baseline, iso

ENTRY = "has expired"
ESCALATE = "still not been renewed"
RESUME = "accepted sessions again"
ENDED = "without a provider refusal"
TODAY = (("internal-maintainer", "codex-manager"), ("manager", "david"), ("noteling-manager", "david"),
         ("rowan", "quill"))  # logs/notify-per-home-run1.txt, 11-30


def marker_dir(root):
    return Path(root) / "provider"


class Host(unittest.TestCase):
    """Several homes side by side under one roster root (one with company/), as on this Mac."""

    roster_root = True

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        if self.roster_root:
            (self.root / "company").mkdir()
        self.homes = {}
        self.ids = {}

    def home(self, name):
        if name not in self.homes:
            home = self.root / name
            home.mkdir()
            write_host_humans(home)
            with Store(home) as store:
                self.ids[name] = store.initialize(name, "employee")["id"]
                run = store.run_begin()
                store.run_finish(run["id"], "welcomed", cost=0.0)
            self.homes[name] = home
        return self.homes[name]

    def engine(self, name, script, notify="codex-manager", **kwargs):
        home = self.home(name)
        with Store(home) as store:
            store.feed("david", "please do the thing %d" % time.monotonic_ns())
        engine = Engine(home, Seq(script), limit_notify=notify, **kwargs)
        engine.name = name
        return engine

    def step(self, engine):
        with Store(engine.home) as store:
            store.feed("david", "again %d" % time.monotonic_ns())
        row = self.row(engine)
        if row is not None:  # the pause's next try is due
            row["next_try_at"] = iso(datetime.now(timezone.utc) - timedelta(seconds=1))
            with Store(engine.home) as store:
                engine._provider_pause_write(store, row, "test.aged", {})
        return engine._step()

    def row(self, engine):
        with Store(engine.home) as store:
            return engine._provider_pause_read(store)

    def outbox(self, words=None, names=None):
        out = []
        for name, home in sorted(self.homes.items()):
            if names is not None and name not in names:
                continue
            with Store(home) as store:
                out += [dict(m, home=name) for m in store.outbox_list()
                        if words is None or words in m["body"]]
        return out

    def marker(self):
        return json.loads((marker_dir(self.root) / "auth.json").read_text(encoding="utf-8"))

    def edit_marker(self, **changes):
        state = self.marker()
        state.update(changes)
        (marker_dir(self.root) / "auth.json").write_text(json.dumps(state), encoding="utf-8")

    def ago(self, **delta):
        return iso(datetime.now(timezone.utc) - timedelta(**delta))


class T1OneEntryPerRecipient(Host):
    def test_t1_two_homes_same_recipient_one_entry(self):
        a = self.engine("a", [auth()] * 3)
        b = self.engine("b", [auth()] * 3)
        for engine in (a, b, a, b):
            self.assertIsInstance(self.step(engine), ProviderStep)
        entry = self.outbox(ENTRY)
        self.assertEqual(len(entry), 1)
        self.assertEqual((entry[0]["home"], entry[0]["to"]), ("a", "codex-manager"))
        self.assertEqual(self.outbox(names=["b"]), [])  # b sends nothing at all, not even the quota-style text
        self.assertEqual(len(self.outbox()), 1)
        row = self.row(b)
        self.assertTrue(row["auth_told"])
        self.assertEqual(row["auth_told_by"], "a")
        self.assertEqual(row["auth_episode"], self.row(a)["auth_episode"])
        # A1: the notice is about the Mac, not one employee's sign-in
        lead = entry[0]["body"].split("\n")[0]
        self.assertEqual(lead, "Synthetics: the Claude sign-in on this Mac has expired; all employees here are "
                               "paused. Someone needs to sign in again. Work resumes by itself within an hour "
                               "after that.")
        self.assertNotIn(str(self.homes["a"]), lead)
        # A2: the quiet home still shows its own pause, unchanged
        for engine in (a, b):
            with Store(engine.home) as store:
                self.assertEqual(engine.pause_state(store)["kind"], "auth")
            paused = sharedstatus.read(engine.home)["session"]["paused"]
            self.assertEqual((paused["reason"], paused["kind"]), ("provider_unavailable", "auth"))
            self.assertNotIn("auth_told_by", paused)

    def test_t1_a3_messages_per_expiry_on_todays_four_homes(self):
        """A3, measured: one expiry on today's 4 homes, entry + escalation + resume per recipient."""
        engines = [self.engine(name, [auth(), auth(), None], notify=notify) for name, notify in TODAY]
        for engine in engines:
            self.step(engine)
        self.edit_marker(since=self.ago(hours=12, minutes=6))
        for engine in engines:
            row = self.row(engine)
            row["auth_since"] = self.ago(hours=12, minutes=6)
            with Store(engine.home) as store:
                engine._provider_pause_write(store, row, "test.aged", {})
            self.step(engine)
        for engine in engines:
            self.assertEqual(self.step(engine)["status"], "finished")
        counts = tuple(len(self.outbox(words)) for words in (ENTRY, ESCALATE, RESUME))
        print("\nA3 one expiry, 4 homes (#144): entry+escalation+resume = %d+%d+%d" % counts, file=sys.stderr)
        self.assertEqual(counts, (3, 3, 3))
        self.assertEqual(len(self.outbox()), 9)  # nothing else either
        self.assertEqual(sorted(m["to"] for m in self.outbox(ENTRY)), ["codex-manager", "david", "quill"])


class T1PerHomeBaseline(Host):
    """A3 baseline: the same 4 homes NOT under a roster root keep the per-home messages (as before #144)."""

    roster_root = False

    def test_a3_baseline_per_home(self):
        engines = [self.engine(name, [auth(), auth(), None], notify=notify) for name, notify in TODAY]
        for engine in engines:
            self.step(engine)
        for engine in engines:
            row = self.row(engine)
            row["auth_since"] = self.ago(hours=12, minutes=6)
            with Store(engine.home) as store:
                engine._provider_pause_write(store, row, "test.aged", {})
            self.step(engine)
        for engine in engines:
            self.step(engine)
        counts = tuple(len(self.outbox(words)) for words in (ENTRY, ESCALATE, RESUME))
        print("\nA3 baseline, per home (no roster root): %d+%d+%d" % counts, file=sys.stderr)
        self.assertEqual(counts, (4, 4, 4))
        self.assertEqual(len(self.outbox()), 12)
        self.assertFalse(marker_dir(self.root).exists())


class T2Recipients(Host):
    def test_t2_different_recipients_each_hear_once(self):
        a = self.engine("a", [auth()] * 2, notify="codex-manager")
        b = self.engine("b", [auth()] * 2, notify="quill")
        for engine in (a, b, a, b):
            self.step(engine)
        self.assertEqual(sorted(m["to"] for m in self.outbox(ENTRY)), ["codex-manager", "quill"])

    def test_t2_recipient_is_canonical_through_the_company_roster(self):
        a = self.home("a")
        boss = self.ids["a"]
        env = {k: v for k, v in os.environ.items() if k not in (authority.SESSION_ENV, authority.HOME_ENV)}
        from synthetics.cli import main
        for argv in (["put", boss, "--name", "Boss", "--kind", "employee"], ["alias", boss, "chief"]):
            with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["--home", str(a), "roster", "company", *argv, "--by", "operator",
                                       "--source", "test"]), 0)
        first = self.engine("a", [auth()], notify="chief")
        second = self.engine("b", [auth()], notify=boss)
        self.step(first)
        self.step(second)
        self.assertEqual(len(self.outbox(ENTRY)), 1)
        self.assertEqual(self.row(second)["auth_told_by"], "a")


class T3Escalation(Host):
    def test_t3_one_escalation_per_recipient_from_episode_since(self):
        a = self.engine("a", [auth()] * 4)
        a_first = self.step(a)
        self.assertIsInstance(a_first, ProviderStep)
        self.edit_marker(since=self.ago(hours=12, minutes=1))
        # b's own pause is brand new, but the episode is 12 h old: b's first try finds the entry already told
        # by a and the escalation due, so b sends the escalation (and no entry)
        b = self.engine("b", [auth()] * 4)
        self.step(b)
        self.assertEqual(self.row(b)["auth_told_by"], "a")
        escalations = self.outbox(ESCALATE)
        self.assertEqual(len(escalations), 1)
        self.assertEqual(escalations[0]["home"], "b")
        lead = escalations[0]["body"].split("\n")[0]
        self.assertTrue(lead.startswith("Synthetics: the Claude sign-in on this Mac has still not been renewed "
                                        "after 12 hours"), lead)
        self.assertIn("2 employee home(s) on this Mac paused", lead)
        self.assertIn("sign in again", lead)
        # a, whose own auth_since is also past 12 h, stays quiet: b already escalated to the same recipient
        row = self.row(a)
        row["auth_since"] = self.ago(hours=13)
        with Store(a.home) as store:
            a._provider_pause_write(store, row, "test.aged", {})
        self.step(a)
        self.step(a)
        self.assertEqual(len(self.outbox(ESCALATE)), 1)
        self.assertEqual(self.row(a)["auth_escalated_by"], "b")
        self.assertEqual(len(self.outbox(ENTRY)), 1)

    def test_t3_not_before_episode_12h_even_if_home_since_is_older(self):
        a = self.engine("a", [auth()] * 3)
        self.step(a)
        row = self.row(a)
        row["auth_since"] = self.ago(hours=13)
        with Store(a.home) as store:
            a._provider_pause_write(store, row, "test.aged", {})
        self.edit_marker(since=self.ago(hours=11))
        self.step(a)
        self.assertEqual(self.outbox(ESCALATE), [])


class T4Stale(Host):
    def test_t4_stale_marker_does_not_silence_a_new_expiry(self):
        a = self.engine("a", [auth()])
        self.step(a)
        old = self.marker()["episode"]
        self.edit_marker(updated_at=self.ago(hours=3))
        b = self.engine("b", [auth()])
        self.step(b)
        self.assertEqual(len(self.outbox(ENTRY)), 2)
        self.assertNotEqual(self.marker()["episode"], old)

    def test_t4_fresh_marker_is_kept(self):
        a = self.engine("a", [auth()])
        self.step(a)
        self.edit_marker(updated_at=self.ago(minutes=110))
        b = self.engine("b", [auth()])
        self.step(b)
        self.assertEqual(len(self.outbox(ENTRY)), 1)


class T5Closed(Host):
    def test_t5_finished_resume_closes_the_episode_and_resume_is_sent_once(self):
        a = self.engine("a", [auth(), None, auth()])
        b = self.engine("b", [auth(), None])
        self.step(a)
        self.step(b)
        self.assertEqual(self.step(a)["status"], "finished")
        self.assertTrue(self.marker()["closed_at"])
        self.assertEqual(self.step(b)["status"], "finished")
        resumes = self.outbox(RESUME)
        self.assertEqual(len(resumes), 1)
        self.assertEqual(resumes[0]["home"], "a")
        self.assertTrue(resumes[0]["body"].startswith("Synthetics: the model provider accepted sessions again at "))
        self.assertIn("the Claude sign-in on this Mac works again, and all employees here resume", resumes[0]["body"])
        self.assertIsNone(self.row(b))
        # a new expiry after the close is told again
        self.step(a)
        self.assertEqual(len(self.outbox(ENTRY)), 2)


class T6FailOpen(Host):
    def test_t6_corrupt_marker_sends_per_home(self):
        marker_dir(self.root).mkdir(mode=0o700)
        (marker_dir(self.root) / "auth.json").write_text("{not json", encoding="utf-8")
        updates = []
        a = self.engine("a", [auth()], on_update=updates.append)
        b = self.engine("b", [auth()])
        self.step(a)
        self.step(b)
        self.assertEqual(len(self.outbox(ENTRY)), 2)
        self.assertIn("auth_marker_error", [u.get("type") for u in updates])
        self.assertNotIn("auth_episode", self.row(a))

    def test_t6_unwritable_marker_dir_sends_per_home(self):
        marker_dir(self.root).mkdir(mode=0o500)
        self.addCleanup(os.chmod, marker_dir(self.root), 0o700)
        a = self.engine("a", [auth()])
        b = self.engine("b", [auth()])
        self.step(a)
        self.step(b)
        self.assertEqual(len(self.outbox(ENTRY)), 2)


class T7FailedResume(Host):
    def test_t7_failed_resume_neither_sends_nor_closes(self):
        from synthetics.brain import BrainError
        a = self.engine("a", [auth(), BrainError("own failure")])
        b = self.engine("b", [auth(), auth(), None])
        self.step(a)
        self.step(b)
        failed = None
        with self.assertRaises(BrainError):
            failed = self.step(a)
        self.assertIsNone(failed)
        self.assertIsNone(self.row(a))  # a's own pause ended (D5), as before
        self.assertIsNone(self.marker()["closed_at"])
        self.assertEqual(self.outbox(ENDED), [])
        self.assertEqual(self.outbox(RESUME), [])
        self.step(b)  # still the same open episode: quiet
        c = self.engine("c", [auth()])
        self.step(c)
        self.assertEqual(len(self.outbox(ENTRY)), 1)
        self.assertEqual(self.step(b)["status"], "finished")
        self.assertEqual(len(self.outbox(RESUME)), 1)


RACER = textwrap.dedent("""
    import json, os, sys, time
    sys.path.insert(0, sys.argv[1])
    from datetime import datetime, timezone
    from synthetics import authmark
    print(json.dumps({"module": authmark.__file__}), flush=True)
    authmark._hook = lambda: time.sleep(0.3)
    go = sys.argv[3] + "/go"
    while not os.path.exists(go):
        time.sleep(0.005)
    r = authmark.refused(sys.argv[2], sys.argv[2] + "/" + sys.argv[4], "codex-manager",
                         datetime.now(timezone.utc), True, True)
    print(json.dumps(r), flush=True)
""")


class T8Race(Host):
    def test_t8_two_processes_race_one_tell(self):
        tree = str(Path(__file__).resolve().parent.parent)
        for round_ in range(3):
            with self.subTest(round=round_):
                root = self.root / ("r%d" % round_)
                (root / "company").mkdir(parents=True)
                sync = root / "sync"
                sync.mkdir()
                procs = [subprocess.Popen([sys.executable, "-I", "-c", RACER, tree, str(root), str(sync), name],
                                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                         for name in ("x", "y")]
                for proc in procs:  # both imported and waiting
                    first = json.loads(proc.stdout.readline())
                    self.assertTrue(first["module"].startswith(tree), first)
                (sync / "go").write_text("")
                results = []
                for proc in procs:
                    out, err = proc.communicate(timeout=30)
                    self.assertEqual(proc.returncode, 0, err)
                    results.append(json.loads(out.strip().splitlines()[-1]))
                self.assertEqual(sorted(r["tell"] for r in results), [False, True])
                self.assertEqual(len({r["episode"] for r in results}), 1)
                told_by = [r["told_by"] for r in results if not r["tell"]]
                self.assertIn(told_by[0], ("x", "y"))


class T9MarkerContents(Host):
    def test_t9_marker_keys_and_modes(self):
        a = self.engine("a", [auth("Invalid API key SECRETWORD")])
        self.step(a)
        raw = (marker_dir(self.root) / "auth.json").read_text(encoding="utf-8")
        self.assertNotIn("SECRETWORD", raw)
        self.assertNotIn("Invalid API key", raw)
        state = json.loads(raw)
        self.assertEqual(sorted(state), sorted(("episode", "since", "updated_at", "closed_at", "homes", "told",
                                                "escalated", "resumed")))
        self.assertEqual(sorted(state["told"]["codex-manager"]), ["at", "home"])
        self.assertEqual(stat.S_IMODE(os.stat(marker_dir(self.root)).st_mode), 0o700)
        for name in ("auth.json", "auth.lock"):
            self.assertEqual(stat.S_IMODE(os.stat(marker_dir(self.root) / name).st_mode), 0o600, name)
        self.assertEqual(sorted(p.name for p in marker_dir(self.root).iterdir()), ["auth.json", "auth.lock"])


class T10Probation(Host):
    def test_t10_auth_in_probation_writes_no_marker(self):
        home = self.home("a")
        pid = [6100]

        def controller():
            pid[0] += 1
            c = runtime.Controller(home, baseline(), label="com.synthetics.worker.i144test",
                                   restarter=lambda label: None, mode="kickstart", argv=["synthetics", "serve"],
                                   pid=pid[0], clock=lambda: 1000.0)
            with Store(home) as store:
                c.start(store)
            return c

        first = controller()
        with Store(home) as store:
            run = store.run_begin(event_ids=[])
        with Store(home, run_id=run["id"]) as store:
            store.runtime_restart("i144 probation", "k-i144", settings={"timeout": 300})
        with Store(home) as store:
            store.run_finish(run["id"], "requested")
            first.idle(store, failure_paused=False)
        second = controller()
        self.assertIsNotNone(second.probation)
        a = self.engine("a", [auth()], runtime=second)
        with self.assertRaises(ProviderUnavailable):
            a._step()
        self.assertFalse(marker_dir(self.root).exists())
        self.assertEqual(self.outbox(ENTRY), [])


if __name__ == "__main__":
    unittest.main()
