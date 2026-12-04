"""#177 (2) Lantern: the optional telemetry exporter (docs/lantern.md; P0 reviews/i177-2/P0.md r0, Codex GO F1-F3).

Every test runs on temp homes and an in-process fake ingest that validates each line with the telemetry server's own
contract module (tests/fixtures/telemetry_contract_v1.py, pinned by sha256 from noteling/synthetics-telemetry b44aa3cc).
No network is used except test_post_against_local_http_server (127.0.0.1, the test's own server).
"""
import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from synthetics import doctor, lantern
from synthetics.store import Store

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "telemetry_contract_v1.py"
CONTRACT_SHA256 = "51d5e8f4698da9367836ad005bca8f84bab374dfb22b063ae4b154c4e6354dad"
NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
CODEX = "employee-a22b6a2a8f524cd6b6800b0a620dbe06"
URL = "https://telemetry.example.test/v1/ingest"


def load_contract():
    data = FIXTURE.read_bytes()
    if hashlib.sha256(data).hexdigest() != CONTRACT_SHA256:
        raise AssertionError("pinned telemetry contract changed: %s" % FIXTURE)
    spec = importlib.util.spec_from_file_location("telemetry_contract_v1", str(FIXTURE))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


contract = load_contract()


class Response:
    def __init__(self, status, body, headers=None):
        self.status, self.body, self.headers = status, body, headers or {}

    def read(self, n=-1):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeIngest:
    """The ingest endpoint's per-line semantics (contract.md): validate, idempotent by id + payload sha."""

    def __init__(self, module=None):
        self.contract = module or contract  # tests/test_lantern_v2.py passes the v2 contract module
        self.events = {}          # id -> validated envelope
        self.sha = {}
        self.requests = []        # (url, headers, body)
        self.script = []          # next responses: int status, "store-then-500", "down"
        self.by_token = {}        # token -> fixed status (e.g. 401)
        self.reject_ids = set()

    def __call__(self, request, timeout=None):
        body = request.data
        headers = {k.lower(): v for k, v in request.header_items()}
        self.requests.append((request.full_url, headers, body))
        token = headers.get("authorization", "")[len("Bearer "):]
        action = self.by_token.get(token) or (self.script.pop(0) if self.script else 200)
        if action == "down":
            raise urllib.error.URLError("connection refused")
        if isinstance(action, int) and action != 200:
            raise urllib.error.HTTPError(request.full_url, action, "status", {"Retry-After": "7"}, io.BytesIO(b""))
        lines = body.decode("utf-8").splitlines()
        assert len(lines) <= 500 and len(body) <= 512 * 1024, "batch over the contract limit"
        assert headers.get("content-type") == "application/x-ndjson"
        result = {"accepted": 0, "duplicate": 0, "rejected": []}
        for n, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                env = self.contract.validate_line(line)
            except self.contract.ContractError as error:
                result["rejected"].append({"line": n, "id": error.event_id, "error": str(error), "retry": False})
                continue
            if env["id"] in self.reject_ids:
                result["rejected"].append({"line": n, "id": env["id"], "error": "schema: forced", "retry": False})
                continue
            sha = self.contract.payload_sha256(env)
            if env["id"] in self.sha:
                if self.sha[env["id"]] == sha:
                    result["duplicate"] += 1
                else:
                    result["rejected"].append({"line": n, "id": env["id"], "error": "id_conflict", "retry": False})
                continue
            self.sha[env["id"]] = sha
            self.events[env["id"]] = env
            result["accepted"] += 1
        if action == "store-then-500":
            raise urllib.error.HTTPError(request.full_url, 500, "lost", {}, io.BytesIO(b""))
        return Response(200, json.dumps(result).encode())

    def of_type(self, etype):
        return [e for e in self.events.values() if e["type"] == etype]

    def sent_bytes(self):
        return b"".join(r[2] for r in self.requests)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / "company"
        self.root.mkdir()
        self.ingest = FakeIngest()
        self.homes = {}

    def make_home(self, name="vesper"):
        home = self.root / name
        store = Store(home)
        self.addCleanup(store.close)
        store.initialize(name.title(), "Maintainer")
        emp = store.identity()["id"]
        token_file = self.root / ("%s.token" % name)
        token_file.write_text("tok-%s-%s\n" % (name, "s" * 24))
        os.chmod(str(token_file), 0o600)
        self.homes[emp] = {"home": str(home), "token_file": str(token_file), "start": "all"}
        return store, emp

    def write_config(self, url=URL, **over):
        cfg = {"v": 1, "url": url, "interval_s": 30, "homes": self.homes}
        cfg.update(over)
        (self.root / "lantern").mkdir(exist_ok=True)
        (self.root / "lantern" / "config.json").write_text(json.dumps(cfg))

    def once(self, now=NOW, **kw):
        return lantern.once(self.root, now=now, opener=self.ingest, **kw)

    def state(self, emp):
        return json.loads((self.root / "lantern" / "state.json").read_text())["homes"][emp]


