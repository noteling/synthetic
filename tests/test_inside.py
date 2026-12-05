"""Inside view S1 (reviews/inside/P0.md r0, Codex GO with Q1-Q5): opt-in, token-guarded, read-only, whitelisted."""
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from synthetics import inside, lantern, lookout, routines, sharedstatus
from synthetics.roster import CompanyStore
from synthetics.store import Store
from tests.test_lantern import Base as LanternBase

ROOT = Path(__file__).resolve().parents[1]
CODEX = "employee-" + "c" * 32
TOKEN = "tok-" + "k" * 28
PRIVATE = ("SENTINEL-EVENT-BODY", "SENTINEL-NOTE", "SENTINEL-DESC", "SENTINEL-SUMMARY", "SENTINEL-OUTBOX",
           "SENTINEL-VIEW", "SENTINEL-QUESTION", "VIEW-ROW-MARKER")
VIEW_MARK = "VIEW-ROW-MARKER"  # text of real kind='view' rows in roster_log; never on any /inside page
FIXED = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)


class _FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED


def person(pid, name, kind="employee"):
    return {"kind": "person", "body": {"id": pid, "kind": kind, "name": name, "role": "role of " + name,
                                       "source": "operator statement", "certainty": "stated"}}


def raw_memory(store, subject, predicate, value, kind="belief", replaces=None, created_at="2026-12-05T01:30:00Z"):
    """Test-only: write a memory row directly (a working_context is otherwise written only in a dream window)."""
    mid = "memory-" + uuid.uuid4().hex
    rec = dict(id=mid, subject=subject, predicate=predicate, value=value, kind=kind, source="dream test",
               replaces=replaces, created_at=created_at, superseded_by=None)
    store.db.execute("INSERT INTO memories(id,data) VALUES (?,?)", (mid, json.dumps(rec)))
    if replaces:
        old = json.loads(store.db.execute("SELECT data FROM memories WHERE id=?", (replaces,)).fetchone()[0])
        old["superseded_by"] = mid
        store.db.execute("UPDATE memories SET data=? WHERE id=?", (json.dumps(old), replaces))
    return mid


class _Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "vesper"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.ident = self.store.initialize("Vesper", "maintainer", "Keep Synthetics well")
        self.me = self.ident["id"]
        with CompanyStore.at_root(self.root) as co:
            co.append([person(self.me, "Vesper"), person(CODEX, "Codex"), person("david", "David", kind="human"),
                       {"kind": "alias", "body": {"alias": "vesper", "id": self.me,
                                                  "source": "operator statement", "certainty": "stated"}}],
                      author="operator", operator=True)
        s = self.store
        w = s.work_put("Build Inside", description="SENTINEL-DESC")
        s.work_put(id=w["id"], note="SENTINEL-NOTE", status="ready")
        s.feed("david", "SENTINEL-EVENT-BODY", external_id="e1")
        s.question_ask("david", "Ask?\nSENTINEL-QUESTION", work_id=w["id"], key="q1")
        run = s.run_begin()
        session = Store(self.home, run_id=run["id"])
        self.addCleanup(session.close)
        session.message_send("david", "SENTINEL-OUTBOX", work_id=w["id"], key="m1")
        old = session.memory_put(self.me, "review order", "OLD-PROCEDURE", kind="procedure",
                                 source="message-" + "a" * 32)
        session.memory_put(self.me, "review order", "NEW-PROCEDURE by %s" % CODEX, kind="procedure",
                           source="event-" + "b" * 32, replaces=old["id"])
        session.memory_put(self.me, "tea", "LIKES-TEA", kind="preference", source="test")
        session.memory_put(self.me, "lessons", "PM-NOTE pm-%s and pm-cafe0123" % ("c" * 32), kind="procedure",
                           source="pm-" + "d" * 32)
        session.entity_put("synthetics", "Synthetics", "project")
        session.memory_put("synthetics", "a fact", "JOURNAL-FACT password=hunter2zzz", source="test")
        session.self_note("how-i-work", "SELF-NOTE-TEXT", source="test")
        session.view_put("david", claims=[{"cid": "c1", "text": VIEW_MARK + " claim", "kind": "working",
                                           "source": VIEW_MARK + "-source", "certainty": "observed"}])
        session.view_put(CODEX, claims=[{"cid": "c2", "text": VIEW_MARK + " about Codex", "kind": "history",
                                         "source": "event-1", "certainty": "observed"}])
        s.run_finish(run["id"], "SENTINEL-SUMMARY", cost=1.0)
        first = raw_memory(s, self.me, routines.WORKING_CONTEXT, "FIRST-CONTEXT", created_at="2026-12-04T01:30:00Z")
        raw_memory(s, self.me, routines.WORKING_CONTEXT, "NOW-CONTEXT see work-" + "d" * 32, replaces=first)
        s.roster_render()
        (self.home / "roster" / "self.md").write_text("DISK-ONLY-TEXT")  # a stale disk copy (ruling d: not shown)
        (self.home / "roster" / "views").mkdir(exist_ok=True)
        (self.home / "roster" / "views" / "david.md").write_text("SENTINEL-VIEW")
        (self.home / "prompt.local.md").write_text("HOME-RULE-TEXT")
        sharedstatus.write(self.store, paused=None)

    def get(self, path, token=TOKEN):
        with mock.patch.object(lookout, "datetime", _FixedClock):
            return lookout.route(str(self.root), path, agents={}, inside=token)


