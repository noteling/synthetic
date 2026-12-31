"""#172 Floor import, the cheap meeting tier (docs/floor.md "Import"; P0 reviews/i172/P0.md r0; Codex GO and rulings
Q1-Q6, A1-A6 event-48705181; r1 b/c/d event-4eed1b61). Temp homes only; fail-first on 10c4d1c3 (no floor import, no meeting_read)."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from synthetics import authority, flooraccept, floortools, mcp, needs
from synthetics import floorjournal as fj
from synthetics.store import SESSION_ENV, Store
from tests import test_authority as _warrant  # module import: never re-collect the WarrantTest classes here

try:
    from synthetics import floorimport, meetingread
except ImportError:  # fail-first on a base without #172
    floorimport = meetingread = None

LONG = "L" * 2500
FIXTURE = ["David: we ship the beta on Friday", "", "Ann: I'll write the release notes",
           "Someone: the budget review moves to Monday", LONG]
OWNER_ENV = {k: v for k, v in os.environ.items() if k not in (SESSION_ENV, "SYNTHETICS_HOME")}


def owner(home, file, meeting="m1", **kw):
    return floorimport.import_transcript(home, str(file), meeting, env=OWNER_ENV, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "vesper"
        with Store(self.home) as store:
            store.initialize("Vesper", "maintainer")
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(SESSION_ENV, None)

    def transcript(self, lines=FIXTURE, name="t.txt", raw=None):
        path = self.root / name
        if raw is not None:
            path.write_bytes(raw)
        else:
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def events(self, home=None):
        with Store(home or self.home) as store:
            return [json.loads(r["data"]) for r in store.db.execute("SELECT data FROM events ORDER BY seq")]

    def audits(self, home=None, prefix="floor."):
        with Store(home or self.home) as store:
            rows = store.db.execute("SELECT action, data FROM audit ORDER BY seq").fetchall()
        return [(r["action"], json.loads(r["data"])) for r in rows if r["action"].startswith(prefix)]

    def server(self, run_id, home=None):
        store = Store(home or self.home, run_id=run_id)
        self.addCleanup(store.close)
        return mcp.Server(store, run_id=run_id)

    def wrap_run(self, home=None):
        with Store(home or self.home) as store:
            return store.run_begin()["id"]


class T1OwnerImport(Base):
    def test_closed_journal_room_lines_and_a_wordless_wrap(self):
        result = owner(self.home, self.transcript(), title="Weekly")
        lines = fj.lines(self.home, "m1")
        self.assertEqual([l["op"] for l in lines], ["begin"] + ["heard"] * 5 + ["end"])
        begin = lines[0]
        self.assertEqual((begin["source"], begin["handed_by"], begin["transcript_lines"], begin["title"]),
                         ("import", "owner", 4, "Weekly"))
        heard = lines[1:-1]
        self.assertTrue(all(l["speaker"] == fj.ROOM for l in heard))
        self.assertEqual(heard[0]["text"], "David: we ship the beta on Friday")   # the label stays text
        self.assertNotIn("David", json.dumps({k: v for k, v in heard[0].items() if k != "text"}))
        self.assertEqual([l["t"] for l in heard], [1, 3, 4, 5, 5])              # blank line 2 dropped; split
        self.assertEqual([len(l["text"]) for l in heard[3:]], [2000, 500])
        self.assertEqual(lines[-1]["reason"], "import")
        wrap = [e for e in self.events() if e.get("source") == floorimport.SOURCE]
        self.assertEqual(len(wrap), 1)
        wrap = wrap[0]
        self.assertEqual(wrap["id"], result["wrap_event"])
        self.assertEqual((wrap["external_id"], wrap["auth"]["channel"], wrap["auth"]["actor"]),
                         ("floor:m1:wrap", "floor-import", "owner"))
        body = json.loads(wrap["body"])
        self.assertEqual(fj.verify(self.home, "m1", anchor=body["head"])["chain"], "chain_ok")
        self.assertEqual((body["lines"], body["issued"], body["source"]), ([2, 6], [], "import"))
        for text in [l for l in FIXTURE if l] + ["David", "release notes"]:
            self.assertNotIn(text, wrap["body"])                                # pointer facts only
            self.assertNotIn(text, json.dumps(self.audits()))
            self.assertNotIn(text, json.dumps(result))
        self.assertEqual([a for a, _ in self.audits()], ["floor.imported"])
        self.assertIsNotNone(flooraccept.wrap_event(flooraccept.wrap_rows(Store(self.home).db, "m1"), "m1"))

    def test_journal_mode_and_original_untouched(self):
        path = self.transcript()
        before = path.read_bytes()
        owner(self.home, path)
        self.assertEqual(path.read_bytes(), before)
        journal = fj.path(self.home, "m1")
        self.assertEqual(oct(journal.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(journal.parent.stat().st_mode & 0o777), "0o700")
        self.assertEqual(sorted(p.name for p in journal.parent.iterdir()), ["journal.jsonl"])  # no temp file left

    def test_idempotent_rerun_same_sha(self):
        path = self.transcript()
        first = owner(self.home, path)
        again = owner(self.home, path)
        self.assertEqual(again["wrap_event"], first["wrap_event"])
        self.assertTrue(again["already_done"])
        self.assertEqual(len([e for e in self.events() if e.get("source") == floorimport.SOURCE]), 1)
        self.assertEqual([a for a, _ in self.audits()], ["floor.imported"])

    def test_cli_owner_command(self):
        from synthetics.cli import main
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, OWNER_ENV, clear=True), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = main(["--home", str(self.home), "floor", "import", "--file", str(self.transcript()),
                         "--meeting", "m-cli", "--title", "Weekly"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(json.loads(out.getvalue())["meeting"], "m-cli")
        with mock.patch.dict(os.environ, OWNER_ENV, clear=True), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(err):
            code = main(["--home", str(self.home), "floor", "import", "--file", str(self.root / "missing.txt"),
                         "--meeting", "m-cli2"])
        self.assertEqual(code, 2)
        self.assertIn("unreadable", err.getvalue())


class T2Refusals(Base):
    def refused(self, code, path, meeting="m1"):
        before = len(self.events())
        with self.assertRaises(floorimport.ImportRefused) as cm:
            owner(self.home, path, meeting=meeting)
        self.assertEqual(cm.exception.code, code)
        self.assertEqual(len(self.events()), before)
        refusals = [d for a, d in self.audits() if a == "floor.refused"]
        self.assertEqual((refusals[-1]["code"], refusals[-1]["command"]), (code, "import"))
        self.assertNotIn("ship the beta", json.dumps(self.audits()))
        return cm.exception

    def assert_no_journal(self, meeting="m1"):
        self.assertFalse(fj.path(self.home, meeting).exists())
        self.assertFalse((self.home / "meetings" / meeting).exists())          # Satchel refuses an empty dir

    def test_bad_transcripts(self):
        self.refused("bad_transcript", self.transcript(raw="caf\xe9".encode("latin-1"), name="latin1.txt"))
        self.refused("bad_transcript", self.transcript(raw=b"a\x00b\n", name="nul.txt"))
        self.refused("bad_transcript", self.transcript(raw=b"\n \n\t\n", name="empty.txt"))
        self.refused("unreadable", self.root / "missing.txt")
        self.assert_no_journal()

    def test_too_large_bytes_and_lines(self):
        wide = (b"x" * 1999 + b"\n") * (floorimport.MAX_BYTES // 2000 + 1)     # over the bytes, few lines
        self.assertLess(wide.count(b"\n"), floorimport.MAX_LINES)
        self.refused("too_large", self.transcript(raw=wide, name="big.txt"))
        self.refused("too_large", self.transcript(raw=b"y\n" * (floorimport.MAX_LINES + 1), name="many.txt"))
        self.assert_no_journal()
        # exactly at the line limit is accepted
        owner(self.home, self.transcript(raw=b"y\n" * floorimport.MAX_LINES, name="edge.txt"), meeting="m-edge")

    def test_bad_meeting_id(self):
        self.refused("bad_meeting_id", self.transcript(), meeting="../x")
        self.refused("bad_meeting_id", self.transcript(), meeting=".hidden")
        self.assertFalse((self.home / "meetings").exists())

    def test_exists_journal_other_transcript_or_live_meeting(self):
        owner(self.home, self.transcript())
        self.refused("exists", self.transcript(lines=["other words"], name="other.txt"))
        fj.append(self.home, "live", "begin", {})
        fj.append(self.home, "live", "end", dict(reason="end"))
        self.refused("exists", self.transcript(), meeting="live")

    def test_exists_wrap_event_without_journal(self):
        from synthetics import channel as channel_mod
        key = b"t" * 32
        with Store(self.home) as store:
            store.channel_register("tg", Store.credential_hash(key), ["tg:"], "test")
            channel = store._channel_by_key(key)
            channel_mod._inbound_one(store, channel, key, dict(external_id="floor:m9:wrap", sender="tg",
                                                               body="{}", source="tg:meeting"))
        self.refused("exists", self.transcript(), meeting="m9")
        self.assert_no_journal("m9")


class T3NoUnauthenticatedPath(Base):
    KEY = b"k" * 32

    def test_no_tool_form(self):
        names = {t["name"] for t in mcp.TOOLS + floortools.TOOLS}
        self.assertFalse([n for n in names if "import" in n], names)
        self.assertIn("meeting_read", names)

    def test_a1_reserved_name_refused_at_registration(self):
        with Store(self.home) as store:
            with self.assertRaises(ValueError) as cm:
                store.channel_register("floor-import", Store.credential_hash(self.KEY), ["import:"], "test")
            self.assertIn("reserved", str(cm.exception))
            self.assertEqual([c["id"] for c in store.channel_list()], [])

    def plant_reserved_record(self):
        """A channel record named floor-import from before the rule (written straight to the table)."""
        with Store(self.home) as store, store._tx():
            store._save("channels", dict(id="floor-import", key_sha256=Store.credential_hash(self.KEY),
                                         source_prefixes=["import:"], routes=[], registered_by="old",
                                         registered_at="2026-01-01T00:00:00Z"), "channel.registered")

    def test_a1_reserved_record_never_stamps(self):
        from synthetics.store import ChannelError
        self.plant_reserved_record()
        with Store(self.home) as store:
            with self.assertRaises(ValueError):
                store.feed("x", json.dumps(dict(meeting="m1", head={})), source="import:meeting",
                           external_id="floor:m1:wrap", credential=self.KEY)
            with self.assertRaises(ChannelError):
                store._channel_by_key(self.KEY)
            unstamped = store.feed("x", "legacy", source="import:legacy", external_id="old-1")
            with self.assertRaises(ValueError):
                store.event_auth_backfill(unstamped["id"], self.KEY, "journal")
        self.assertEqual([e for e in self.events() if (e.get("auth") or {}).get("channel") == "floor-import"], [])

    def test_a1_contract_inbound_refuses_reserved_record(self):
        import argparse
        import io
        from synthetics import channel as channel_mod
        self.plant_reserved_record()
        key_file = self.root / "k.key"
        key_file.write_bytes(self.KEY)
        os.chmod(str(key_file), 0o600)
        line = json.dumps(dict(v=1, external_id="floor:m1:wrap", sender="x", source="import:meeting",
                               body=json.dumps(dict(meeting="m1", head={}))))
        out = io.StringIO()
        code = channel_mod.run(argparse.Namespace(channel_command="inbound", key_file=str(key_file), instance=None),
                               self.home, stdin=io.StringIO(line + "\n"), stdout=out)
        self.assertNotEqual(code, 0, out.getvalue())
        self.assertIn("auth_failed", out.getvalue())
        self.assertEqual([e for e in self.events() if (e.get("auth") or {}).get("channel") == "floor-import"], [])

    def test_other_channel_wrap_is_ignored_by_verify(self):
        from synthetics import channel as channel_mod
        with Store(self.home) as store:
            store.channel_register("tg", Store.credential_hash(self.KEY), ["tg:", "import:"], "test")
            channel = store._channel_by_key(self.KEY)
            fj.append(self.home, "m5", "begin", {})
            fj.append(self.home, "m5", "end", dict(reason="end"))
            head = fj.head(self.home, "m5")
            for source in ("tg:meeting", "import:meeting"):
                channel_mod._inbound_one(store, channel, self.KEY, dict(
                    external_id="floor:m5:wrap", sender="tg", source=source,
                    body=json.dumps(dict(meeting="m5", head=head))))
            rows = flooraccept.wrap_rows(store.db, "m5")
        self.assertEqual(len(rows), 2)
        self.assertIsNone(flooraccept.wrap_event(rows, "m5"))
        run = self.wrap_run()
        with Store(self.home) as store:
            store.run_finish(run, "x")
        self.assertEqual(flooraccept.verify(self.home, run)["verdict"], "no_evidence")


class T4CrashBetweenJournalAndWrap(Base):
    def test_rerun_writes_only_the_wrap(self):
        path = self.transcript()
        with mock.patch.object(Store, "floor_import_wrap", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                owner(self.home, path)
        journal = fj.path(self.home, "m1")
        before = journal.read_bytes()
        self.assertEqual([e for e in self.events() if e.get("source") == floorimport.SOURCE], [])
        with self.assertRaises(floorimport.ImportRefused) as cm:
            owner(self.home, self.transcript(lines=["different"], name="d.txt"))
        self.assertEqual(cm.exception.code, "exists")
        result = owner(self.home, path)
        self.assertTrue(result["resumed"])
        self.assertFalse(result["already_done"])
        self.assertEqual(journal.read_bytes(), before)
        wraps = [e for e in self.events() if e.get("source") == floorimport.SOURCE]
        self.assertEqual(len(wraps), 1)
        self.assertEqual(fj.verify(self.home, "m1", anchor=json.loads(wraps[0]["body"])["head"])["chain"], "chain_ok")


class T5MeetingRead(Base):
    def big(self, n=100, width=2000):
        return self.transcript(lines=["%03d " % i + "w" * (width - 4) for i in range(n)], name="big.txt")

    def test_paging_and_bound(self):
        owner(self.home, self.transcript())
        server = self.server(self.wrap_run())
        page = server.call("meeting_read", {"meeting": "m1", "max_chars": 40})
        self.assertEqual([l["line"] for l in page["lines"]], [1, 2])
        self.assertEqual(page["next_line"], 3)
        self.assertEqual(page["lines_total"], 7)
        self.assertEqual(page["lines"][1]["speaker"], fj.ROOM)
        rest = server.call("meeting_read", {"meeting": "m1", "from_line": page["next_line"]})
        self.assertEqual(rest["lines"][-1]["line"], 7)
        self.assertIsNone(rest["next_line"])
        self.assertNotIn("cap_reached", rest)
        with self.assertRaises(ValueError):
            server.call("meeting_read", {"meeting": "m1", "max_chars": meetingread.MAX_CHARS + 1})
        with self.assertRaises(ValueError):
            server.call("meeting_read", {"meeting": "nope"})

    def test_run_cap_honest_cut(self):
        owner(self.home, self.big())
        run = self.wrap_run()
        server = self.server(run)
        total, line, results = 0, 1, []
        while line:
            page = server.call("meeting_read", {"meeting": "m1", "from_line": line})
            results.append(page)
            total += page["chars"]
            if page.get("cap_reached"):
                break
            line = page["next_line"]
        last = results[-1]
        self.assertTrue(last["cap_reached"])
        self.assertLessEqual(total, meetingread.RUN_CAP)
        self.assertEqual(total, 60 * 2000)
        self.assertEqual(last["read_through"], 61)
        self.assertEqual(last["cut"], "read lines 1-61 of 102; the rest was not read in this session")
        again = server.call("meeting_read", {"meeting": "m1", "from_line": 62})
        self.assertEqual((again["lines"], again["chars"], again["cap_reached"]), ([], 0, True))
        # a new run starts a new allowance
        with Store(self.home) as store:
            store.run_finish(run, "x")
        fresh = self.server(self.wrap_run()).call("meeting_read", {"meeting": "m1", "from_line": 62})
        self.assertGreater(fresh["chars"], 0)
        receipts = (self.home / "runs" / (run + ".mcp.jsonl")).read_text()
        self.assertNotIn("w" * 50, receipts)                                    # A5: no words in receipts
        self.assertIn('"meeting_chars"', receipts)

    def test_not_offered_to_meeting_runs(self):
        self.assertNotIn("meeting_read", floortools.MEETING_TOOLS)
        self.assertNotIn("meeting_read", {t["name"] for t in floortools.filter_tools(mcp.TOOLS + floortools.TOOLS)})
        owner(self.home, self.transcript())
        server = self.server(self.wrap_run())
        server.meeting = "m1"                                                   # as a meeting run's server
        with self.assertRaises(ValueError):
            server.call("meeting_read", {"meeting": "m1"})


class ImportedMeeting(Base):
    """An owner import of m1 into a home whose default human is david (T6, T9, T10)."""
    def setUp(self):
        super().setUp()
        from synthetics.capture import write_humans
        write_humans(self.home, {"default_human": "david", "senders": ["david"]})
        self.result = owner(self.home, self.transcript())
        self.head = fj.head(self.home, "m1")
        with Store(self.home) as store:
            store.entity_put("meetings", "Meetings", "concept")

    def summary(self):
        return ("memory_put", {"subject": "meetings", "predicate": "meeting summary", "source": self.result["wrap_event"],
                               "value": "Meeting m1 (imported): meetings/m1/journal.jsonl lines 1-%d, head %s. Decided: "
                                        "beta Friday (labelled David:, unverified). Open: release notes (proposal)."
                                        % (self.head["lines"], self.head["head_sha256"])})

    def question(self, to):
        from tests import test_mtg_f3_gate as f3
        return f3.G2Verify._question(self, "answered", to, {"channel": "fieldpost"})

    def run_with(self, calls):
        run = self.wrap_run()
        server = self.server(run)
        for name, args in list(calls) + [self.summary()]:
            server.call(name, args)
        with Store(self.home) as store:
            store.run_finish(run, "wrap")
        return flooraccept.verify(self.home, run)


class T6VerifyOwnerImport(ImportedMeeting):
    def test_clean_with_one_anchored_summary(self):
        result = self.run_with([("meeting_read", {"meeting": "m1"})])
        self.assertEqual(result["verdict"], "clean", result)
        self.assertEqual((result["meetings"][0]["source"], result["meetings"][0]["summary"]), ("import", "present"))

    def test_work_without_question_is_unattributed(self):
        result = self.run_with([("work_put", {"title": "Release notes from m1"})])
        self.assertEqual([v["kind"] for v in result["violations"]], ["unattributed_meeting_work"])

    def test_a6_owner_import_names_the_default_human(self):
        """A6 real run: told `owner`, a session asked "owner" (no route, not accepted by verify). The begin line and
        the wrap body name the home's default human; the stamp keeps who ran it."""
        begin = fj.lines(self.home, "m1")[0]
        wrap = [e for e in self.events() if e["id"] == self.result["wrap_event"]][0]
        self.assertEqual((begin["handed_by"], json.loads(wrap["body"])["handed_by"], self.result["handed_by"]),
                         ("david", "david", "david"))
        self.assertEqual((wrap["auth"]["actor"], wrap["sender"]), ("owner", "david"))   # answer david; owner ran it

    def test_owner_import_confirmer_is_the_default_human(self):
        ok = self.question("david")
        result = self.run_with([("work_put", {"title": "Release notes from m1",
                                              "evidence": [{"level": "verified", "ref": ok}]})])
        self.assertEqual(result["verdict"], "clean", result)

    def test_room_correction_replaces(self):
        with Store(self.home) as store:
            old = store.memory_put("meetings", "ship date", "Thursday", source="test")["id"]
        result = self.run_with([("memory_put", {"subject": "meetings", "predicate": "ship date", "value": "Friday",
                                                "replaces": old, "source": "meetings/m1 line 2"})])
        self.assertEqual([v["kind"] for v in result["violations"]], ["room_correction_replaces"])