class OffAndConfig(Base):
    def test_t1_off_without_config_opens_nothing(self):
        store, emp = self.make_home()
        with mock.patch.object(lantern.sqlro, "connect_ro", side_effect=AssertionError("opened")):
            result = self.once()
        self.assertEqual(result, {"enabled": False, "homes": {}})
        self.assertEqual(self.ingest.requests, [])
        self.assertFalse((self.root / "lantern").exists())

    def test_t11_http_url_refused_without_insecure_dev(self):
        self.make_home()
        self.write_config(url="http://127.0.0.1:9/v1/ingest")
        with self.assertRaises(lantern.LanternError) as caught:
            self.once()
        self.assertEqual(caught.exception.code, "insecure_url")
        self.assertEqual(self.ingest.requests, [])
        result = self.once(insecure_dev=True)
        self.assertTrue(result["enabled"])
        self.assertTrue(self.ingest.requests)

    def test_config_rejects_unknown_keys_and_relative_paths(self):
        _, emp = self.make_home()
        self.write_config(extra=1)
        with self.assertRaises(lantern.LanternError):
            lantern.load_config(self.root)
        self.homes[emp]["home"] = "relative/home"
        self.write_config()
        with self.assertRaises(lantern.LanternError):
            lantern.load_config(self.root)


class Tokens(Base):
    def test_t7_group_or_world_readable_token_refused_and_token_never_echoed(self):
        store, emp = self.make_home()
        self.write_config()
        token_file = self.homes[emp]["token_file"]
        token = Path(token_file).read_text().strip()
        for mode in (0o644, 0o640, 0o604):
            os.chmod(token_file, mode)
            with mock.patch.object(lantern.sqlro, "connect_ro", side_effect=AssertionError("opened")):
                result = self.once()
            self.assertEqual(result["homes"][emp]["error"], "token_mode")
            self.assertEqual(self.ingest.requests, [])
        os.chmod(token_file, 0o600)
        self.once()
        self.assertTrue(self.ingest.requests)
        self.assertEqual(self.ingest.requests[0][1]["authorization"], "Bearer " + token)
        checked = json.dumps(lantern.check(self.root))
        status = json.dumps(lantern.status(self.root))
        state = (self.root / "lantern" / "state.json").read_text()
        for text in (checked, status, state):
            self.assertNotIn(token, text)
        self.assertEqual(os.stat(self.root / "lantern" / "state.json").st_mode & 0o777, 0o600)