class OffByDefault(_Home):
    PATHS = ("/", "/e/vesper", "/diagnostics", "/team", "/projects", "/nope")

    def test_without_the_flag_inside_is_the_plain_404(self):
        _, missing = self.get("/nope", token=None)
        for path in ("/inside", "/inside/vesper", "/inside?k=" + TOKEN, "/inside/vesper?k=" + TOKEN):
            code, body = self.get(path, token=None)
            self.assertEqual(code, 404, path)
            self.assertEqual(body, missing, path)

    def test_flag_changes_no_other_page_byte_for_byte(self):
        for path in self.PATHS:
            self.assertEqual(self.get(path, token=None), self.get(path, token=TOKEN), path)

    def test_lookout_without_the_flag_never_imports_inside(self):
        code = ("import sys; from synthetics import lookout\n"
                "for p in %r: lookout.route(%r, p, agents={})\n"
                "print('synthetics.inside' in sys.modules)" % (self.PATHS + ("/inside",), str(self.root)))
        out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.strip(), "False", out.stderr)


class Token(_Home):
    def test_missing_or_wrong_token_is_404_like_any_unknown_page(self):
        _, missing = self.get("/nope")
        for path in ("/inside", "/inside/vesper", "/inside?k=wrong", "/inside/vesper?k=" + TOKEN[:-1],
                     "/inside/vesper?x=" + TOKEN, "/inside/vesper/more?k=" + TOKEN, "/inside/nobody?k=" + TOKEN):
            code, body = self.get(path)
            self.assertEqual(code, 404, path)
            self.assertEqual(body, missing, path)

    def test_right_token_opens_list_and_home_and_links_keep_it(self):
        code, body = self.get("/inside?k=" + TOKEN)
        self.assertEqual(code, 200)
        self.assertIn("/inside/vesper?k=" + TOKEN, body)
        code, body = self.get("/inside/vesper?k=" + TOKEN)
        self.assertEqual(code, 200)
        self.assertIn("/inside?k=" + TOKEN, body)

    def test_no_other_page_links_to_inside(self):
        for path in OffByDefault.PATHS[:-1]:
            self.assertNotIn("/inside", self.get(path)[1], path)