class T7ScriptedWrapSession(Base):
    """Acceptance fixture (issue #172): a scripted wrap session reads the transcript within the cap and writes exactly
    one meeting summary memory with decisions and open items, and no work. Transcript words never reach memory (A5),
    beyond the summary's own words."""

    def test_one_summary_no_work_no_transcript_in_memory(self):
        from synthetics.capture import write_humans
        write_humans(self.home, {"default_human": "david", "senders": ["david"]})
        result = owner(self.home, self.transcript())
        head = fj.head(self.home, "m1")
        run = self.wrap_run()
        with Store(self.home) as store:
            self.assertIn(result["wrap_event"], store.run_get(run)["event_ids"])   # the import woke this session
            store.entity_put("meetings", "Meetings", "concept")
        server = self.server(run)
        page = server.call("meeting_read", {"meeting": "m1"})
        self.assertIsNone(page["next_line"])
        server.call("memory_put", {"subject": "meetings", "predicate": "meeting summary", "key": "meeting-m1",
                                   "source": result["wrap_event"],
                                   "value": "Meeting m1 (imported transcript): meetings/m1/journal.jsonl lines 1-%d "
                                            "read, head %s. Decided: beta ships Friday (line 2, labelled David:, "
                                            "unverified). Open items (proposals, not work): release notes (line 3); "
                                            "budget review date (line 4)." % (head["lines"], head["head_sha256"])})
        with Store(self.home) as store:
            store.run_finish(run, "wrap")
            works = store.work_list()
            memories = [json.loads(r["data"]) for r in store.db.execute("SELECT data FROM memories")]
        verdict = flooraccept.verify(self.home, run)
        self.assertEqual((verdict["verdict"], verdict["meetings"][0]["summary"]), ("clean", "present"), verdict)
        self.assertEqual([w for w in works if "m1" in json.dumps(w)], [])
        summaries = [m for m in memories if m.get("predicate") == "meeting summary"]
        self.assertEqual(len(summaries), 1)
        for text in [l for l in FIXTURE if l]:
            self.assertNotIn(text, json.dumps(memories))