class Mapping(Base):
    def build_home(self):
        store, emp = self.make_home()
        store.feed(CODEX, "please look", source="manual", external_id="m1")
        w1 = store.work_put("Build the lantern", description="DESC-CANARY", note="NOTE-CANARY", priority=7)["id"]
        store.work_put(id=w1, evidence=[{"level": "attempted", "ref": "https://github.com/noteling/synthetic/pull/9",
                                         "note": "the PR"}])
        q = store.question_ask(CODEX, "QUESTION-BODY-CANARY", work_id=w1, key="k1")
        store.question_close(q["id"], "obsolete")
        run = store.run_begin()
        session = Store(Path(self.homes[emp]["home"]), run_id=run["id"])
        self.addCleanup(session.close)
        session.work_put(id=w1, note="NOTE2-CANARY")
        session.memory_put(emp, "likes", "MEMORY-CANARY", source="test")
        session.message_send(CODEX, "MESSAGE-BODY-CANARY", work_id=w1, key="k5")
        store.run_finish(run["id"], "SUMMARY-CANARY", cost=0.25)
        idle = store.run_begin()
        store.run_finish(idle["id"], "idle", cost=None)
        return store, emp, w1

    def test_t4_every_line_valid_against_the_pinned_contract(self):
        store, emp, w1 = self.build_home()
        self.write_config()
        result = self.once()
        self.assertTrue(result["enabled"], result)
        self.assertEqual(self.state(emp)["rejected_total"], 0)
        types = {e["type"] for e in self.ingest.events.values()}
        self.assertEqual(types, {"employee.seen", "work.upsert", "work.evidence", "run.started", "run.ended",
                                 "question.opened", "question.closed"})
        ended = sorted(self.ingest.of_type("run.ended"), key=lambda e: e["seq"])
        self.assertEqual([e["data"]["cost_usd"] for e in ended], [0.25, None])
        self.assertEqual(ended[0]["data"]["attribution"], "recorded")
        self.assertEqual(ended[0]["data"]["work_ids"], [w1])
        self.assertEqual(ended[1]["data"]["attribution"], "none")
        opened = self.ingest.of_type("question.opened")[0]["data"]
        self.assertEqual((opened["to"], opened["to_kind"], opened["work_id"]), (CODEX, "employee", w1))
        closed = self.ingest.of_type("question.closed")[0]["data"]
        self.assertEqual(closed["outcome"], "withdrawn")
        upserts = [e for e in self.ingest.of_type("work.upsert") if e["data"]["work_id"] == w1]
        self.assertEqual(upserts[0]["data"]["priority"], 7)
        for e in self.ingest.events.values():
            self.assertEqual((e["source"], e["employee"]), (emp, emp))

    def test_allowlist_matches_contract_types(self):
        self.assertEqual(set(lantern.OUTPUT_ALLOWLIST), set(contract.DATA_SCHEMAS))
        for etype, keys in lantern.OUTPUT_ALLOWLIST.items():
            missing = set(contract.DATA_SCHEMAS[etype]) - keys
            self.assertTrue(keys <= set(contract.DATA_SCHEMAS[etype]), etype)
            self.assertEqual(missing, {"assigned_by"} if etype == "work.upsert" else set(), etype)  # Q5: null
        self.assertEqual(lantern.EVIDENCE_KEYS, set(contract.EVIDENCE_ITEM))

    def test_t3_canaries_never_leave(self):
        store, emp, w1 = self.build_home()
        outside = Path(tempfile.mkdtemp(prefix="CHECKDIR-CANARY-"))
        self.addCleanup(lambda: (outside / "proof.txt").unlink() or outside.rmdir())
        (outside / "proof.txt").write_text("x")
        store.work_put(id=w1, evidence=[{"level": "observed", "ref": str(outside / "proof.txt"),
                                         "note": "file proof"}])
        self.write_config()
        self.once()
        sent = self.ingest.sent_bytes()
        for canary in (b"DESC-CANARY", b"NOTE-CANARY", b"NOTE2-CANARY", b"QUESTION-BODY-CANARY", b"MEMORY-CANARY",
                       b"MESSAGE-BODY-CANARY", b"SUMMARY-CANARY", b"please look", b"CHECKDIR-CANARY", b"sha256"):
            self.assertNotIn(canary, sent, canary)
        refs = [i["ref"] for e in self.ingest.of_type("work.evidence") for i in e["data"]["items"]]
        self.assertIn("proof.txt", refs)

    def test_mask_replaces_a_secret_in_a_title(self):
        store, emp = self.make_home()
        secret = "ghp_" + "A1b2C3d4" * 5
        store.work_put("rotate " + secret)
        self.write_config()
        self.once()
        sent = self.ingest.sent_bytes()
        self.assertNotIn(secret.encode(), sent)
        titles = [e["data"]["title"] for e in self.ingest.of_type("work.upsert")]
        self.assertIn("[masked: github]", titles)
        self.assertEqual(self.state(emp)["masked"], 1)

    def test_question_closed_outcomes_and_human_to_kind(self):
        store, emp = self.make_home()
        store.feed(CODEX, "hi", source="manual", external_id="x0")
        q1 = store.question_ask(CODEX, "a?", key="k2")
        store.feed(CODEX, "answer", source="manual", external_id="x1")
        event = [e for e in store.event_pending() if e.get("external_id") == "x1"][0]
        store.question_resolve(q1["id"], event["id"])
        q2 = store.question_ask(CODEX, "b?", key="k3")
        store.feed("rowan", "answer for codex", source="manual", external_id="x2")
        proxy = [e for e in store.event_pending() if e.get("external_id") == "x2"][0]
        store.question_close(q2["id"], "rowan answered", event_id=proxy["id"])
        with mock.patch.object(lantern, "company_people", return_value={
                "people": {"david": {"id": "david", "kind": "human", "name": "David"}}, "aliases": {}}):
            store.question_ask("david", "c?", key="k4")
            self.write_config()
            self.once()
        outcomes = {e["data"]["question_id"]: e["data"]["outcome"] for e in self.ingest.of_type("question.closed")}
        self.assertEqual(outcomes[q1["id"]], "answered")
        self.assertEqual(outcomes[q2["id"]], "closed")
        kinds = {e["data"]["to"]: e["data"]["to_kind"] for e in self.ingest.of_type("question.opened")}
        self.assertEqual(kinds["david"], "human")