class Whitelist(_Home):
    def test_only_whitelisted_tables_are_read(self):
        seen = []
        real = inside._authorizer

        def spy(action, arg1, arg2, dbname, source):
            if action == sqlite3.SQLITE_READ:
                seen.append((arg1, arg2))
            return real(action, arg1, arg2, dbname, source)
        with mock.patch.object(inside, "_authorizer", spy):
            self.get("/inside/vesper?k=" + TOKEN)
        self.assertTrue(seen)
        self.assertEqual(set(t for t, _ in seen) - set(inside.TABLES), {"roster_log"})
        self.assertEqual(set(c for t, c in seen if t == "roster_log"), {"seq", "kind", "at", "body"})
        self.assertEqual(set(inside.TABLES), {"identity", "memories", "entities"})

    def test_other_tables_and_writes_are_refused_on_the_connection(self):
        conn = inside.connect(self.home)
        self.addCleanup(conn.close)
        self.assertTrue(conn.execute("SELECT count(*) FROM memories").fetchone()[0] > 0)
        for table in ("events", "outbox", "runs", "works", "questions", "roster_log", "audit"):
            with self.assertRaises(sqlite3.DatabaseError, msg=table):
                conn.execute("SELECT * FROM %s" % table).fetchall()
        for column in ("id", "author", "run"):  # roster_log: only seq, kind, at, body
            with self.assertRaises(sqlite3.DatabaseError, msg=column):
                conn.execute("SELECT %s FROM roster_log" % column).fetchall()
        with self.assertRaises(sqlite3.DatabaseError):
            conn.execute("DELETE FROM memories")
        with self.assertRaises(sqlite3.DatabaseError):  # any other action (ATTACH, PRAGMA) is denied too
            conn.execute("ATTACH DATABASE ':memory:' AS other")
        with self.assertRaises(inside.InsideError):
            inside._rows(conn, "events")

    def test_no_private_text_and_no_view_file_is_served(self):
        body = self.get("/inside/vesper?k=" + TOKEN)[1]
        for sentinel in PRIVATE:
            self.assertNotIn(sentinel, body)
        listed = self.get("/inside?k=" + TOKEN)[1]
        for sentinel in PRIVATE:
            self.assertNotIn(sentinel, listed)

    def test_reading_writes_nothing(self):
        def snap():
            return {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in self.home.rglob("*")
                    if p.is_file() and not p.name.endswith(("-wal", "-shm"))}
        self.store.close()
        before = snap()
        self.get("/inside/vesper?k=" + TOKEN)
        self.assertEqual(before, snap())

    def test_working_context_name_matches_the_engine(self):
        self.assertEqual(inside.WORKING_CONTEXT, routines.WORKING_CONTEXT)


class SelfRowsOnly(_Home):
    """Codex ruling on question-ef78cda2 (b): roster_log is read through SELF_QUERY only; views never appear."""

    ROUTES = ("/inside", "/inside/vesper", "/inside/vesper?k=%s&q=%s" % (TOKEN, VIEW_MARK),
              "/inside/vesper?k=%s&subject=david" % TOKEN, "/inside?k=%s&q=%s" % (TOKEN, VIEW_MARK))

    def test_fixture_really_holds_view_rows(self):
        kinds = [k for (k,) in self.store.db.execute("SELECT kind FROM roster_log")]
        self.assertIn("view", kinds)
        self.assertIn(VIEW_MARK, " ".join(b for (b,) in self.store.db.execute("SELECT body FROM roster_log")))

    def test_view_text_never_appears_on_any_inside_response(self):
        for path in self.ROUTES:
            path = path if "?" in path else path + "?k=" + TOKEN
            code, body = self.get(path)
            self.assertNotIn(VIEW_MARK, body, path)
            self.assertNotIn("SENTINEL-VIEW", body, path)
        self.assertEqual(self.get("/inside/vesper?k=" + TOKEN)[0], 200)
        data = inside.read(self.home, inside.company_state(self.root))  # every part, identity included
        self.assertNotIn(VIEW_MARK, json.dumps(data))

    def test_the_query_constant_itself_returns_only_self_rows(self):
        self.assertEqual(inside.SELF_QUERY, "SELECT seq, kind, at, body FROM roster_log WHERE kind='self'")
        conn = inside.connect(self.home)
        self.addCleanup(conn.close)
        rows = conn.execute(inside.SELF_QUERY).fetchall()
        self.assertTrue(rows)
        self.assertEqual({r[1] for r in rows}, {"self"})
        self.assertNotIn(VIEW_MARK, json.dumps(rows))

    def test_self_rows_drops_any_other_kind_it_is_handed(self):
        conn = inside.connect(self.home)
        self.addCleanup(conn.close)
        with mock.patch.object(inside, "SELF_QUERY", "SELECT seq, kind, at, body FROM roster_log"):
            rows = inside.self_rows(conn)
        self.assertEqual({r["kind"] for r in rows}, {"self"})
        self.assertNotIn(VIEW_MARK, json.dumps(rows))


