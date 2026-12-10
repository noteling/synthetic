"""Storage P4a: the host side of company mode (projectmirror.py; k1-k3 in projectservice.py).

With Postgres (tests/pgcluster.py), through projectservice.dispatch in process, as the relay routes it:
k1 heads on the list route, k2 source bytes on the entries page, k3 capture over a token (ingest), the host mirror
(log.jsonl/view.md equal to the owner's export; incremental; rebuilt on redaction), revocation removing the mirror
(two homes on one root; a revoked token), the snapshot's stale fallback, and the board scan through heads.
Without Postgres: bind is refused in company mode before anything is written, and a single box drains nothing.
"""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import board, capture, projectmirror, projectservice, projecttools, remoteproject
from synthetics.projects import ProjectError, ProjectStore
from synthetics.store import Store

from tests import test_company_project as tcp
from tests.pgcluster import PgDatabase

TOKEN = tcp.TOKEN


def post(topic="t", body="b", mentions=None):
    b = {"topic": topic, "body": body}
    if mentions:
        b["mentions"] = mentions
    return {"kind": "post", "body": b}


def source(home, text="hello", src="fieldpost", role="human"):
    return {"kind": "source", "bytes": text,
            "body": {"origin": {"home": home, "event_id": "event-x", "source": src, "role": role},
                     "capture": {"mode": "tag", "binding_id": None}, "quote_source": "event"}}


# ---- without Postgres -------------------------------------------------------------------------------------------
class BindRefused(tcp.Home):
    def test_bind_in_company_mode_writes_nothing(self):
        tcp.make_company(self.home)
        with mock.patch.object(remoteproject, "urllib_transport", tcp.Scripted()), Store(self.home) as store:
            with self.assertRaises(ProjectError) as cm:
                capture.bind(store, "p", thread="t-1", source_prefixes=[], by="op", reason="r")
            self.assertEqual(cm.exception.code, "operator_only")
            self.assertEqual(capture.bindings(store, include_ended=True), [])

    def test_single_box_drain_is_a_no_op_with_no_call(self):
        with mock.patch.object(remoteproject, "urllib_transport", tcp.Scripted(down=True)) as t, \
                Store(self.home) as store:
            self.assertEqual(projectmirror.drain(store, force=True), {"mode": "single"})
            self.assertEqual(t.calls, [])


class IngestOnlyFromTheDrain(tcp.Home):
    """k3 (a): only the engine's capture drain sends ingest; no MCP tool accepts or forwards it."""

    def test_no_mcp_tool_takes_an_ingest_argument(self):
        from synthetics import floortools, mcp

        def names(schema):
            if isinstance(schema, dict):
                for k, v in schema.items():
                    if k == "properties" and isinstance(v, dict):
                        yield from v
                    yield from names(v)
            elif isinstance(schema, list):
                for v in schema:
                    yield from names(v)
        for tool in mcp.TOOLS + floortools.TOOLS:
            self.assertNotIn("ingest", set(names(tool.get("inputSchema"))), tool["name"])

    def test_a_tool_append_never_forwards_ingest(self):
        tcp.make_company(self.home)
        script = tcp.Scripted({("POST", "/v1/project/p/append"): (200, {"ids": ["pm-1"], "head_seq": 1})})
        with mock.patch.object(remoteproject, "urllib_transport", script), Store(self.home) as store:
            try:
                projecttools.call(store, "project_memory_append", {
                    "project": "p", "key": "k1", "ingest": True,
                    "entries": [{"kind": "lesson", "body": {"statement": "s", "applies_when": "a",
                                                            "uncertainty": "u"}}]})
            except Exception:  # noqa: BLE001 - refusing is fine too; what matters is what went out
                pass
        for c in script.calls:
            self.assertNotIn("ingest", c.body or {}, c.path)

    def test_only_the_capture_drain_calls_ingest(self):
        import re
        root = Path(capture.__file__).parent
        callers = sorted(f.name for f in root.glob("*.py") if re.search(r"\.ingest\(", f.read_text()))
        self.assertEqual(callers, ["capture.py"])