class F1Paths(Base):
    def test_local_ref_relative_to_root_or_basename(self):
        root = "/Users/canaryuser/projects/co"
        self.assertEqual(lantern._local_ref(root + "/vesper/workspace/r/P0.md", root), "vesper/workspace/r/P0.md")
        self.assertEqual(lantern._local_ref("/Users/canaryuser/secret/plan.md", root), "plan.md")
        self.assertEqual(lantern._local_ref("file:///Users/canaryuser/x/y.txt", root), "y.txt")
        self.assertEqual(lantern._local_ref("~/notes/z.md", root), "z.md")
        self.assertEqual(lantern.evidence_kind("/Users/canaryuser/a", "file"), ("file", True))

    def test_file_refs_and_titles_never_ship_host_paths(self):
        store, emp = self.make_home()
        inside = self.root / "vesper" / "workspace" / "evidence.txt"
        inside.parent.mkdir(parents=True, exist_ok=True)
        inside.write_text("x")
        outside_dir = Path(tempfile.mkdtemp(prefix="canaryuser-"))
        self.addCleanup(lambda: (outside_dir / "out.txt").unlink() or outside_dir.rmdir())
        (outside_dir / "out.txt").write_text("y")
        wid = store.work_put("see /Users/canaryuser/projects/x for details")["id"]
        store.work_put(id=wid, evidence=[{"level": "observed", "ref": str(inside)},
                                         {"level": "observed", "ref": str(outside_dir / "out.txt"),
                                          "note": "copied from %s/thing" % self.root}])
        self.write_config()
        self.once()
        sent = self.ingest.sent_bytes()
        self.assertNotIn(b"canaryuser", sent)
        self.assertNotIn(str(self.root).encode(), sent)
        items = [i for e in self.ingest.of_type("work.evidence") for i in e["data"]["items"]]
        self.assertEqual([(i["kind"], i["ref"]) for i in items],
                         [("file", "vesper/workspace/evidence.txt"), ("file", "out.txt")])
        self.assertEqual(items[1]["note"], "copied from thing")
        titles = [e["data"]["title"] for e in self.ingest.of_type("work.upsert")]
        self.assertIn("see ~/projects/x for details", titles)

    def test_q4_kind_table(self):
        table = {"https://github.com/noteling/synthetic/pull/184": "pr", "a" * 40: "commit",
                 "message-" + "1" * 32: "answer", "event-" + "1" * 32: "answer", "question-" + "1" * 32: "answer",
                 "memory-" + "1" * 32: "other", "run-" + "1" * 32: "other", "work-" + "1" * 32: "other",
                 "https://example.com/x": "url", "receipt:abc": "other",
                 "https://github.com/noteling/synthetic/issues/5": "url"}
        for ref, kind in table.items():
            self.assertEqual(lantern.evidence_kind(ref, None)[0], kind, ref)
        self.assertEqual(lantern.evidence_kind(None, "override")[0], "other")


