"""A1-lite: floor_show, the meeting tool that moves our own demo page (P0 r0 sha 0392c535, Codex GO 12-08 01:01Z
Q1-Q3 + A1-A4). Journal-only: one `show {id, step, grant}` line (speaker floor) under the journal lock; the page is
moved by a kit watcher outside the engine. The owner's demo grant in countersign.json is read, never spent.
Temp homes, fake sessions; no model. Fail-first on fda5ac3."""

import io
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from synthetics import click, countersign, deskhand, floortools, glance, mcp
from synthetics import floorjournal as fj
from synthetics.floormeeting import LineError, Meeting
from synthetics.floorsession import MEETING_BLOCK, journal_tail
from synthetics.store import Store
from tests import test_mtg_f3_gate as f3   # module import: its Base is not collected here

STEPS = ["Next: what I do", "Next: how I act in the world", "Next: how you stay in control", "Next: what comes next"]
GRANT = "demo-0123456789ab-reh"


def stamp(delta):
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def grant(gid=GRANT, names=STEPS, until=timedelta(days=3), host="127.0.0.1", uses=12):
    return {"id": gid, "kind": "click", "host": host, "names": list(names), "until": stamp(until), "max_uses": uses}


def write_grants(home, *grants):
    Path(home, countersign.GRANTS_FILE).write_text(json.dumps({"grants": list(grants)}), encoding="utf-8")


class Fake:
    def __init__(self):
        self.turns, self.cancelled = [], []

    def submit(self, turn):
        self.turns.append(turn)

    def cancel(self, ask_id):
        self.cancelled.append(ask_id)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "manager"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Codex", "manager")
        self.m = Meeting(self.home, "m1", Fake())
        self.m.begin(started_by="david")
        write_grants(self.home, grant())

    def ask(self, ask_id):
        self.m.handle({"type": "ask", "id": ask_id, "rev": 1, "question": "Walk us through it"})

    def show(self, ask_id, step, home=None):
        return floortools.call(home or self.home, "m1", "floor_show", {"ask": ask_id, "step": step}, store=self.store)

    def shows(self):
        return [l for l in fj.lines(self.home, "m1") if l["op"] == "show"]

    def audits(self):
        rows = self.store.db.execute("SELECT action, record_id, data FROM audit WHERE action='floor.show' "
                                     "ORDER BY seq").fetchall()
        return [json.loads(r["data"]) for r in rows]


class T1ToolSet(unittest.TestCase):
    def test_meeting_tools_include_floor_show_and_no_act_tool(self):
        self.assertIn("floor_show", floortools.MEETING_TOOLS)
        self.assertIn("floor_show", {t["name"] for t in floortools.filter_tools(mcp.TOOLS + floortools.TOOLS)})
        for banned in sorted(click.NAMES | glance.NAMES | deskhand.NAMES | {"Bash", "page_read", "work_put"}):
            self.assertNotIn(banned, floortools.MEETING_TOOLS, banned)

    def test_floor_show_is_never_offered_outside_a_meeting(self):
        with tempfile.TemporaryDirectory() as tmp:
            with Store(Path(tmp) / "v") as store:
                store.initialize("V", "r")
                server = mcp.Server(store)
                self.assertNotIn("floor_show", {t["name"] for t in server.tools()})
                with self.assertRaisesRegex(ValueError, "Unknown tool"):
                    server.call("floor_show", {"ask": "a1", "step": 1})

    def test_schema_needs_ask_and_integer_step(self):
        tool = [t for t in floortools.TOOLS if t["name"] == "floor_show"][0]
        self.assertEqual(tool["inputSchema"]["required"], ["ask", "step"])
        self.assertEqual(tool["inputSchema"]["properties"]["step"]["type"], "integer")


class T2Prompt(unittest.TestCase):
    def test_meeting_block_names_floor_show_and_the_before_rule(self):
        self.assertIn("floor_show", MEETING_BLOCK)
        self.assertIn("immediately BEFORE you speak", MEETING_BLOCK)
        self.assertIn("never to go back", MEETING_BLOCK)
        self.assertIn("keep talking", MEETING_BLOCK)