class RetiredReaderMarkers(tcp.Home):
    """Codex 12-10: a marker of an employee whose home is gone (or retired) goes on the next owner-CLI drain."""

    def mirror(self, readers):
        d = self.home.parent / "projects" / "p"
        (d / projectmirror.READERS).mkdir(parents=True)
        for r in readers:
            (d / projectmirror.READERS / r).touch()
        for name in (projectmirror.MIRROR_FILE,) + projectmirror.EXPORTS:
            (d / name).write_text("x")
        return d

    def test_a_gone_homes_marker_is_pruned_and_a_live_ones_stays(self):
        d = self.mirror([self.me, "emp-gone"])
        with Store(self.home) as store:
            out = projectmirror.prune(store)
        self.assertEqual((out["markers_removed"], out["removed"]), (["p/emp-gone"], []))
        self.assertTrue((d / projectmirror.READERS / self.me).exists())
        self.assertTrue((d / "log.jsonl").exists())

    def test_a_retired_employees_marker_is_pruned_and_the_last_takes_the_files(self):
        home2 = self.home.parent / "home2"
        with Store(home2) as s2:
            other = s2.initialize("Other", "member")["id"]
        d = self.mirror([other])
        from synthetics import roster
        with mock.patch.object(roster, "company_state_for_home",
                               lambda h: {"people": {other: {"id": other, "retired": True}}}), \
                Store(self.home) as store:
            out = projectmirror.prune(store)
        self.assertEqual((out["markers_removed"], out["removed"]), (["p/%s" % other], ["p"]))
        for name in (projectmirror.MIRROR_FILE,) + projectmirror.EXPORTS:
            self.assertFalse((d / name).exists(), name)

    def test_a_live_home_that_is_not_retired_keeps_its_marker(self):
        home2 = self.home.parent / "home2"
        with Store(home2) as s2:
            other = s2.initialize("Other", "member")["id"]
        self.mirror([other])
        with Store(self.home) as store:
            self.assertEqual(projectmirror.prune(store)["markers_removed"], [])

    def test_mirror_drain_is_owner_only(self):
        from synthetics import authority
        self.assertIn("project mirror-drain", authority.OWNER_ONLY)
        with mock.patch.object(authority, "owner_only", side_effect=authority.AuthorityError("owner_only", "no")):
            from synthetics import cli
            ns = type("A", (), {"project_command": "mirror-drain"})()
            with Store(self.home) as store, self.assertRaises(authority.AuthorityError):
                cli.project_command(store, ns)


class ScanNeverPastItsHead(tcp.Home):
    def test_an_entry_after_the_head_it_read_is_left_for_the_next_scan(self):
        with Store(self.home) as store:
            with capture.open_project(store, "p") as ps:
                ps.append([post("one", "x", mentions=[self.me])], author="emp-other")
            board.scan(store)  # first scan: cursor at head 1
            with capture.open_project(store, "p") as ps:
                ps.append([post("two", "x", mentions=[self.me])], author="emp-other")
                ps.append([post("three", "x", mentions=[self.me])], author="emp-other")
            real = ProjectStore.head_seq
            with mock.patch.object(ProjectStore, "head_seq", lambda s: real(s) - 1):  # a post lands after the head read
                first = board.scan(store)
            second = board.scan(store)
            third = board.scan(store)
        self.assertEqual((len(first), len(second), third), (1, 1, []))


class MirrorWithoutServer(tcp.Home):
    def test_unreachable_server_leaves_the_mirror_and_records_no_success(self):
        tcp.make_company(self.home)
        with mock.patch.object(remoteproject, "urllib_transport", tcp.Scripted(down=True)), \
                Store(self.home) as store:
            out = projectmirror.drain(store, force=True)
            self.assertEqual(out, {"error": "project_unreachable"})
            self.assertIsNone(projectmirror.synced_at(store))

    def test_drain_polls_at_most_every_30_seconds(self):
        tcp.make_company(self.home)
        script = tcp.Scripted({("GET", "/v1/project"): (200, {"projects": [], "heads": {}})})
        t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        with mock.patch.object(remoteproject, "urllib_transport", script), Store(self.home) as store:
            projectmirror.drain(store, now=t0)
            self.assertEqual(projectmirror.drain(store, now=t0 + timedelta(seconds=29)), {"skipped": True})
            projectmirror.drain(store, now=t0 + timedelta(seconds=31))
        self.assertEqual(len(script.calls), 2)