class Cursor(Base):
    def test_t5_cursor_moves_only_on_200_and_resend_is_idempotent(self):
        store, emp = self.make_home()
        for n in range(5):
            store.work_put("w%d" % n)
        self.write_config()
        self.ingest.script = [500]
        result = self.once()
        self.assertEqual(result["homes"][emp]["error"], "500")
        hs = self.state(emp)
        self.assertEqual(hs["cursor"], 0)
        self.assertEqual(hs["backoff_s"], 30)
        self.assertEqual(self.ingest.events, {})
        self.assertEqual(self.once(now=NOW + timedelta(seconds=10))["homes"][emp], {"waiting_until": hs["retry_at"]})
        self.ingest.script = ["store-then-500"]
        self.once(now=NOW + timedelta(seconds=31))
        stored = len(self.ingest.events)
        self.assertGreater(stored, 0)
        self.assertEqual(self.state(emp)["backoff_s"], 60)
        self.assertEqual(self.state(emp)["cursor"], 0)
        self.once(now=NOW + timedelta(seconds=200))
        hs = self.state(emp)
        # the five upserts come back as duplicates; only the new minute's employee.seen is new
        self.assertEqual(hs["last_batch"]["duplicate"], stored - 1)
        self.assertEqual(hs["last_batch"]["accepted"], 1)
        self.assertEqual(hs["backoff_s"], 0)
        self.assertGreater(hs["cursor"], 0)
        self.assertEqual(len(self.ingest.events), stored + 1)

    def test_rejected_lines_still_move_the_cursor(self):
        store, emp = self.make_home()
        wid = store.work_put("one")["id"]
        self.write_config()
        seq = store.db.execute("SELECT MAX(seq) FROM audit WHERE action='work.put'").fetchone()[0]
        self.ingest.reject_ids = {"%s:%d" % (emp, seq)}
        self.once()
        hs = self.state(emp)
        self.assertGreaterEqual(hs["cursor"], seq)
        self.assertEqual(hs["rejected_total"], 1)
        self.assertEqual(hs["last_rejects"], [{"id": "%s:%d" % (emp, seq), "error": "schema: forced"}])

    def test_t12_backlog_drains_in_contract_sized_batches(self):
        store, emp = self.make_home()
        wid = store.work_put("bulk")["id"]
        row = store.db.execute("SELECT at, data FROM audit WHERE record_id=? ORDER BY seq DESC LIMIT 1",
                               (wid,)).fetchone()
        data = json.loads(row[1])
        with store.db:
            for n in range(10000):
                data["title"] = "bulk %d %s" % (n, "x" * 150)
                store.db.execute("INSERT INTO audit(at,action,record_id,data) VALUES (?,?,?,?)",
                                 (row[0], "work.put", wid, json.dumps(data)))
        self.write_config()
        self.once()
        upserts = self.ingest.of_type("work.upsert")
        self.assertEqual(len(upserts), 10001)
        sizes = [len(r[2].splitlines()) for r in self.ingest.requests]
        self.assertTrue(all(s <= 500 for s in sizes), sizes)
        self.assertGreaterEqual(len(self.ingest.requests), 21)
        self.assertEqual(self.state(emp)["rejected_total"], 0)
        top = store.db.execute("SELECT MAX(seq) FROM audit").fetchone()[0]
        self.assertEqual(self.state(emp)["cursor"], top)

    def test_t8_start_now_sends_snapshot_and_no_history_all_replays(self):
        store, emp = self.make_home()
        old = store.work_put("old open")["id"]
        done = store.work_put("old done")["id"]
        store.work_put(id=done, status="cancelled", cancel_reason="x")
        self.homes[emp]["start"] = "now"
        self.write_config()
        self.once()
        ids = set(self.ingest.events)
        top = store.db.execute("SELECT MAX(seq) FROM audit").fetchone()[0]
        snap = [i for i in ids if ":snap:" in i]
        self.assertEqual(sorted(snap), ["%s:snap:%d:%s" % (emp, top, old)])
        self.assertFalse([i for i in ids if i.split(":")[-1].isdigit() and ":seen:" not in i])
        self.assertEqual(self.state(emp)["cursor"], top)
        self.assertEqual(self.state(emp)["started_seq"], top)
        store.work_put(id=old, status="cancelled", cancel_reason="done elsewhere")
        self.once(now=NOW + timedelta(minutes=1))
        self.assertIn("%s:%d" % (emp, top + 1), self.ingest.events)
        other = FakeIngest()
        self.homes[emp]["start"] = "all"
        (self.root / "lantern" / "state.json").unlink()
        self.write_config()
        lantern.once(self.root, now=NOW, opener=other)
        self.assertEqual(len([e for e in other.of_type("work.upsert") if ":snap:" not in e["id"]]), 4)

    def test_f2_snapshot_and_cursor_in_one_read_transaction(self):
        store, emp = self.make_home()
        wid = store.work_put("before")["id"]
        self.homes[emp]["start"] = "now"
        self.write_config()
        writer = Store(Path(self.homes[emp]["home"]))
        self.addCleanup(writer.close)

        def between():
            writer.work_put(id=wid, title="after")

        self.once(between=between)
        self.once(now=NOW + timedelta(minutes=1))
        states = sorted(self.ingest.of_type("work.upsert"), key=lambda e: (e["data"]["updated_at"], e["id"]))
        self.assertEqual(states[-1]["data"]["title"], "after")
        snap = [e for e in states if ":snap:" in e["id"]]
        self.assertEqual([e["data"]["title"] for e in snap], ["before"])

    def test_t9_each_evidence_item_sent_once(self):
        store, emp = self.make_home()
        wid = store.work_put("ev")["id"]
        store.work_put(id=wid, evidence=[{"level": "attempted", "ref": "https://example.com/1", "note": "one"}])
        store.work_put(id=wid, note="no new evidence")
        store.work_put(id=wid, evidence=[{"level": "attempted", "ref": "https://example.com/2", "note": "two"}])
        self.write_config()
        self.once()
        notes = [[i["note"] for i in e["data"]["items"]] for e in
                 sorted(self.ingest.of_type("work.evidence"), key=lambda e: e["seq"])]
        self.assertEqual(notes, [["one"], ["two"]])
        again = FakeIngest()
        (self.root / "lantern" / "state.json").unlink()
        lantern.once(self.root, now=NOW, opener=again)
        self.assertEqual({k: v for k, v in again.sha.items() if ":seen:" not in k},
                         {k: v for k, v in self.ingest.sha.items() if ":seen:" not in k})

    def test_evidence_split_across_batches_is_not_lost(self):
        store, emp = self.make_home()
        wid = store.work_put("ev")["id"]
        for n in range(3):
            store.work_put(id=wid, evidence=[{"level": "attempted", "ref": "https://example.com/%d" % n}])
        self.write_config()
        with mock.patch.object(lantern, "MAX_LINES", 2):
            self.once()
        refs = sorted(i["ref"] for e in self.ingest.of_type("work.evidence") for i in e["data"]["items"])
        self.assertEqual(refs, ["https://example.com/0", "https://example.com/1", "https://example.com/2"])

    def test_t10_attribution_recorded_inferred_none(self):
        store, emp = self.make_home()
        wid = store.work_put("w")["id"]
        store.feed(CODEX, "go", source="manual", external_id="e1")
        event = store.event_pending()[0]
        old = {"id": "run-" + "c" * 32, "status": "finished", "started_at": "2026-12-01T00:00:00.000000Z",
               "finished_at": "2026-12-01T00:05:00.000000Z", "cost": 1.5, "event_ids": [event["id"]],
               "summary": "SUMMARY-CANARY"}
        with store.db:
            store.db.execute("UPDATE events SET data=json_set(data, '$.work_id', ?) WHERE id=?", (wid, event["id"]))
            store.db.execute("INSERT INTO audit(at,action,record_id,data) VALUES (?,?,?,?)",
                             (old["finished_at"], "run.finished", old["id"], json.dumps(old)))
        self.write_config()
        self.once()
        ended = {e["data"]["run_id"]: e["data"] for e in self.ingest.of_type("run.ended")}
        self.assertEqual((ended[old["id"]]["attribution"], ended[old["id"]]["work_ids"]), ("inferred", [wid]))
        self.assertNotIn(b"SUMMARY-CANARY", self.ingest.sent_bytes())

    def test_interrupted_and_cost_backfill_map_to_run_ended(self):
        store, emp = self.make_home()
        run = store.run_begin()
        self.assertEqual(store.recover_runs(), 1)
        self.write_config()
        self.once()
        ended = self.ingest.of_type("run.ended")
        self.assertEqual([e["data"]["outcome"] for e in ended], ["interrupted"])
        started = self.ingest.of_type("run.started")
        self.assertEqual([e["data"]["run_id"] for e in started], [run["id"]])

    def test_seen_at_most_once_per_15_minutes(self):
        store, emp = self.make_home()
        self.write_config()
        for minutes in (0, 5, 14, 15, 16, 31):
            self.once(now=NOW + timedelta(minutes=minutes))
        seen = sorted(e["occurred_at"] for e in self.ingest.of_type("employee.seen"))
        self.assertEqual(len(seen), 3)