class SelfParity(_Home):
    """Ruling (c): the page's self notes are the self file a session gets (Store.roster_rendered), IDs left out."""

    def expected(self):
        rendered = self.store.roster_rendered()["self"]
        self.assertRegex(rendered, r" \[ro-[0-9a-f]{32}\]")
        return re.sub(r" \[ro-[0-9a-f]{32}\]$", "", rendered, flags=re.M)

    def test_same_text_as_the_session_gets(self):
        got = inside.read(self.home, inside.company_state(self.root))["self_file"]
        self.assertTrue(got["live"])
        self.assertEqual(got["text"], self.expected())
        self.assertNotRegex(got["text"], r"\[ro-")

    def test_same_text_when_the_file_is_trimmed_to_its_budget(self):
        run = self.store.run_begin()
        session = Store(self.home, run_id=run["id"])
        self.addCleanup(session.close)
        for i in range(60):
            session.self_note("how-i-work" if i % 3 else "commitments", "note %02d %s" % (i, "x" * 90),
                              source="test %d" % i)
            session.memory_put(self.me, "fact %02d" % i, "value %02d" % i, source="test")
        self.store.run_finish(run["id"], "done", cost=0.1)
        want = self.expected()
        self.assertIn("_(truncated:", want)
        got = inside.read(self.home, inside.company_state(self.root))["self_file"]
        self.assertEqual(got["text"], want)
        self.assertIn(got["at"], [a for (a,) in self.store.db.execute("SELECT max(at) FROM roster_log WHERE kind='self'")])