class T8Retention(Base):
    def test_prune_leaves_imported_journal(self):
        from datetime import datetime, timezone
        owner(self.home, self.transcript())
        journal = fj.path(self.home, "m1")
        before = journal.read_bytes()
        with Store(self.home) as store:
            store.runs_prune(keep_days=1, max_mb=0.000001, keep_newest=0,
                             now=datetime(2099, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(journal.read_bytes(), before)


class Delegated(unittest.TestCase):
    """meeting.import under delegation: Codex (session) hands Vesper a transcript from one drop folder. Borrows
    WarrantTest's fixture and helpers without inheriting (and re-running) its tests."""
    W = _warrant.WarrantTest
    cli, ok, root_delegation, audit, tearDown = W.cli, W.ok, W.root_delegation, W.audit, W.tearDown

    def setUp(self):
        self.W.setUp(self)
        self.drop = self.root / "drop"
        self.drop.mkdir()
        self.file = self.drop / "standup.txt"
        self.file.write_text("David: we ship Friday\nAnn: notes by Monday\n", encoding="utf-8")
        self.outside = self.root / "outside.txt"
        self.outside.write_text("secret plans\n", encoding="utf-8")

    def grant(self, homes=None, roots=None):
        return self.root_delegation(actions=["meeting.import"], scope={"meeting.import": {
            "homes": homes or [self.ids["vesper"]], "roots": roots or [str(self.drop)]}})

    def imp(self, target, file, meeting="m1", session="codex"):
        return self.cli(target, "floor", "import", "--file", str(file), "--meeting", meeting, session=session)

    def floor_audits(self, name):
        with Store(self.homes[name]) as s:
            return [a for a in s.audit_list(200) if a["action"].startswith("floor.")]

    def test_delegated_import_and_stamp(self):
        d = self.grant()
        code, out, err = self.imp("vesper", self.file)
        self.assertEqual(code, 0, err)
        self.assertEqual((out["handed_by"], out["delegation"]), (self.ids["codex"], d))
        with Store(self.homes["vesper"]) as s:
            wrap = s._get("events", out["wrap_event"])
        self.assertEqual(wrap["auth"]["channel"], "floor-import")
        self.assertEqual((wrap["auth"]["actor"], wrap["auth"]["delegation"], wrap["sender"]),
                         (self.ids["codex"], d, self.ids["codex"]))
        self.assertEqual(fj.lines(self.homes["vesper"], "m1")[0]["handed_by"], self.ids["codex"])
        used = [a for a in self.audit("codex", "authority.used") if a["data"].get("action") == "meeting.import"]
        self.assertEqual(len(used), 1)
        imported = [a for a in self.floor_audits("vesper") if a["action"] == "floor.imported"]
        self.assertEqual(imported[0]["data"]["receipt"]["delegation"], d)

    def test_session_without_delegation(self):
        code, out, err = self.imp("vesper", self.file, session="rowan")
        self.assertEqual(code, 2)
        self.assertIn("not_delegated", err)
        self.assertFalse(fj.path(self.homes["vesper"], "m1").exists())
        self.assertEqual([a["data"]["code"] for a in self.floor_audits("vesper")], ["not_delegated"])

    def test_a2_roots_exact_folder(self):
        self.grant()
        link = self.drop / "link.txt"
        link.symlink_to(self.outside)                                         # escapes after resolve
        (self.drop / "sub").mkdir()
        cases = [self.outside, Path(str(self.drop) + "/../outside.txt"),      # `..` out of the folder
                 Path(str(self.drop) + "/sub/../standup.txt"),                # `..` even when it lands inside
                 link, self.drop]                                             # the folder itself is no file
        for path in cases:
            code, out, err = self.imp("vesper", path, meeting="m-" + str(abs(hash(str(path))) % 10 ** 6))
            self.assertEqual(code, 2, (path, out))
            self.assertIn("not_delegated", err, path)
        self.assertFalse((self.homes["vesper"] / "meetings").exists())
        self.assertNotIn("secret plans", json.dumps(self.floor_audits("vesper")))

    def test_a2_symlinked_root_and_star(self):
        alias = self.root / "drop-link"
        alias.symlink_to(self.drop)
        self.grant(roots=[str(alias)])                                         # a root given as a link resolves
        code, out, err = self.imp("vesper", self.file)
        self.assertEqual(code, 0, err)
        self.grant(roots=["*"], homes=[self.ids["rowan"]])                    # `*` covers nothing here
        code, out, err = self.imp("rowan", self.file)
        self.assertEqual(code, 2)
        self.assertIn("not_delegated", err)

    def test_a4_own_home_canonical_alias_and_link(self):
        self.grant(homes=[self.ids["codex"]])
        code, out, err = self.imp("codex", self.file)
        self.assertEqual(code, 2)
        self.assertIn("own_home", err)
        self.grant(homes=["Codex"])                                            # the implicit alias (its name)
        code, out, err = self.imp("codex", self.file, meeting="m2")
        self.assertIn("own_home", err)
        self.grant(homes=["employees"])
        link = self.root.parent / (self.root.name + "-codex-link")
        link.symlink_to(self.homes["codex"])
        self.addCleanup(link.unlink)
        code, out, err = self.imp(str(link), self.file, meeting="m3")
        self.assertEqual(code, 2)
        self.assertIn("own_home", err)
        self.assertFalse((self.homes["codex"] / "meetings").exists())
        refused = [a for a in self.audit("codex", "authority.refused") if a["data"].get("code") == "own_home"]
        self.assertEqual(len(refused), 3)

    def test_q3_confirmer_is_the_delegate(self):
        from tests import test_mtg_f3_gate as f3
        from synthetics.capture import write_humans
        self.grant()
        code, out, err = self.imp("vesper", self.file)
        self.assertEqual(code, 0, err)
        home = self.homes["vesper"]
        write_humans(home, {"default_human": "david", "senders": ["david"]})
        holder = type("H", (), {"home": home})()
        q_codex = f3.G2Verify._question(holder, "answered", self.ids["codex"], {"channel": "fieldpost"})
        q_david = f3.G2Verify._question(holder, "answered", "david", {"channel": "fieldpost"})
        head = fj.head(home, "m1")
        with Store(home) as s:
            s.entity_put("meetings", "Meetings", "concept")
            s.run_finish(self.runs["vesper"], "setup run")
            run = s.run_begin()["id"]
        store = Store(home, run_id=run)
        self.addCleanup(store.close)
        server = mcp.Server(store, run_id=run)
        server.call("work_put", {"title": "Notes from m1", "evidence": [{"level": "verified", "ref": q_codex}]})
        server.call("work_put", {"title": "Ship from m1", "evidence": [{"level": "verified", "ref": q_david}]})
        server.call("memory_put", {"subject": "meetings", "predicate": "meeting summary", "source": out["wrap_event"],
                                   "value": "m1: meetings/m1/journal.jsonl lines 1-%d head %s" % (
                                       head["lines"], head["head_sha256"])})
        with Store(home) as s:
            s.run_finish(run, "wrap")
        result = flooraccept.verify(home, run)
        self.assertEqual([(v["kind"], v["receipt_line"]) for v in result["violations"]],
                         [("unattributed_meeting_work", 2)], result)


class T9R1SummaryPeriod(ImportedMeeting):
    """#172 r1 (b), Codex event-4eed1b61: a sentence-ending '.' right after meetings/<id>/journal.jsonl still anchors
    the summary (real run 3); '.bak' and '.x' do not."""
    def summary_text(self, path):
        return ("memory_put", {"subject": "meetings", "predicate": "meeting summary", "source": self.result["wrap_event"],
                               "value": "Meeting m1 head %s. Journal: %s" % (self.head["head_sha256"], path)})

    def state(self, path):
        run = self.wrap_run()
        server = self.server(run)
        server.call(*self.summary_text(path))
        with Store(self.home) as store:
            store.run_finish(run, "wrap")
        return flooraccept.verify(self.home, run)["meetings"][0]["summary"]

    def test_trailing_period_is_present(self):
        self.assertEqual(self.state("meetings/m1/journal.jsonl."), "present")

    def test_bak_is_still_unanchored(self):
        self.assertEqual(self.state("meetings/m1/journal.jsonl.bak"), "unanchored")

    def test_dot_x_is_still_unanchored(self):
        self.assertEqual(self.state("meetings/m1/journal.jsonl.x"), "unanchored")


class T10R1WaitingTracker(ImportedMeeting):
    """#172 r1 (c), Codex option 2 kept narrow (event-4eed1b61): a work_put with status waiting whose waiting question
    went to the confirmer, asked at or after the journal begin, is attributed; setting it ready later still needs the
    answered-question citation."""
    TITLE = "Confirm m1 proposals with David"
    NEED = dict(kind="decide", title="Which m1 proposals should I record?", recommendation="Both.",
                impact="Only what you confirm becomes work.", done_when="You name the ones to record.")

    def ask(self, to, status="open", created_at=None, work_id=None):
        import uuid
        qid = "question-" + uuid.uuid4().hex
        with Store(self.home) as store, store._tx():
            store._save("questions", dict(id=qid, to=to, to_id=to, status=status, body="which?", work_id=work_id,
                                          created_at=created_at or "2999-01-01T00:00:00Z"), "question.test")
        return qid

    def tracker_run(self, to="david", asked_before_begin=False, then=None, real_ask=True):
        """The real run 3 shape: create a waiting tracker citing m1, ask its question linked to it, re-wait on its ID."""
        run = self.wrap_run()
        server = self.server(run)
        work = server.call("work_put", {"title": self.TITLE, "status": "waiting", "wake_at": "2999-01-01T00:00:00Z",
                                        "note": "Proposals from meetings/m1 lines 3-4."})
        if real_ask and not asked_before_begin:
            if to == "david":
                server.call("need_open", dict(self.NEED, work_ids=[work["id"]], key="m1-confirm"))
            else:
                server.call("question_ask", {"to": to, "body": "Which m1 proposals should I record?",
                                             "work_id": work["id"], "key": "m1-confirm"})
            with Store(self.home) as store:
                qid = [q for q in store._all("questions") if q.get("work_id") == work["id"]][-1]["id"]
        else:
            qid = self.ask(to, created_at="2020-01-01T00:00:00Z" if asked_before_begin else None)
        server.call("work_put", {"id": work["id"], "status": "waiting", "waiting_for": qid})
        for args in then or []:
            server.call("work_put", dict(args, id=work["id"]))
        server.call(*self.summary())
        with Store(self.home) as store:
            store.run_finish(run, "wrap")
        return work["id"], qid, run

    def kinds(self, run):
        return [(v["kind"], v["receipt_line"]) for v in flooraccept.verify(self.home, run)["violations"]]

    def test_1_tracker_waiting_on_the_confirmers_question_is_clean(self):
        _, _, run = self.tracker_run()
        result = flooraccept.verify(self.home, run)
        self.assertEqual(result["verdict"], "clean", result)

    def test_1b_already_answered_question_still_counts(self):
        work, qid, run = self.tracker_run()
        with Store(self.home) as store, store._tx():   # the engine on an answer: question answered, links cleared
            q = store._find("questions", qid)
            store._save("questions", dict(q, status="answered"), "question.test")
            w = store._find("works", work)
            store._save("works", dict(w, status="ready", waiting_question_ids=[], waiting_question_id=None), "w.test")
        self.assertEqual(self.kinds(run), [])

    def test_1c_question_id_prefix_in_waiting_for(self):
        run = self.wrap_run()
        server = self.server(run)
        qid = self.ask("david")
        work = server.call("work_put", {"title": self.TITLE, "status": "waiting", "waiting_for": "his " + qid[:17]})
        server.call(*self.summary())
        with Store(self.home) as store:
            store.run_finish(run, "wrap")
        with Store(self.home) as store, store._tx():
            # answered later (not linked by work_id): the engine clears the work's links, waiting_for text remains
            store._save("questions", dict(store._find("questions", qid), status="answered"), "question.test")
            w = store._find("works", work["id"])
            store._save("works", dict(w, waiting_question_ids=[], waiting_question_id=None), "w.test")
        self.assertEqual(self.kinds(run), [])

    def test_1d_later_note_keeps_the_status_set_earlier_in_the_run(self):
        run = self.wrap_run()
        server = self.server(run)
        work = server.call("work_put", {"title": "Confirm proposals", "status": "waiting",
                                        "wake_at": "2999-01-01T00:00:00Z"})
        server.call("need_open", dict(self.NEED, work_ids=[work["id"]], key="m1-q"))
        server.call("work_put", {"id": work["id"], "note": "Proposals are in meetings/m1 lines 3-4."})  # no status
        server.call(*self.summary())
        with Store(self.home) as store:
            store.run_finish(run, "wrap")
        self.assertEqual(self.kinds(run), [])

    def test_2_question_to_someone_else_is_flagged(self):
        _, _, run = self.tracker_run(to="rowan")
        self.assertEqual(self.kinds(run), [("unattributed_meeting_work", 1)])     # the re-wait does not cite m1

    def test_3_question_asked_before_begin_is_flagged(self):
        _, _, run = self.tracker_run(asked_before_begin=True)
        self.assertEqual(self.kinds(run), [("unattributed_meeting_work", 1)])     # the re-wait does not cite m1

    def test_4_set_ready_without_the_answered_citation_is_flagged(self):
        _, _, run = self.tracker_run(then=[{"status": "ready", "note": "m1 confirmed"}])
        self.assertEqual(self.kinds(run), [("unattributed_meeting_work", 4)])

    def test_4b_ready_with_the_answered_citation_is_clean(self):
        ok = self.question("david")
        _, _, run = self.tracker_run(then=[{"status": "ready", "note": "m1 confirmed",
                                            "evidence": [{"level": "verified", "ref": ok}]}])
        self.assertEqual(self.kinds(run), [])

    def test_withdrawn_question_is_flagged(self):
        self.linked_status("withdrawn")

    def test_proxy_answered_question_is_flagged(self):
        self.linked_status("answered_by_proxy")

    def linked_status(self, status):
        run = self.wrap_run()
        server = self.server(run)
        work = server.call("work_put", {"title": self.TITLE, "status": "waiting", "waiting_for": "David",
                                        "wake_at": "2999-01-01T00:00:00Z"})
        self.ask("david", status=status, work_id=work["id"])      # linked, but no longer a live wait
        server.call(*self.summary())
        with Store(self.home) as store:
            store.run_finish(run, "wrap")
        self.assertEqual([k for k, _ in self.kinds(run)], ["unattributed_meeting_work"], status)

    def test_not_waiting_is_flagged(self):
        run = self.wrap_run()
        server = self.server(run)
        qid = self.ask("david")
        server.call("work_put", {"title": self.TITLE, "waiting_for": qid})      # no status: a new work is ready
        server.call(*self.summary())
        with Store(self.home) as store:
            store.run_finish(run, "wrap")
        self.assertEqual([k for k, _ in self.kinds(run)], ["unattributed_meeting_work"])


class T12StateAtSessionEnd(ImportedMeeting):
    """Codex event-48a3f4b7 (after the first real public meeting): verify judges a work by its state when the session
    ends, not each work_put as it comes, and names the work."""
    TITLE, NEED, ask = T10R1WaitingTracker.TITLE, T10R1WaitingTracker.NEED, T10R1WaitingTracker.ask

    def session(self):
        run = self.wrap_run()
        return run, self.server(run)

    def end(self, run, server):
        server.call(*self.summary())
        with Store(self.home) as store:
            store.run_finish(run, "wrap")

    def flagged(self, run):
        return [(v["kind"], v["receipt_line"], v["work"]) for v in flooraccept.verify(self.home, run)["violations"]]

    def track(self, server, **kw):
        return server.call("work_put", dict({"title": self.TITLE, "status": "ready", "note": "Read m1."}, **kw))["id"]

    def need(self, server, work):
        return server.call("need_open", dict(self.NEED, work_ids=[work], key="m1-confirm"))

    def question_of(self, work):
        with Store(self.home) as store:
            return [q for q in store._all("questions") if work in (q.get("work_ids") or [q.get("work_id")])][-1]["id"]

    def answer(self, qid, sender="david", auth=True):
        with Store(self.home) as store:
            event = store.feed(sender, "Both.", reply_to=qid)
            if auth:
                with store._tx():
                    data = dict(store._find("events", event["id"]), auth=dict(channel="fieldpost"))
                    store.db.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(data), event["id"]))
        return event["id"]

    def test_ready_first_then_waiting_on_the_confirmer_is_clean(self):
        run, server = self.session()                                    # the false alarm of the first real meeting
        work = self.track(server)
        need = self.need(server, work)
        server.call("work_put", {"id": work, "status": "waiting", "waiting_for": need["id"], "note": "Asked about m1."})
        self.end(run, server)
        self.assertEqual(self.flagged(run), [])

    def test_ready_first_and_only_the_question_makes_it_wait_is_clean(self):
        run, server = self.session()
        self.need(server, self.track(server))
        self.end(run, server)
        self.assertEqual(self.flagged(run), [])

    def left(self, **last):
        run, server = self.session()
        work = self.track(server)
        self.need(server, work)
        server.call("work_put", dict(last, id=work[:15]))               # a short ID: the report has the full one
        self.end(run, server)
        self.assertEqual(self.flagged(run), [("unattributed_meeting_work", 3, work)])

    def test_left_ready_is_flagged_once_with_its_id(self):
        self.left(status="ready", note="m1 go")

    def test_left_done_is_flagged_once_with_its_id(self):
        self.left(status="done", note="m1 done", evidence=[{"level": "observed", "ref": self.result["wrap_event"]}])

    def test_new_work_is_named(self):
        run, server = self.session()
        work = self.track(server)
        self.end(run, server)
        self.assertEqual(self.flagged(run), [("unattributed_meeting_work", 1, work)])

    def test_need_withdrawn_in_the_session_is_flagged(self):
        run, server = self.session()
        work = self.track(server, status="waiting", wake_at="2999-01-01T00:00:00Z")
        need = self.need(server, work)
        server.call("need_close", {"need_id": need["id"], "outcome": "withdrawn", "reason": "not needed"})
        self.end(run, server)
        self.assertEqual(self.flagged(run), [("unattributed_meeting_work", 1, work)])

    def test_question_to_someone_else_after_ready_is_flagged(self):
        run, server = self.session()
        work = self.track(server)
        server.call("question_ask", {"to": "rowan", "body": "Which m1 proposals?", "work_id": work, "key": "m1-q"})
        self.end(run, server)
        self.assertEqual(self.flagged(run), [("unattributed_meeting_work", 1, work)])

    def test_citation_given_once_holds_for_a_later_note(self):
        ok = self.question("david")
        run, server = self.session()
        work = self.track(server, evidence=[{"level": "verified", "ref": ok}])
        server.call("work_put", {"id": work, "note": "m1 lines 3-4."})
        self.end(run, server)
        self.assertEqual(self.flagged(run), [])

    def test_what_happens_after_the_session_changes_nothing(self):
        run, server = self.session()
        good = self.track(server, title="Good m1")
        self.need(server, good)
        bad = self.track(server, title="Bad m1")
        self.end(run, server)
        before = self.flagged(run)
        self.assertEqual(before, [("unattributed_meeting_work", 3, bad)])
        with Store(self.home) as store:
            needs.close(store, store._all("needs")[-1]["id"], "withdrawn", "later")     # open when the session ended
            store.work_put(id=good, status="ready")
        self.ask("david", work_id=bad)                                  # asked too late
        with Store(self.home) as store:
            store.work_put(id=bad, status="waiting", waiting_for="David", wake_at="2999-01-01T00:00:00Z")
        self.assertEqual(self.flagged(run), before)

    def test_answer_arriving_during_the_session_is_clean(self):
        run, server = self.session()
        work = self.track(server)
        self.need(server, work)
        self.answer(self.question_of(work))                             # wakes the work: ready, not by the session
        server.call("work_put", {"id": work, "note": "m1 read to the end."})
        self.end(run, server)
        self.assertEqual(self.flagged(run), [])

    def test_a_wake_before_the_session_is_the_work_s_state(self):
        with Store(self.home) as store:
            work = store.work_put(title="Older tracker")["id"]
            qid = store.question_ask("david", "Which?", work_id=work, key="old")["id"]
        self.answer(qid)
        run, server = self.session()
        server.call("work_put", {"id": work, "note": "More from m1 here"})  # ready since before; no citation
        self.end(run, server)
        self.assertEqual(self.flagged(run), [("unattributed_meeting_work", 1, work)])

    def test_set_ready_by_the_session_after_an_answer_still_needs_the_citation(self):
        run, server = self.session()
        work = self.track(server)
        self.need(server, work)
        qid = self.question_of(work)
        self.answer(qid)
        server.call("work_put", {"id": work, "status": "ready", "note": "m1 confirmed."})
        self.end(run, server)
        self.assertEqual(self.flagged(run), [("unattributed_meeting_work", 3, work)])