# ---- with Postgres ----------------------------------------------------------------------------------------------
class Base(PgDatabase, tcp.Home):
    def setUp(self):
        tcp.Home.setUp(self)
        self.pg_setup()
        self.ops = ProjectStore(Path(self.temp.name) / "ops" / "p" / "memory.sqlite3", "p", backend=self.owner())
        self.addCleanup(self.ops.close)
        self.ops.grant(self.me, "write", by="op")
        self.svc = tcp.Service(self.app_dsn, {TOKEN: ("tenant-a", self.me), "tok-other": ("tenant-a", "emp-other")})
        tcp.make_company(self.home)
        self.cfg = remoteproject.load_config(self.home)
        patch = mock.patch.object(remoteproject, "urllib_transport", self.svc)
        patch.start()
        self.addCleanup(patch.stop)

    def rp(self, token=None, project="p"):
        cfg = self.cfg
        if token is not None:
            cfg = remoteproject.CompanyConfig(cfg.server, cfg.tenant, cfg.token_file, token)
        return remoteproject.RemoteProject(cfg, project, me=self.svc.tokens[token or TOKEN][1], transport=self.svc)

    def raw(self, method, path, body=None, query=None, employee=None):
        return projectservice.dispatch(self.app_dsn, "tenant-a", employee or self.me, method, path, query or {},
                                       body)

    def second_home(self, token="tok-home2", grant="read"):
        home = Path(self.temp.name) / "home2"
        with Store(home) as store:
            other = store.initialize("Other", "member")["id"]
        os.chmod(home, 0o700)
        tcp.make_company(home, token=token)
        self.svc.tokens[token] = ("tenant-a", other)
        if grant:
            self.ops.grant(other, grant, by="op")
        return home, other

    def drain(self, home=None):
        with Store(home or self.home) as store:
            return projectmirror.drain(store, force=True)

    def pdir(self, home=None):
        return Path(home or self.home).parent / "projects" / "p"


class Service(Base):
    def test_k1_heads_ride_the_list_for_readers_only(self):
        self.rp().append([post()], author=self.me)
        status, out = self.raw("GET", "/v1/project")
        self.assertEqual(status, 200)
        self.assertEqual(out["projects"], ["p"])
        self.assertEqual(set(out["heads"]["p"]), {"head_seq", "redact_gen", "last_at"})
        self.assertEqual((out["heads"]["p"]["head_seq"], out["heads"]["p"]["redact_gen"]), (1, 0))
        self.assertEqual(out["heads"]["p"]["last_at"], self.ops.last_at())
        status, other = self.raw("GET", "/v1/project", employee="emp-other")
        self.assertEqual(other, {"projects": [], "heads": {}})

    def test_k1_redaction_moves_redact_gen(self):
        out = self.rp().ingest([source(self.me)], key="capture:%s:e1" % self.me)
        self.ops.redact(out["ids"][0], reason="r", by="op")
        self.assertEqual(self.raw("GET", "/v1/project")[1]["heads"]["p"]["redact_gen"], 1)

    def test_k2_entries_carry_source_bytes_and_redacted_ones_are_empty(self):
        out = self.rp().ingest([source(self.me, "secret words")], key="capture:%s:e1" % self.me)
        page = self.raw("GET", "/v1/project/p/entries", query={"after": "0"})[1]
        self.assertEqual(page["entries"][0]["bytes"], "secret words")
        self.ops.redact(out["ids"][0], reason="r", by="op")
        page = self.raw("GET", "/v1/project/p/entries", query={"after": "0"})[1]
        self.assertEqual(page["entries"][0]["bytes"], "")
        self.assertNotIn("secret words", json.dumps(page))

    def test_k2_plain_entries_still_match_the_owner(self):
        self.rp().ingest([source(self.me)], key="capture:%s:e1" % self.me)
        self.assertEqual(self.rp().entries(), self.ops.entries())

    def test_k3_ingest_sets_the_author_and_via(self):
        out = self.rp().ingest([source(self.me, src="telegram")], key="capture:%s:e1" % self.me)
        e = self.ops.entries()[-1]
        self.assertEqual(e["author"], "ingest:telegram")
        self.assertEqual(e["body"]["capture"]["via"], self.me)
        self.assertEqual(self.ops.source_bytes(out["ids"][0]), b"hello")
        again = self.rp().ingest([source(self.me, src="telegram")], key="capture:%s:e1" % self.me)
        self.assertTrue(again.get("replayed"))

    def test_k3_refusals(self):
        cases = [
            ({"batch": [post()], "ingest": True}, 400, "bad_ingest"),
            ({"batch": [source("emp-other")], "ingest": True}, 403, "ingest_home_mismatch"),
            ({"batch": [source(self.me, src="a"), source(self.me, src="b")], "ingest": True}, 400, "bad_ingest"),
            ({"batch": [source(self.me)], "ingest": True, "key": "capture:emp-other:e1"}, 400, "bad_ingest"),
            ({"batch": [source(self.me)], "ingest": True, "operator": True}, 400, "bad_ingest"),
            ({"batch": [source(self.me)], "ingest": True, "author": "ingest:x"}, 400, "bad_ingest"),
            ({"batch": [source(self.me, src="a\nb")], "ingest": True}, 400, "bad_ingest"),
        ]
        for body, status, code in cases:
            got = self.raw("POST", "/v1/project/p/append", body)
            self.assertEqual((got[0], got[1].get("error")), (status, code), body)
        self.assertEqual(self.ops.head_seq(), 0)

    def test_k3_needs_a_write_grant(self):
        self.ops.grant("emp-other", "read", by="op")
        got = self.raw("POST", "/v1/project/p/append", {"batch": [source("emp-other")], "ingest": True},
                       employee="emp-other")
        self.assertEqual((got[0], got[1]["error"]), (403, "no_grant"))
        self.assertEqual(self.ops.head_seq(), 0)

    def test_capture_drain_lands_through_ingest(self):
        with Store(self.home) as store:
            event = store.feed("david", "please build it", source="fieldpost", external_id="m1", project="p")
            capture.capture_drain(store)
            self.assertFalse(capture.has_pending(store))
        e = self.ops.entries()[-1]
        self.assertEqual((e["kind"], e["author"]), ("source", "ingest:fieldpost"))
        self.assertEqual(e["body"]["origin"]["event_id"], event["id"])
        self.assertEqual(e["body"]["capture"]["via"], self.me)

    def test_refused_capture_stays_pending_and_visible(self):
        self.ops.revoke(self.me, by="op")
        self.ops.grant(self.me, "read", by="op")
        with Store(self.home) as store:
            store.feed("david", "x", source="fieldpost", external_id="m1", project="p")
            capture.capture_drain(store)
            self.assertTrue(capture.has_pending(store))
            self.assertTrue(capture.capture_status(store)["failing"])
        self.assertEqual(self.ops.head_seq(), 0)