class OldHomeFallsBackToDisk(unittest.TestCase):
    """Ruling (d): only a home with no self rows (or no roster_log table) shows the dated disk copy."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "old"
        store = Store(self.home)
        store.initialize("Old", "maintainer", "Old home")
        sharedstatus.write(store, paused=None)
        store.close()
        (self.home / "roster" / "views").mkdir(parents=True, exist_ok=True)
        (self.home / "roster" / "self.md").write_text("DISK-SELF-TEXT")
        (self.home / "roster" / "views" / "david.md").write_text("SENTINEL-VIEW")
        os.utime(self.home / "roster" / "self.md", (1764892800, 1764892800))  # 2025-12-05T00:00:00Z

    def page(self):
        with mock.patch.object(lookout, "datetime", _FixedClock):
            return lookout.route(str(self.root), "/inside/old?k=" + TOKEN, agents={}, inside=TOKEN)

    def check(self):
        code, body = self.page()
        self.assertEqual(code, 200)
        self.assertIn("DISK-SELF-TEXT", body)
        self.assertIn("as last saved to disk", body)
        self.assertIn("2025-12-05 00:00Z", body)
        self.assertNotIn("SENTINEL-VIEW", body)

    def test_no_self_rows(self):
        self.check()

    def test_no_roster_log_table(self):
        conn = sqlite3.connect(str(self.home / "state.sqlite3"))
        conn.execute("DROP TABLE roster_log")
        conn.commit()
        conn.close()
        self.check()


class Content(_Home):
    def page(self):
        return self.get("/inside/vesper?k=" + TOKEN)[1]

    def text(self, body):
        return re.sub(r"<[^>]+>", "", body)

    def test_parts_one_to_three(self):
        body = self.page()
        for part in ("Who it thinks it is", "What it is working from now", "How it works"):
            self.assertIn(part, body)
        self.assertIn("Keep Synthetics well", body)                 # purpose
        self.assertIn("Its official company profile", body)
        self.assertIn("Also called vesper", body)
        self.assertIn("HOME-RULE-TEXT", body)                       # prompt.local.md
        self.assertIn("NOW-CONTEXT", body)                          # current working context
        self.assertNotIn("FIRST-CONTEXT", body)                     # the one it replaced
        self.assertIn("replaces an earlier one from", body)
        self.assertIn("SELF-NOTE-TEXT", body)                       # self notes from roster_log
        self.assertIn("as each session gets them", body)
        self.assertNotIn("DISK-ONLY-TEXT", body)                    # the stale disk copy is not shown
        self.assertNotIn("as last saved to disk", body)
        self.assertIn("NEW-PROCEDURE", body)
        self.assertIn("LIKES-TEA", body)
        self.assertNotIn("OLD-PROCEDURE", body)                     # superseded hidden
        self.assertNotIn("JOURNAL-FACT", body)                      # the journal is S2
        self.assertLess(body.index("LIKES-TEA"), body.index("NEW-PROCEDURE"))  # newest first

    def test_ids_only_in_tooltips_and_names_for_people(self):
        visible = self.text(self.page())
        self.assertEqual(re.findall(r"\b(?:memory|event|run|work|message|question|employee)-[0-9a-f]{8,}", visible),
                         [])
        self.assertIn("NEW-PROCEDURE by (Codex)", visible)
        self.assertIn("(a work)", visible)

    def test_project_note_ids_become_words(self):
        body = self.page()
        visible = self.text(body)
        self.assertEqual(re.findall(r"\bpm-[0-9a-f]{8,}", visible), [])
        self.assertIn("PM-NOTE (project note) and (project note)", visible)
        self.assertIn("<span title='pm-%s'>(project note)</span>" % ("c" * 32), body)
        self.assertIn("<span title='pm-cafe0123'>(project note)</span>", body)
        self.assertIn("<span title='pm-%s'>(project note)</span>" % ("d" * 32), body)   # the source line too

    def test_project_note_word_edges(self):
        words = lambda t: lookout._inside_words(t, {})  # noqa: E731
        self.assertEqual(words("see pm-1234567"), "see pm-1234567")            # under 8 hex: not an ID
        self.assertEqual(words("xpm-12345678"), "xpm-12345678")                # not at a word start
        self.assertEqual(words("pm-12345678."), "<span title='pm-12345678'>(project note)</span>.")
        self.assertEqual(words("<pm-12345678>"), "&lt;<span title='pm-12345678'>(project note)</span>&gt;")

    def test_secret_is_masked_at_render(self):
        self.assertEqual(inside.mask("x password=hunter2zzz y"), "x password=[hidden] y")
        self.assertEqual(inside.mask("plain words"), "plain words")
        with mock.patch.object(inside, "HOW_KINDS", ("procedure", "preference", "fact")):
            body = self.page()
        self.assertIn("JOURNAL-FACT password=[hidden]", body)
        self.assertNotIn("hunter2zzz", body)

    def test_company_host_rule_is_shown(self):
        rules = inside.standing_rules(self.home, {"policies": {"host.rules": {"text": "COMPANY-RULE"}}})
        self.assertEqual(rules, [("Company rule for every home", "COMPANY-RULE"), ("This home's own rules",
                                                                                   "HOME-RULE-TEXT")])

    def test_unreadable_home_says_so(self):
        (self.root / "empty").mkdir()
        (self.root / "empty" / "runtime.state.json").write_text("{}")
        code, body = self.get("/inside/empty?k=" + TOKEN)
        self.assertEqual(code, 200)
        self.assertIn("can't be read", body)


class ReadEdges(unittest.TestCase):
    """read() on a bare home: order within one kind, and a working context that was replaced by something else."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "bare"
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        self.me = self.store.initialize("Bare", "maintainer", "Bare home")["id"]

    def test_how_is_newest_first_within_one_kind(self):
        raw_memory(self.store, self.me, "step", "OLDER-STEP", kind="procedure", created_at="2026-12-01T00:00:00Z")
        raw_memory(self.store, self.me, "step", "NEWER-STEP", kind="procedure", created_at="2026-12-03T00:00:00Z")
        self.assertEqual([m["value"] for m in inside.read(self.home)["how"]], ["NEWER-STEP", "OLDER-STEP"])

    def test_a_replaced_working_context_is_never_shown(self):
        gone = raw_memory(self.store, self.me, routines.WORKING_CONTEXT, "GONE-CONTEXT",
                          created_at="2026-12-01T00:00:00Z")
        raw_memory(self.store, self.me, "a note", "NOT-A-CONTEXT", replaces=gone)
        self.assertIsNone(inside.read(self.home)["working_context"])