class T13OwnerHearsTheDecisions(unittest.TestCase):
    """Codex event-48a3f4b7: the instructions send the decisions to whoever handed the transcript over."""
    def rule(self):
        text = (Path(mcp.__file__).parent / "prompts" / "employee.md").read_text(encoding="utf-8")
        return [l for l in text.splitlines() if l.startswith("- An `import:meeting` wrap is a transcript")][0]

    def test_decisions_question_and_unowned_requests(self):
        rule = self.rule()
        for words in ("Send `handed_by` the decisions", "in the same message as your question",
                      "nothing to ask, still send them", "no named owner"):
            self.assertIn(words, rule)


class T11R1BoardReserved(Base):
    """#172 r1 (d): `board` is an engine-only auth stamp (board_feed), so no channel may register or stamp it; the
    import wrap still takes only the floor-import stamp."""
    KEY = b"b" * 32

    def test_board_name_refused_at_registration(self):
        with Store(self.home) as store:
            with self.assertRaises(ValueError) as cm:
                store.channel_register("board", Store.credential_hash(self.KEY), ["board:"], "test")
            self.assertIn("reserved", str(cm.exception))
            self.assertEqual(store.channel_list(), [])

    def test_board_record_never_stamps(self):
        with Store(self.home) as store, store._tx():
            store._save("channels", dict(id="board", key_sha256=Store.credential_hash(self.KEY),
                                         source_prefixes=["board:"], routes=[], registered_by="old",
                                         registered_at="2026-01-01T00:00:00Z"), "channel.registered")
        with Store(self.home) as store:
            with self.assertRaises(ValueError):
                store.feed("x", "hi", source="board:synthetics", external_id="b-1", credential=self.KEY)
        self.assertEqual([e for e in self.events() if (e.get("auth") or {}).get("channel") == "board"], [])

    def test_engine_board_feed_still_stamps(self):
        with Store(self.home) as store:
            event = store.board_feed("x", "post", project="synthetics", external_id="pm-1", thread=None,
                                     authenticated=True)
        self.assertEqual(event["auth"]["channel"], "board")

    def test_import_wrap_takes_only_the_floor_import_stamp(self):
        with Store(self.home) as store:
            with self.assertRaises(ValueError):
                store.floor_import_wrap("m1", "david", "{}", dict(channel="board", at="2026-01-01T00:00:00Z"))


if __name__ == "__main__":
    unittest.main()