class Mirror(Base):
    def test_mirror_exports_equal_the_owner_export(self):
        rp = self.rp()
        rp.append([post("a", "one")], author=self.me)
        rp.ingest([source(self.me, "quoted")], key="capture:%s:e1" % self.me)
        old = os.umask(0o022)  # the files are 0600 whatever the engine's umask
        try:
            out = self.drain()
        finally:
            os.umask(old)
        self.assertEqual(out["updated"], ["p"])
        self.ops.export(rebuild=True)
        d = self.pdir()
        self.assertEqual((d / "log.jsonl").read_bytes(), self.ops.export_path.read_bytes())
        self.assertEqual((d / "view.md").read_text(), self.ops.view())
        for name in ("log.jsonl", "view.md", "mirror.sqlite3"):
            self.assertEqual(os.stat(d / name).st_mode & 0o077, 0, name)
        self.assertFalse((d / "memory.sqlite3").exists())

    def test_incremental_then_unchanged(self):
        self.rp().append([post("a")], author=self.me)
        self.drain()
        self.rp().append([post("b")], author=self.me)
        self.assertEqual(self.drain()["updated"], ["p"])
        self.assertEqual(self.drain()["updated"], [])
        self.ops.export(rebuild=True)
        self.assertEqual((self.pdir() / "log.jsonl").read_bytes(), self.ops.export_path.read_bytes())

    def test_redaction_rebuilds_and_the_text_leaves_the_host(self):
        out = self.rp().ingest([source(self.me, "secret words")], key="capture:%s:e1" % self.me)
        self.drain()
        self.assertIn("secret words", (self.pdir() / "log.jsonl").read_text())
        self.ops.redact(out["ids"][0], reason="r", by="op")
        self.drain()
        self.assertNotIn("secret words", (self.pdir() / "log.jsonl").read_text())
        self.assertNotIn(b"secret words", (self.pdir() / "mirror.sqlite3").read_bytes())
        self.ops.export(rebuild=True)
        self.assertEqual((self.pdir() / "log.jsonl").read_bytes(), self.ops.export_path.read_bytes())

    def test_revoke_removes_the_mirror_only_when_no_reader_is_left(self):
        home2, other = self.second_home()
        self.rp().append([post()], author=self.me)
        self.drain()
        self.drain(home2)
        self.ops.revoke(self.me, by="op")
        self.assertEqual(self.drain()["removed"], [])
        self.assertTrue((self.pdir() / "log.jsonl").exists())  # home2 still reads p
        self.ops.revoke(other, by="op")
        self.assertEqual(self.drain(home2)["removed"], ["p"])
        for name in ("log.jsonl", "view.md", "mirror.sqlite3"):
            self.assertFalse((self.pdir() / name).exists(), name)

    def test_a_revoked_token_removes_its_mirrors(self):
        self.rp().append([post()], author=self.me)
        self.drain()
        del self.svc.tokens[TOKEN]
        self.assertEqual(self.drain()["removed"], ["p"])
        self.assertFalse((self.pdir() / "log.jsonl").exists())

    def test_a_local_project_file_is_never_mirrored_over(self):
        d = self.pdir()
        d.mkdir(parents=True)
        (d / "memory.sqlite3").write_bytes(b"")
        self.assertEqual(self.drain()["skipped_local"], ["p"])
        self.assertFalse((d / "log.jsonl").exists())

    def test_the_mirror_refuses_writes(self):
        self.rp().append([post()], author=self.me)
        self.drain()
        with Store(self.home) as store, projectmirror.open_mirror(store, "p") as ms:
            with self.assertRaises(ProjectError) as cm:
                ms.append([post()], author=self.me)
            self.assertEqual(cm.exception.code, "project_unreachable")