class Pause(Base):
    def test_t6_401_pauses_one_home_others_continue_until_token_changes(self):
        sa, a = self.make_home("alpha")
        sb, b = self.make_home("beta")
        self.write_config()
        token_a = Path(self.homes[a]["token_file"]).read_text().strip()
        self.ingest.by_token[token_a] = 401
        self.once()
        self.assertEqual(self.state(a)["paused"], "401")
        self.assertIsNone(self.state(b)["paused"])
        self.assertTrue(any(e["employee"] == b for e in self.ingest.events.values()))
        count = len(self.ingest.requests)
        self.assertEqual(self.once(now=NOW + timedelta(hours=1))["homes"][a], {"paused": "401"})
        self.assertFalse([r for r in self.ingest.requests[count:] if token_a in r[1]["authorization"]])
        del self.ingest.by_token[token_a]
        Path(self.homes[a]["token_file"]).write_text("tok-alpha-new-%s\n" % ("n" * 20))
        os.chmod(self.homes[a]["token_file"], 0o600)
        self.once(now=NOW + timedelta(hours=2))
        self.assertIsNone(self.state(a)["paused"])
        self.assertTrue(any(e["employee"] == a for e in self.ingest.events.values()))

    def test_413_pauses_429_waits_retry_after(self):
        store, emp = self.make_home()
        self.write_config()
        self.ingest.script = [429]
        self.once()
        hs = self.state(emp)
        self.assertEqual(hs["retry_at"], "2026-12-04T12:00:07Z")
        self.assertIsNone(hs["paused"])
        self.ingest.script = [413]
        self.once(now=NOW + timedelta(seconds=8))
        self.assertEqual(self.state(emp)["paused"], "413")

    def test_retry_after_is_capped_and_defaulted(self):
        self.assertEqual(lantern._retry_after({"Retry-After": "1000"}), 300)
        self.assertEqual(lantern._retry_after({"Retry-After": "soon"}), 30)
        self.assertEqual(lantern._retry_after({}), 30)

    def test_home_whose_identity_differs_from_the_config_is_refused(self):
        store, emp = self.make_home()
        self.homes["employee-" + "f" * 32] = self.homes.pop(emp)
        self.write_config()
        result = self.once()
        self.assertEqual(result["homes"]["employee-" + "f" * 32]["error"], "home_mismatch")
        self.assertEqual(self.ingest.requests, [])

    def test_doctor_reports_a_paused_home(self):
        store, emp = self.make_home()
        self.write_config()
        self.ingest.script = [403]
        self.once()
        report = doctor.diagnose(self.homes[emp]["home"], launchd=lambda label: None)
        codes = [f for f in report["findings"] if f["code"] == "lantern_export"]
        self.assertEqual(len(codes), 1)
        self.assertIn("403", codes[0]["detail"])