class UrlFileAndServer(_Home):
    def test_url_file_is_0600_and_replaced(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        path = self.root / inside.URL_FILE
        inside.write_url(path, "http://127.0.0.1:1/inside?k=a")
        inside.write_url(path, "http://127.0.0.1:1/inside?k=b")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.read_text(), "http://127.0.0.1:1/inside?k=b\n")
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".")], [])

    def test_tokens_differ_per_start(self):
        self.assertNotEqual(inside.new_token(), inside.new_token())
        self.assertGreaterEqual(len(inside.new_token()), 32)

    def test_served_with_token(self):
        ready = threading.Event()
        box = {}

        def on_ready(server):
            box["server"] = server
            ready.set()
        thread = threading.Thread(target=lookout.serve, args=(self.root,),
                                  kwargs={"port": 0, "ready": on_ready, "inside": TOKEN}, daemon=True)
        thread.start()
        self.assertTrue(ready.wait(10))
        server = box["server"]
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:%d" % server.server_address[1]
        with urllib.request.urlopen(base + "/inside/vesper?k=" + TOKEN, timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("NOW-CONTEXT", r.read().decode())
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(base + "/inside/vesper", timeout=10)
        self.assertEqual(cm.exception.code, 404)

    def test_cli_refuses_url_file_without_flag(self):
        out = subprocess.run([sys.executable, "-m", "synthetics", "--home", str(self.home), "web", "--port", "0",
                              "--inside-url-file", str(self.root / "x")], cwd=str(ROOT), capture_output=True,
                             text=True, timeout=60)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("--inside-url-file needs --inside", out.stderr)
        self.assertFalse((self.root / "x").exists())


class LanternStaysMemoryFree(LanternBase):
    """Ruling 1: what Inside shows never reaches the telemetry export."""

    def test_memories_self_file_and_rules_never_leave(self):
        store, emp = self.make_home()
        run = store.run_begin()
        session = Store(Path(self.homes[emp]["home"]), run_id=run["id"])
        self.addCleanup(session.close)
        session.memory_put(emp, "how", "PROCEDURE-CANARY", kind="procedure", source="SOURCE-CANARY")
        session.memory_put(emp, "fact", "FACT-CANARY", source="test")
        session.self_note("how-i-work", "SELFNOTE-CANARY", source="test")
        store.run_finish(run["id"], "done", cost=0.1)
        raw_memory(store, emp, routines.WORKING_CONTEXT, "CONTEXT-CANARY")
        store.roster_render()
        Path(self.homes[emp]["home"], "prompt.local.md").write_text("RULE-CANARY")
        self.write_config()
        self.once()
        sent = self.ingest.sent_bytes()
        self.assertTrue(sent)
        for canary in (b"PROCEDURE-CANARY", b"SOURCE-CANARY", b"FACT-CANARY", b"SELFNOTE-CANARY", b"CONTEXT-CANARY",
                       b"RULE-CANARY", b"working_context"):
            self.assertNotIn(canary, sent, canary)

    def test_lantern_never_imports_inside(self):
        text = Path(lantern.__file__).read_text()
        self.assertNotIn("import inside", text)
        self.assertNotIn("synthetics.inside", text)
        self.assertNotIn("inside.", text)


if __name__ == "__main__":
    unittest.main()