class StaleFallback(Base):
    def test_snapshot_reads_the_mirror_and_says_stale(self):
        self.rp().append([post("from the mirror", "b", mentions=[self.me])], author=self.me)
        self.drain()
        with Store(self.home) as store:
            up = store.context()
            self.assertNotIn("projects_stale_since", up)
            self.svc.down = True
            down = store.context()
            self.assertEqual(down["projects_stale_since"], projectmirror.synced_at(store))
            self.assertEqual([b["topic"] for b in down.get("board", [])], ["from the mirror"])
            self.assertIsNone(getattr(store, "_snapshot_reads", None))

    def test_tool_calls_never_fall_back(self):
        self.rp().append([post()], author=self.me)
        self.drain()
        self.svc.down = True
        with Store(self.home) as store:
            with self.assertRaises(ProjectError) as cm:
                capture.open_project(store, "p").state()
            self.assertEqual(cm.exception.code, "project_unreachable")
            with self.assertRaises(ProjectError) as cm:
                projecttools.call(store, "project_memory_search", {"project": "p", "query": ""})
            self.assertEqual(cm.exception.code, "project_unreachable")

    def test_another_homes_mirror_is_not_a_fallback(self):
        home2, other = self.second_home()
        self.rp().append([post()], author=self.me)
        self.drain()  # only home 1 reads p on this host
        self.svc.down = True
        with Store(home2) as store:
            down = store.context()
            self.assertEqual(down["projects_stale_since"], "never")
            self.assertNotIn("board", down)
            with self.assertRaises(ProjectError) as cm:
                projectmirror.open_mirror(store, "p")
            self.assertEqual(cm.exception.code, "project_unreachable")


class ScanThroughHeads(Base):
    def test_a_mention_wakes_once_and_an_unchanged_head_opens_nothing(self):
        home2, other = self.second_home(grant="write")
        with Store(self.home) as store:
            board.scan(store, heads=self.drain()["heads"])  # first scan: cursor at head
        self.rp(token="tok-home2").append([post("hi", "x", mentions=[self.me])], author=other)
        with Store(self.home) as store:
            heads = projectmirror.drain(store, force=True)["heads"]
            first = board.scan(store, heads=heads)
            again = board.scan(store, heads=heads)
        self.assertEqual(len(first), 1)
        self.assertEqual(again, [])
        calls = []
        real = self.svc.__call__

        def counting(method, url, headers, data, timeout):
            calls.append(url)
            return real(method, url, headers, data, timeout)
        with mock.patch.object(remoteproject, "urllib_transport", counting), Store(self.home) as store:
            board.scan(store, heads=heads)
        self.assertEqual([u for u in calls if "/v1/project/p" in u], [])


if __name__ == "__main__":
    unittest.main()