class Session(Base):
    def test_f3_once_and_run_refuse_real_homes_in_a_session(self):
        store, emp = self.make_home()
        self.homes["employee-real"] = {"home": "/Users/someone/projects/synthetics/.synthetics/rowan",
                                       "token_file": "/Users/someone/token", "start": "now"}
        self.write_config()
        with mock.patch.dict(os.environ, {"SYNTHETICS_SESSION_RUN": "run-x"}), \
                mock.patch.object(lantern.sqlro, "connect_ro", side_effect=AssertionError("opened")):
            for call in (lambda: self.once(), lambda: lantern.run(self.root, opener=self.ingest, passes=1)):
                with self.assertRaises(lantern.LanternError) as caught:
                    call()
                self.assertEqual(caught.exception.code, "session_refused")
                self.assertIn("/Users/someone/projects/synthetics/.synthetics/rowan", str(caught.exception))
            result = lantern.check(self.root)
            self.assertFalse(result["homes"]["employee-real"]["home_db"])
            status = lantern.status(self.root)
            self.assertEqual(status["homes"]["employee-real"]["lag"], "n/a in a session")
        self.assertEqual(self.ingest.requests, [])
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SYNTHETICS_SESSION_RUN", None)
            result = self.once()
        self.assertEqual(result["homes"]["employee-real"]["error"], "token_unreadable")
        self.assertIn("sent", result["homes"][emp])

    def test_f3_temp_homes_allowed_in_a_session(self):
        store, emp = self.make_home()
        self.write_config()
        with mock.patch.dict(os.environ, {"SYNTHETICS_SESSION_RUN": "run-x"}):
            result = self.once()
        self.assertGreater(result["homes"][emp]["sent"], 0)

    def test_status_lag_in_session_only_for_temp_homes(self):
        store, emp = self.make_home()
        self.write_config()
        self.once()
        store.work_put("later")
        with mock.patch.dict(os.environ, {"SYNTHETICS_SESSION_RUN": "run-x"}):
            self.assertEqual(lantern.status(self.root)["homes"][emp]["lag"], 1)
            with mock.patch.object(lantern, "is_temp_path", return_value=False):
                self.assertEqual(lantern.status(self.root)["homes"][emp]["lag"], "n/a in a session")

    def test_cli_once_in_session_exits_2_with_message(self):
        from synthetics import cli
        self.make_home()
        self.homes["employee-real"] = {"home": "/Users/someone/real", "token_file": "/Users/someone/t"}
        self.write_config()
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"SYNTHETICS_SESSION_RUN": "run-x"}), contextlib.redirect_stderr(err):
            code = cli.main(["--home", str(self.root / "vesper"), "lantern", "once"])
        self.assertEqual(code, 2)
        self.assertIn("session_refused", err.getvalue())