class T3Order(Base):
    def test_moves_repeats_never_back_never_skips(self):
        self.ask("a1")
        self.assertEqual(self.show("a1", 1)["moved"], True)
        self.assertEqual(self.show("a1", 2)["step"], 2)
        self.assertTrue(self.show("a1", 3)["moved"])
        again = self.show("a1", 2)
        self.assertEqual((again["moved"], again.get("repeat"), again["shown"]), (False, True, 3))
        self.assertTrue(again["say"].startswith("repeat:"))
        self.assertTrue(self.show("a1", 1).get("repeat"))          # never back
        skip = self.show("a1", 5)
        self.assertEqual((skip["moved"], skip["refused"]), (False, "out_of_order"))
        self.assertEqual([(l["step"], l["grant"], l["id"], l["speaker"]) for l in self.shows()],
                         [(1, GRANT, "a1", fj.FLOOR), (2, GRANT, "a1", fj.FLOOR), (3, GRANT, "a1", fj.FLOOR)])

    def test_step_past_the_grant_is_refused(self):
        write_grants(self.home, grant(names=STEPS[:2]))
        self.ask("a1")
        self.show("a1", 1)
        self.show("a1", 2)
        self.assertEqual(self.show("a1", 3)["refused"], "out_of_order")
        self.assertEqual(len(self.shows()), 2)

    def test_first_show_must_be_step_one(self):
        self.ask("a1")
        self.assertEqual(self.show("a1", 2)["refused"], "out_of_order")
        self.assertEqual(self.shows(), [])

    def test_bad_step_is_an_argument_error(self):
        self.ask("a1")
        for bad in (0, -1, True, "1", 1.0, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.show("a1", bad)
        self.assertEqual(self.shows(), [])


class T4CancelAfterShow(Base):
    def test_cancel_after_show_keeps_the_page_and_the_reask_is_a_repeat(self):
        self.ask("a1")
        self.assertTrue(self.show("a1", 1)["moved"])
        self.m.handle({"type": "cancel", "id": "a1"})
        self.assertEqual(self.show("a1", 2)["refused"], "no_open_ask")      # cancelled ask: no more shows
        self.ask("a2")
        self.assertTrue(self.show("a2", 1).get("repeat"))                   # no second line, no double move
        self.assertTrue(self.show("a2", 2)["moved"])
        self.assertEqual([(l["step"], l["id"]) for l in self.shows()], [(1, "a1"), (2, "a2")])

    def test_restart_tail_says_which_step_was_shown(self):
        self.ask("a1")
        self.show("a1", 1)
        self.assertIn("show a1: you showed step 1", journal_tail(self.home, "m1"))


class T5Refusals(Base):
    def test_no_open_ask(self):
        self.assertEqual(self.show("a1", 1)["refused"], "no_open_ask")      # never asked
        self.ask("a1")
        self.m.finish("a1", "done")
        self.assertEqual(self.show("a1", 1)["refused"], "no_open_ask")      # answered
        self.assertEqual(self.shows(), [])

    def test_after_end(self):
        self.ask("a1")
        self.m.end()
        self.m.close("end")
        self.assertEqual(self.show("a1", 1)["refused"], "ended")
        self.assertEqual(self.shows(), [])

    def assert_no_grant(self, reason):
        self.ask("a1")
        out = self.show("a1", 1)
        self.assertEqual((out["moved"], out["refused"], out["reason"]), (False, "no_grant", reason))
        self.assertEqual(out["say"], "no_grant: keep talking, the page won't move")      # A2
        self.assertEqual(self.shows(), [])

    def test_no_grants_file(self):
        os.unlink(str(self.home / countersign.GRANTS_FILE))
        self.assert_no_grant("none")

    def test_only_non_demo_grants(self):
        write_grants(self.home, grant(gid="fixture-local", names=["Save for later"]),
                     grant(gid="demo-x-reh", host="the-internet.herokuapp.com"))
        self.assert_no_grant("none")

    def test_two_demo_grants(self):
        write_grants(self.home, grant(), grant(gid="demo-0123456789ab-live"))
        self.assert_no_grant("many_demo")

    def test_expired_demo_grant(self):
        write_grants(self.home, grant(until=timedelta(minutes=-1)))
        self.assert_no_grant("expired")

    def test_invalid_grants_file(self):
        Path(self.home, countersign.GRANTS_FILE).write_text("{", encoding="utf-8")
        self.assert_no_grant("grants_file_invalid")

    def test_every_refusal_says_keep_talking(self):
        for code, text in floortools.SAY.items():
            self.assertTrue(text.startswith(code + ":"), code)
            self.assertIn("keep talking" if code not in ("ended",) else "won't move", text)


class T6GrantNotSpentAudit(Base):
    def test_uses_unchanged_and_one_audit_row_per_call(self):
        before = countersign.grant_uses(self.store, GRANT)
        self.ask("a1")
        results = [self.show("a1", 1), self.show("a1", 1), self.show("a1", 3), self.show("zz", 2)]
        os.unlink(str(self.home / countersign.GRANTS_FILE))
        results.append(self.show("a1", 2))
        self.assertEqual(countersign.grant_uses(self.store, GRANT), before)
        rows = self.audits()
        self.assertEqual([(r["step"], r["result"], r["grant"]) for r in rows],
                         [(1, "moved", GRANT), (1, "repeat", GRANT), (3, "out_of_order", GRANT),
                          (2, "no_open_ask", GRANT), (2, "no_grant", None)])
        self.assertEqual(rows[-1]["reason"], "none")
        self.assertEqual({r["meeting"] for r in rows}, {"m1"})
        self.assertNotIn("Walk us through it", json.dumps(rows))               # never text in audit

    def test_no_new_home_file_or_dir(self):
        """A3: a show writes only the meeting journal (and the audit row in the store)."""
        self.ask("a1")
        before = sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*"))
        self.show("a1", 1)
        self.show("a1", 1)
        self.show("a1", 9)
        after = sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*"))
        self.assertEqual(after, before)


class T7Concurrency(Base):
    def test_two_shows_of_one_step_write_one_line(self):
        self.ask("a1")
        for step in range(1, 5):
            gate = threading.Barrier(4)
            out = []

            def one(step=step):
                gate.wait()
                out.append(floortools.call(self.home, "m1", "floor_show", {"ask": "a1", "step": step}))

            threads = [threading.Thread(target=one) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(sum(1 for o in out if o["moved"]), 1, out)
            self.assertEqual(sum(1 for o in out if o.get("repeat")), 3, out)
        self.assertEqual([l["step"] for l in self.shows()], [1, 2, 3, 4])


class T8Server(unittest.TestCase):
    """Through mcp.Server for a real meeting run: offered, callable, audited in the meeting home's store."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "manager"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.store.initialize("Codex", "manager")
        self.store.meeting_begin("m1", "stand")
        hold = self.store.meeting_attach("m1")
        self.run = self.store.meeting_run_begin("m1", hold["token"])
        self.bound = Store(self.home, run_id=self.run["id"])
        self.addCleanup(self.bound.close)
        self.server = mcp.Server(self.bound, run_id=self.run["id"])
        self.meeting = Meeting(self.home, "m1", Fake())
        self.meeting.begin()
        write_grants(self.home, grant())

    def test_meeting_run_lists_and_calls_floor_show(self):
        listed = self.server.respond({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        self.assertIn("floor_show", {t["name"] for t in listed})
        self.meeting.handle({"type": "ask", "id": "a1", "rev": 0, "question": "q"})
        out = self.server.call("floor_show", {"ask": "a1", "step": 1})
        self.assertEqual((out["moved"], out["step"], out["meeting"]), (True, 1, "m1"))
        rows = self.store.db.execute("SELECT data FROM audit WHERE action='floor.show'").fetchall()
        self.assertEqual([json.loads(r["data"])["result"] for r in rows], ["moved"])
        for name in sorted(click.NAMES | deskhand.NAMES):
            with self.assertRaisesRegex(ValueError, "Unknown tool", msg=name):
                self.server.call(name, {})


class ShowSession(f3.PromiseSession):
    """A1 (E5 by test): before answering, shows the steps the question names (SHOW=1,2) through the real tool."""

    def submit(self, ask):
        if "SHOW=" in ask["question"]:
            steps = [int(s) for s in ask["question"].split("SHOW=", 1)[1].split()[0].split(",")]
            with Store(self.home) as store:
                for step in steps:
                    floortools.call(self.home, self.meeting, "floor_show", {"ask": ask["id"], "step": step},
                                    store=store)
        super().submit(ask)


class A1WrapUnchanged(f3.Base):
    def test_show_lines_pass_wrap_accept_summary_and_verify(self):
        write_grants(self.home, grant())
        lines = [dict(type="heard", seq=1, text="show us the demo"),
                 dict(type="ask", id="a1", rev=1, question="SHOW=1 what you do"),
                 dict(type="ask", id="a2", rev=2, question="SHOW=2,2 PROMISE notes?"),
                 dict(type="end")]
        begin = dict(type="begin", meeting="m1", goal="Demo", started_by="david")
        stdin = io.StringIO("".join(json.dumps(dict(v=1, **line)) + "\n" for line in [begin] + lines))
        stdout = io.StringIO()
        from synthetics import floor
        rc = floor.attach(self.home, self.key_file, stdin=stdin, stdout=stdout, session_factory=ShowSession)
        out = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(rc, 0, out)
        journal = fj.lines(self.home, "m1")
        shows = [l for l in journal if l["op"] == "show"]
        self.assertEqual([(l["step"], l["id"], l["speaker"]) for l in shows], [(1, "a1", fj.FLOOR), (2, "a2", fj.FLOOR)])
        self.assertNotIn("show", [o["type"] for o in out])                    # nothing new reaches Stand
        answers = [o for o in out if o["type"] == "answer"]
        self.assertEqual([len(a["commitments"]) for a in answers], [0, 1])
        wrap = out[-1]["wrap_event"]
        with Store(self.home) as store:
            body = json.loads(store.event_get(wrap)["body"])
        cid = answers[1]["commitments"][0]["cid"]
        self.assertEqual([i["cid"] for i in body["issued"]], [cid])                # no extra cids
        self.assertEqual(body["corrections"], [])                                  # a show is not a panel note
        self.last_wrap = ("m1", wrap)
        run = self.wrap_run()
        server = self.server(run)
        work = server.call("floor_accept", {"meeting": "m1", "cid": cid, "title": "Send review notes"})
        self.assertEqual(work["origin"], "meeting")
        server.call(*self.summary_call())
        with Store(self.home) as store:
            store.run_finish(run, "wrap")
        from synthetics import flooraccept
        result = flooraccept.verify(self.home, run)
        self.assertEqual(result["verdict"], "clean", result)
        self.assertEqual((result["meetings"][0]["chain"], result["meetings"][0]["accepted"]), ("chain_ok", [cid]))
        self.assertEqual(result["meetings"][0]["unaccepted"], [])

    def test_room_speech_never_includes_show_lines(self):
        """The next ask's room block carries heard/note only; a show line is the employee's, never room speech."""
        write_grants(self.home, grant())
        fake = Fake()
        m = Meeting(self.home, "m2", fake)
        m.begin()
        m.handle({"type": "heard", "seq": 1, "text": "go on"})
        m.handle({"type": "ask", "id": "a1", "rev": 1, "question": "q1"})
        floortools.call(self.home, "m2", "floor_show", {"ask": "a1", "step": 1})
        m.finish("a1", "part two")
        m.handle({"type": "ask", "id": "a2", "rev": 2, "question": "q2"})
        self.assertNotIn("room", fake.turns[-1])
        self.assertEqual([l["speaker"] for l in fj.lines(self.home, "m2") if l["op"] == "show"], [fj.FLOOR])
        self.assertNotEqual(fj.FIXED["show"], fj.ROOM)


if __name__ == "__main__":
    unittest.main()