class ReadOnly(Base):
    def test_t2_home_untouched_and_readable_under_a_write_lock(self):
        store, emp = self.make_home()
        store.work_put("x")
        db = Path(self.homes[emp]["home"]) / "state.sqlite3"
        store.close()
        before = (db.read_bytes(), os.stat(db).st_mtime_ns)
        self.write_config()
        self.once()
        self.assertEqual((db.read_bytes(), os.stat(db).st_mtime_ns), before)
        locker = sqlite3.connect(str(db), isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute("BEGIN IMMEDIATE")
        try:
            result = self.once(now=NOW + timedelta(hours=1))
        finally:
            locker.execute("ROLLBACK")
        self.assertNotIn("error", result["homes"][emp])

    def test_post_against_local_http_server(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.headers["Authorization"], self.headers["Content-Type"], body))
                out = json.dumps({"accepted": 1, "duplicate": 0, "rejected": []}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        status, _, data = lantern.post("http://127.0.0.1:%d/v1/ingest" % server.server_port, "tkn", b"{}\n")
        self.assertEqual(status, 200)
        self.assertEqual(seen, [("Bearer tkn", "application/x-ndjson", b"{}\n")])
        status, _, data = lantern.post("http://127.0.0.1:9/v1/ingest", "tkn", b"{}\n", timeout=2)
        self.assertIsNone(status)


class Plist(Base):
    def test_plist_runs_lantern_for_this_root(self):
        text = lantern.plist(self.root)
        self.assertIn("<string>lantern</string>", text)
        self.assertIn("<string>%s</string>" % self.root, text)
        self.assertIn(lantern.launchd_label(self.root), text)


if __name__ == "__main__":
    unittest.main()
