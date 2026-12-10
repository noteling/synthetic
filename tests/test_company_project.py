"""Storage P3a: company mode for project memory (remoteproject.py, runlease.py, projectservice.py).

Without Postgres: company.json and token hygiene (G3), the client's error mapping, the opener never falling back to
local files (G1), the run lease and its kept end (G4), and a single box starting no thread and no network call (G2).
With Postgres (tests/pgcluster.py): RemoteProject end to end through projectservice.dispatch, the routes' contract
(author, operator, grants, fence over runs_live, keyed replay, tenants).
"""

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib import parse as urlparse

from synthetics import capture, projectservice, remoteproject, runlease
from synthetics.engine import Engine
from synthetics.projects import ProjectError, ProjectStore
from synthetics.store import Store

from tests.pgcluster import PgDatabase

TOKEN = "tok-P3a-SECRET-7f1d2c"


def post(topic="t", body="b"):
    return {"kind": "post", "body": {"topic": topic, "body": body}}


def make_company(home, server="https://relay.test", tenant="tenant-a", token=TOKEN, mode=0o600, token_mode=0o600):
    home = Path(home)
    tf = home / "relay.token"
    tf.write_text(token + "\n")
    os.chmod(tf, token_mode)
    cj = home / "company.json"
    cj.write_text(json.dumps({"server": server, "tenant": tenant, "token_file": "relay.token"}))
    os.chmod(cj, mode)
    return cj


class Scripted:
    """A fake transport: answers by (method, path) from a script; records every call."""

    def __init__(self, answers=None, down=False):
        self.answers = dict(answers or {})
        self.down = down
        self.calls = []

    def __call__(self, method, url, headers, data, timeout):
        parts = urlparse.urlsplit(url)
        self.calls.append(SimpleNamespace(method=method, path=parts.path, query=dict(urlparse.parse_qsl(parts.query)),
                                          headers=headers, body=json.loads(data) if data else None, timeout=timeout))
        if self.down:
            raise remoteproject.Unreachable("ConnectionRefusedError")
        status, payload = self.answers.get((method, parts.path), (200, {}))
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        return status, raw


class Home(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "home"
        with Store(self.home) as store:
            self.me = store.initialize("Vesper", "maintainer")["id"]
        os.chmod(self.home, 0o700)


# ---- G3: company.json and the token ----------------------------------------------------------------------------
class CompanyConfig(Home):
    def test_no_file_is_single_box(self):
        self.assertIsNone(remoteproject.load_config(self.home))
        self.assertFalse(remoteproject.is_company(self.home))

    def test_loads_server_tenant_and_token(self):
        make_company(self.home)
        cfg = remoteproject.load_config(self.home)
        self.assertEqual((cfg.server, cfg.tenant), ("https://relay.test", "tenant-a"))
        self.assertEqual(cfg.auth_header(), "Bearer " + TOKEN)
        self.assertNotIn(TOKEN, repr(cfg))

    def test_group_or_world_readable_company_json_is_refused(self):
        for mode in (0o640, 0o604, 0o644):
            make_company(self.home, mode=mode)
            with self.assertRaises(remoteproject.CompanyConfigError) as cm:
                remoteproject.load_config(self.home)
            self.assertEqual(cm.exception.code, "company_config")
            self.assertIn("company.json", str(cm.exception))

    def test_group_or_world_readable_token_file_is_refused(self):
        for mode in (0o640, 0o604):
            make_company(self.home, token_mode=mode)
            with self.assertRaises(remoteproject.CompanyConfigError) as cm:
                remoteproject.load_config(self.home)
            self.assertIn("token_file", str(cm.exception))
            self.assertNotIn(TOKEN, str(cm.exception))

    def test_http_only_for_localhost(self):
        for server in ("http://relay.test", "http://10.0.0.5:8080", "ftp://relay.test", "relay.test", ""):
            make_company(self.home, server=server)
            with self.assertRaises(remoteproject.CompanyConfigError, msg=server):
                remoteproject.load_config(self.home)
        for server in ("http://localhost:8080", "http://127.0.0.1:9", "http://[::1]:9", "https://relay.test:8443"):
            make_company(self.home, server=server)
            self.assertEqual(remoteproject.load_config(self.home).server, server)

    def test_malformed_files_are_refused_not_ignored(self):
        cj = make_company(self.home)
        for text in ("{", "[]", json.dumps({"server": "https://x"}),
                     json.dumps({"server": "https://x", "tenant": "t"}),
                     json.dumps({"server": "https://x", "tenant": "t", "token_file": "missing.token"})):
            cj.write_text(text)
            with self.assertRaises(remoteproject.CompanyConfigError, msg=text):
                remoteproject.load_config(self.home)
        make_company(self.home, token="")
        with self.assertRaises(remoteproject.CompanyConfigError):
            remoteproject.load_config(self.home)

    def test_default_certificate_checking(self):
        seen = {}

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"{}"

        def fake_urlopen(req, *args, **kwargs):
            seen["args"], seen["kwargs"] = args, kwargs
            return Resp()

        with mock.patch.object(remoteproject.urlrequest, "urlopen", fake_urlopen):
            self.assertEqual(remoteproject.urllib_transport("GET", "https://relay.test/v1/project", {}, None, 3),
                             (200, b"{}"))
        self.assertEqual(seen["args"], ())
        self.assertEqual(seen["kwargs"], {"timeout": 3})  # no context=: urllib's default, which checks certificates

    def test_transport_failure_text_names_no_url_or_token(self):
        def boom(req, timeout=None):
            raise remoteproject.urlerror.URLError(ConnectionRefusedError("refused " + req.full_url))
        with mock.patch.object(remoteproject.urlrequest, "urlopen", boom):
            with self.assertRaises(remoteproject.Unreachable) as cm:
                remoteproject.urllib_transport("GET", "https://relay.test/x", {"Authorization": "Bearer " + TOKEN},
                                               None, 1)
        self.assertEqual(str(cm.exception), "ConnectionRefusedError")


# ---- the client --------------------------------------------------------------------------------------------------
class Client(Home):
    def setUp(self):
        super().setUp()
        make_company(self.home)
        self.cfg = remoteproject.load_config(self.home)

    def rp(self, t):
        return remoteproject.RemoteProject(self.cfg, "p", me=self.me, transport=t)

    def test_routes_and_bearer_token(self):
        t = Scripted({("GET", "/v1/project/p"): (200, {"head_seq": 3, "last_at": "x", "grants_enforced": True,
                                                        "grant_mode": "write", "may_read": True}),
                      ("GET", "/v1/project/p/state"): (200, {"records": {}}),
                      ("POST", "/v1/project/p/append"): (200, {"ids": ["e1"], "seq_from": 4, "seq_to": 4})})
        rp = self.rp(t)
        self.assertEqual(rp.head_seq(), 3)
        self.assertEqual(rp.grant_mode(self.me), "write")
        self.assertTrue(rp.may_read(self.me))
        self.assertEqual(rp.state(), {"records": {}})
        out = rp.append([post(), {"kind": "source", "body": {}, "bytes": b"\x00\xff"}], author=self.me,
                        run="run-1", key="k1", fence="/some/store/path")
        self.assertEqual(out["ids"], ["e1"])
        last = t.calls[-1]
        self.assertEqual(last.body["batch"][1], {"kind": "source", "body": {}, "bytes_b64": "AP8="})
        self.assertEqual((last.body["run"], last.body["key"], last.body["fenced"]), ("run-1", "k1", True))
        self.assertNotIn("author", last.body)  # the server takes the author from the token
        self.assertNotIn("/some/store/path", json.dumps(last.body))
        for c in t.calls:
            self.assertEqual(c.headers["Authorization"], "Bearer " + TOKEN)
            self.assertNotIn(TOKEN, c.path + json.dumps(c.query))

    def test_entries_pages_until_head(self):
        pages = iter([{"entries": [{"seq": 1}, {"seq": 2}], "head_seq": 3}, {"entries": [{"seq": 3}], "head_seq": 3}])

        def t(method, url, headers, data, timeout):
            return 200, json.dumps(next(pages)).encode()
        self.assertEqual([e["seq"] for e in self.rp(t).entries()], [1, 2, 3])

    def test_errors_map_to_codes(self):
        cases = [((503, {"error": "x"}), "project_unreachable"), ((500, b"<html>"), "project_unreachable"),
                 ((429, {"error": "rate_limited"}), "project_unreachable"),
                 ((403, {"error": "no_grant", "message": "m", "need": "read"}), "no_grant"),
                 ((409, {"error": "run_inactive", "message": "m", "run": "r"}), "run_inactive"),
                 ((401, {"error": "unauthorized"}), "project_unauthorized"),
                 ((400, b"not json"), "project_unreachable")]
        for answer, code in cases:
            with self.assertRaises(ProjectError, msg=answer) as cm:
                self.rp(Scripted({("GET", "/v1/project/p/state"): answer})).state()
            self.assertEqual(cm.exception.code, code)
            self.assertNotIn(TOKEN, str(cm.exception))
        with self.assertRaises(LookupError):
            self.rp(Scripted({("GET", "/v1/project/p/state"): (404, {"error": "unknown_project"})})).state()
        with self.assertRaises(ProjectError) as cm:
            self.rp(Scripted(down=True)).state()
        self.assertEqual(cm.exception.code, "project_unreachable")

    def test_wrong_author_operator_and_warrant_never_reach_the_server(self):
        t = Scripted()
        rp = self.rp(t)
        for kwargs, code in (({"author": "emp-other"}, "author_mismatch"),
                             ({"author": self.me, "operator": True}, "operator_only"),
                             ({"author": self.me, "warrant": {}}, "company_unsupported"),
                             ({"author": self.me, "guard": lambda c: None}, "company_unsupported")):
            with self.assertRaises(ProjectError) as cm:
                rp.append([post()], **kwargs)
            self.assertEqual(cm.exception.code, code)
        for name in ("grant", "revoke", "redact", "export", "view", "write_view", "grants"):
            with self.assertRaises(ProjectError) as cm:
                getattr(rp, name)("x")
            self.assertEqual(cm.exception.code, "operator_only")
        self.assertEqual(t.calls, [])

    def test_may_read_of_another_member_without_own_read_is_false(self):
        t = Scripted({("GET", "/v1/project/p"): (403, {"error": "no_grant", "message": "m"})})
        self.assertFalse(self.rp(t).may_read("emp-other"))
        self.assertEqual(t.calls[0].query, {"employee": "emp-other"})


# ---- G1: the opener never falls back to local project files -----------------------------------------------------
class NoFallback(Home):
    def local_files(self):
        with Store(self.home) as store:
            root = capture.projects_root(store)
        return sorted(str(p) for p in root.rglob("*")) if root.exists() else []

    def test_server_down_never_opens_a_local_project(self):
        make_company(self.home)
        with mock.patch.object(remoteproject, "urllib_transport", Scripted(down=True)), Store(self.home) as store:
            ps = capture.open_project(store, "p")
            self.assertIsInstance(ps, remoteproject.RemoteProject)
            for call in (lambda: ps.append([post()], author=self.me), ps.state, ps.entries, ps.head_seq,
                         lambda: capture.open_project(store, "p", must_exist=True),
                         lambda: capture.project_exists(store, "p"), lambda: capture.project_names(store),
                         lambda: capture.sender_may_write(store, "p", self.me)):
                with self.assertRaises(ProjectError) as cm:
                    call()
                self.assertEqual(cm.exception.code, "project_unreachable")
        self.assertEqual(self.local_files(), [])

    def test_server_refusing_never_opens_a_local_project(self):
        make_company(self.home)
        refuse = Scripted({("POST", "/v1/project/p/append"): (403, {"error": "no_grant", "message": "m"}),
                           ("GET", "/v1/project/p"): (404, {"error": "unknown_project", "message": "m"})})
        with mock.patch.object(remoteproject, "urllib_transport", refuse), Store(self.home) as store:
            with self.assertRaises(ProjectError):
                capture.open_project(store, "p").append([post()], author=self.me)
            with self.assertRaises(LookupError):
                capture.open_project(store, "p", must_exist=True)
        self.assertEqual(self.local_files(), [])

    def test_unsafe_company_json_is_company_mode_not_single_box(self):
        make_company(self.home, mode=0o644)
        with Store(self.home) as store:
            for call in (lambda: capture.open_project(store, "p"), lambda: capture.project_names(store),
                         lambda: capture.project_exists(store, "p")):
                with self.assertRaises(ProjectError) as cm:
                    call()
                self.assertEqual(cm.exception.code, "company_config")
        self.assertEqual(self.local_files(), [])

    def test_without_company_json_the_local_store_is_unchanged(self):
        with Store(self.home) as store:
            with capture.open_project(store, "p") as ps:
                self.assertIsInstance(ps, ProjectStore)
                ps.append([post()], author=self.me)
            self.assertEqual(capture.project_names(store), ["p"])


# ---- the run lease and its kept end (G4) ------------------------------------------------------------------------
class Lease(Home):
    def setUp(self):
        super().setUp()
        make_company(self.home)

    def test_start_renew_end(self):
        t = Scripted()
        lease = runlease.begin(self.home, "run-1", transport=t, renew_seconds=0.02)
        deadline = time.monotonic() + 5
        while sum(c.path == "/v1/runs/renew" for c in t.calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        lease.end()
        lease.end()  # once only
        paths = [c.path for c in t.calls]
        self.assertEqual(paths[0], "/v1/runs/start")
        self.assertGreaterEqual(paths.count("/v1/runs/renew"), 2)
        self.assertEqual(paths[-1], "/v1/runs/end")
        self.assertEqual(paths.count("/v1/runs/end"), 1)
        self.assertEqual({c.body["run"] for c in t.calls}, {"run-1"})
        self.assertFalse(lease._thread.is_alive())

    def test_refused_renewal_stops_renewing(self):
        t = Scripted({("POST", "/v1/runs/renew"): (409, {"error": "run_inactive", "message": "m"})})
        lease = runlease.begin(self.home, "run-1", transport=t, renew_seconds=0.01)
        lease._thread.join(timeout=5)
        self.assertFalse(lease._thread.is_alive())
        self.assertFalse(lease.active)
        self.assertEqual(lease.error, "run_inactive")
        lease.end()

    def test_unreachable_renewal_keeps_trying(self):
        t = Scripted({("POST", "/v1/runs/renew"): (503, {})})
        lease = runlease.begin(self.home, "run-1", transport=t, renew_seconds=0.01)
        deadline = time.monotonic() + 5
        while sum(c.path == "/v1/runs/renew" for c in t.calls) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(lease._thread.is_alive())
        lease.end()

    def test_start_failing_never_raises(self):
        lease = runlease.begin(self.home, "run-1", transport=Scripted(down=True), renew_seconds=60)
        self.assertFalse(lease.active)
        self.assertEqual(lease.error, "project_unreachable")
        lease.end()

    def test_undelivered_end_is_kept_and_a_second_retry_is_a_no_op(self):
        lease = runlease.begin(self.home, "run-1", transport=Scripted(down=True), renew_seconds=60)
        lease.end()
        path = self.home / runlease.PENDING_DIR / "end-run-1.json"
        self.assertTrue(path.exists())
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        runlease._write_pending(self.home, "run-1")  # the same end again: same key, one file
        self.assertEqual(runlease.pending_ends(self.home), ["run-1"])
        cfg = remoteproject.load_config(self.home)
        up = Scripted()
        self.assertEqual(runlease.retry_pending(self.home, cfg, up), 1)
        self.assertEqual([(c.path, c.body) for c in up.calls], [("/v1/runs/end", {"run": "run-1"})])
        self.assertFalse(path.exists())
        again = Scripted()
        self.assertEqual(runlease.retry_pending(self.home, cfg, again), 0)
        self.assertEqual(again.calls, [])

    def test_next_session_start_retries_kept_ends(self):
        runlease.begin(self.home, "run-old", transport=Scripted(down=True), renew_seconds=60).end()
        t = Scripted()
        lease = runlease.begin(self.home, "run-new", transport=t, renew_seconds=60)
        lease.end()
        self.assertEqual([(c.path, c.body["run"]) for c in t.calls],
                         [("/v1/runs/end", "run-old"), ("/v1/runs/start", "run-new"), ("/v1/runs/end", "run-new")])
        self.assertEqual(runlease.pending_ends(self.home), [])

    def test_a_refused_end_is_not_kept(self):
        t = Scripted({("POST", "/v1/runs/end"): (409, {"error": "run_conflict", "message": "m"})})
        runlease.begin(self.home, "run-1", transport=t, renew_seconds=60).end()
        self.assertEqual(runlease.pending_ends(self.home), [])


# ---- the engine: G2 single box, G1 + G3 company mode ---------------------------------------------------------
class Brain:
    def __init__(self, action):
        self.action = action

    def run(self, context):
        self.action(context)
        return SimpleNamespace(summary="Work session ended.", cost=0.01)


class EngineSessions(Home):
    def feed(self):
        with Store(self.home) as store:
            store.feed("david", "hello", external_id="e-%d" % time.monotonic_ns())

    def test_single_box_session_starts_no_lease_thread_and_no_socket(self):
        self.feed()
        started, sockets = [], []
        real_start = threading.Thread.start
        real_socket = socket.socket

        def start(th):
            started.append(th.name)
            return real_start(th)

        class NoSocket(real_socket):
            def __init__(self, *a, **k):
                sockets.append(a)
                super().__init__(*a, **k)

        seen = {}

        def act(context):
            seen["threads"] = [t.name for t in threading.enumerate()]
        with mock.patch.object(threading.Thread, "start", start), mock.patch.object(socket, "socket", NoSocket), \
                mock.patch.object(remoteproject, "urllib_transport", Scripted()) as t, \
                mock.patch.object(runlease.RunLease, "start", side_effect=AssertionError("lease started")):
            Engine(self.home, Brain(act)).run()
        self.assertNotIn("run-lease-renew", started)
        self.assertEqual(sockets, [])
        self.assertEqual(t.calls, [])
        self.assertFalse((self.home / runlease.PENDING_DIR).exists())

    def test_company_session_runs_when_the_server_is_down_and_writes_nothing_local(self):
        make_company(self.home)
        self.feed()
        errors = []

        def act(context):
            with Store(self.home, run_id=context["run"]["id"]) as store:
                try:
                    capture.open_project(store, "p").append([post()], author=self.me, run=context["run"]["id"],
                                                             fence=store.path)
                except ProjectError as exc:
                    errors.append(exc)
        with mock.patch.object(remoteproject, "urllib_transport", Scripted(down=True)):
            runs = Engine(self.home, Brain(act)).run()
        self.assertEqual(runs[0]["status"], "finished")
        self.assertEqual([e.code for e in errors], ["project_unreachable"])
        self.assertFalse((self.home.parent / "projects").exists())
        self.assertEqual(runlease.pending_ends(self.home), [runs[0]["id"]])

    def test_company_session_when_the_start_is_refused_gets_run_inactive(self):
        make_company(self.home)
        self.feed()
        errors = []
        t = Scripted({("POST", "/v1/runs/start"): (409, {"error": "run_conflict", "message": "m"}),
                      ("POST", "/v1/project/p/append"): (409, {"error": "run_inactive", "message": "m"})})

        def act(context):
            with Store(self.home, run_id=context["run"]["id"]) as store:
                try:
                    capture.open_project(store, "p").append([post()], author=self.me, run=context["run"]["id"],
                                                             fence=store.path)
                except ProjectError as exc:
                    errors.append(exc.code)
        with mock.patch.object(remoteproject, "urllib_transport", t):
            runs = Engine(self.home, Brain(act)).run()
        self.assertEqual(runs[0]["status"], "finished")
        self.assertEqual(errors, ["run_inactive"])
        self.assertEqual([c.path for c in t.calls if c.path.startswith(("/v1/runs/", "/v1/project/p"))],
                         ["/v1/runs/start", "/v1/project/p/append", "/v1/runs/end"])

    def test_token_never_lands_in_the_home_or_output(self):
        make_company(self.home)
        self.feed()
        t = Scripted({("POST", "/v1/runs/start"): (401, {"error": "unauthorized"}),
                      ("POST", "/v1/project/p/append"): (500, b"boom " + TOKEN.encode())})

        def act(context):
            with Store(self.home, run_id=context["run"]["id"]) as store:
                for call in (lambda: capture.open_project(store, "p").append([post()], author=self.me),
                             lambda: capture.open_project(store, "p", must_exist=True)):
                    try:
                        call()
                    except (ProjectError, LookupError) as exc:
                        store.memory_put(self.me, "error seen", str(exc), source="test")
                        store.work_put("follow up", note=repr(exc))
                        print(exc)
                        raise RuntimeError(str(exc))
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(remoteproject, "urllib_transport", t), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(out), self.assertLogs(level="DEBUG") as logs:
            import logging
            logging.getLogger("p3a").debug("marker")
            with self.assertRaises(RuntimeError):
                Engine(self.home, Brain(act)).run()
        with Store(self.home) as store:
            runs = store.run_list(5)
        secret = TOKEN.encode()
        leaks = []
        for p in self.home.rglob("*"):
            if p.is_file() and p.name not in ("relay.token",) and secret in p.read_bytes():
                leaks.append(str(p))
        self.assertEqual(leaks, [])
        self.assertNotIn(TOKEN, out.getvalue())
        self.assertNotIn(TOKEN, "\n".join(logs.output))
        self.assertTrue(runs)
        self.assertNotIn(TOKEN, json.dumps(runs, default=str))


class FloorMeetingLease(unittest.TestCase):
    """A meeting run holds the same lease as an engine session: start before the session, end in its finally."""

    def setUp(self):
        from tests.test_mtg_f2_attach import KEY, FakeSession
        from synthetics.store import SESSION_ENV
        self.FakeSession = FakeSession
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "home"
        with Store(self.home) as store:
            store.initialize("Vesper", "maintainer")
            store.channel_register("stand", Store.credential_hash(KEY), ["stand:"], "test")
        (self.home / "floor.json").write_text('{"enabled": true}')
        self.key_file = str(Path(self.temp.name) / "stand.key")
        Path(self.key_file).write_bytes(KEY)
        os.chmod(self.key_file, 0o600)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(SESSION_ENV, None)
        make_company(self.home)

    def test_meeting_run_starts_and_ends_its_lease(self):
        import io
        from synthetics import floor
        lines = [dict(type="begin", meeting="m1", goal="Review", started_by="david"), dict(type="end")]
        stdin = io.StringIO("".join(json.dumps(dict(v=1, **x)) + "\n" for x in lines))
        stdout = io.StringIO()
        t = Scripted()
        with mock.patch.object(remoteproject, "urllib_transport", t):
            rc = floor.attach(self.home, self.key_file, stdin=stdin, stdout=stdout, session_factory=self.FakeSession)
        out = [json.loads(x) for x in stdout.getvalue().splitlines()]
        self.assertEqual(rc, 0)
        run = out[0]["run"]
        runs = [(c.path, c.body["run"]) for c in t.calls if c.path.startswith("/v1/runs/")]
        self.assertEqual(runs, [("/v1/runs/start", run), ("/v1/runs/end", run)])


# ---- Satchel: a home in company mode extracts without its token or pending ends ------------------------------
class SatchelInventory(Home):
    def test_company_files_are_excluded_with_reasons(self):
        from synthetics import satchel
        make_company(self.home)
        runlease._write_pending(self.home, "run-1")
        included, excluded = satchel.inventory(self.home)
        for name in ("company.json", "relay.token", runlease.PENDING_DIR + "/"):
            self.assertIn(name, excluded)
            self.assertNotIn(name, included)

    def test_unreadable_company_json_refuses(self):
        from synthetics import satchel
        (self.home / "company.json").write_text("{")
        with self.assertRaises(satchel.SatchelError) as cm:
            satchel.inventory(self.home)
        self.assertEqual(cm.exception.code, "company_config")


# ---- end to end on Postgres -------------------------------------------------------------------------------------
class Service:
    """The relay in-process: token -> (tenant, employee), then projectservice.dispatch, as P3b will route it."""

    def __init__(self, dsn, tokens):
        self.dsn, self.tokens, self.down = dsn, tokens, False

    def __call__(self, method, url, headers, data, timeout):
        if self.down:
            raise remoteproject.Unreachable("ConnectionRefusedError")
        tenant, employee = self.tokens.get(headers.get("Authorization", "")[len("Bearer "):], (None, None))
        parts = urlparse.urlsplit(url)
        status, payload = projectservice.dispatch(self.dsn, tenant, employee, method, parts.path,
                                                  dict(urlparse.parse_qsl(parts.query)),
                                                  json.loads(data) if data else None)
        return status, json.dumps(payload).encode("utf-8")


class CompanyOverService(PgDatabase, Home):
    def setUp(self):
        Home.setUp(self)
        self.pg_setup()
        self.ops = ProjectStore(Path(self.temp.name) / "ops" / "p" / "memory.sqlite3", "p", backend=self.owner())
        self.addCleanup(self.ops.close)
        self.ops.grant(self.me, "write", by="op")
        self.svc = Service(self.app_dsn, {TOKEN: ("tenant-a", self.me), "tok-b": ("tenant-b", self.me),
                                          "tok-other": ("tenant-a", "emp-other")})
        make_company(self.home)
        self.cfg = remoteproject.load_config(self.home)

    def rp(self, project="p", token=None):
        cfg = self.cfg
        if token is not None:
            cfg = remoteproject.CompanyConfig(cfg.server, cfg.tenant, cfg.token_file, token)
        me = self.svc.tokens[token or TOKEN][1]
        return remoteproject.RemoteProject(cfg, project, me=me, transport=self.svc)

    def lease(self, run, token=None):
        cfg = self.cfg if token is None else remoteproject.CompanyConfig(self.cfg.server, "t", self.cfg.token_file,
                                                                         token)
        lease = runlease.RunLease(self.home, run, cfg, transport=self.svc, renew_seconds=3600).start()
        self.addCleanup(lease.end)
        return lease

    def raw(self, method, path, body=None, query=None, employee=None, tenant="tenant-a"):
        return projectservice.dispatch(self.app_dsn, tenant, employee or self.me, method, path, query or {}, body)

    def test_round_trip_matches_the_owner_view(self):
        rp = self.rp()
        out = rp.append([post("hello", "world")], author=self.me, key="k-1")
        self.assertEqual((out["seq_from"], out["seq_to"]), (1, 1))
        self.assertEqual(rp.head_seq(), self.ops.head_seq())
        self.assertEqual(rp.state(), self.ops.state())
        self.assertEqual(rp.entries(), self.ops.entries())
        self.assertEqual(rp.state(as_of=0), self.ops.state(as_of=0))
        self.assertEqual(rp.last_at(), self.ops.last_at())
        self.assertTrue(rp.grants_enforced())
        self.assertEqual(rp.grant_mode(self.me), "write")
        self.assertTrue(rp.may_read(self.me))
        self.assertEqual(rp.search("hello"), self.ops.search("hello"))
        with self.assertRaises(ProjectError) as remote:
            rp.get(out["ids"][0])  # a post is no record: both sides refuse it the same way
        with self.assertRaises(ProjectError) as local:
            self.ops.get(out["ids"][0])
        self.assertEqual((remote.exception.code, str(remote.exception)), (local.exception.code, str(local.exception)))
        self.assertEqual(self.ops.entries()[0]["author"], self.me)
        self.assertEqual(remoteproject.project_names(self.cfg, self.svc), ["p"])

    def test_keyed_replay_after_a_lost_answer(self):
        rp = self.rp()
        first = rp.append([post()], author=self.me, key="k-1")
        again = rp.append([post()], author=self.me, key="k-1")
        self.assertTrue(again.get("replayed"))
        self.assertEqual(again["ids"], first["ids"])
        self.assertEqual(self.ops.head_seq(), 1)
        with self.assertRaises(ProjectError) as cm:
            rp.append([post("other")], author=self.me, key="k-1")
        self.assertEqual(cm.exception.code, "key_conflict")

    def test_author_is_the_tokens_employee(self):
        status, payload = self.raw("POST", "/v1/project/p/append", {"batch": [post()], "author": "emp-other"})
        self.assertEqual((status, payload["error"]), (403, "author_mismatch"))
        status, payload = self.raw("POST", "/v1/project/p/append", {"batch": [post()], "author": self.me})
        self.assertEqual(status, 200)
        self.assertEqual(self.ops.entries()[-1]["author"], self.me)

    def test_operator_appends_are_refused(self):
        status, payload = self.raw("POST", "/v1/project/p/append", {"batch": [post()], "operator": True})
        self.assertEqual((status, payload["error"]), (403, "operator_only"))
        self.assertEqual(self.ops.head_seq(), 0)

    def test_no_read_grant_is_403(self):
        other = self.rp(token="tok-other")
        self.assertFalse(other.may_read("emp-other"))
        for call in (other.state, other.entries, lambda: other.search("x"), lambda: other.get("x"),
                     lambda: other.quote_chunk("x")):
            with self.assertRaises(ProjectError) as cm:
                call()
            self.assertEqual(cm.exception.code, "no_grant")
        with self.assertRaises(ProjectError) as cm:
            other.append([post()], author="emp-other")
        self.assertEqual(cm.exception.code, "no_grant")
        self.assertFalse(self.rp().may_read("emp-other"))  # a reader sees another member's (absent) grant
        self.assertFalse(other.may_read(self.me))  # a non-reader may not look at another member's grant
        status, payload = self.raw("GET", "/v1/project/p", query={"employee": self.me}, employee="emp-other")
        self.assertEqual((status, payload["error"]), (403, "no_grant"))
        self.assertEqual(remoteproject.project_names(other.config, self.svc), [])

    def test_a_non_reader_learns_its_own_grant_but_not_the_projects_activity(self):
        self.rp().append([post()], author=self.me, key="k-act")
        other = self.rp(token="tok-other")
        meta = other.meta()  # the self call open_project(must_exist) and sender_may_write rely on
        self.assertEqual((meta["project"], meta["employee"], meta["grant_mode"], meta["may_read"]),
                         ("p", "emp-other", None, False))
        self.assertTrue(meta["grants_enforced"])
        self.assertEqual(set(meta), {"project", "employee", "grants_enforced", "grant_mode", "may_read"})
        self.assertNotIn("head_seq", meta)
        self.assertNotIn("last_at", meta)
        for call in (other.head_seq, other.last_at):
            with self.assertRaises(ProjectError) as cm:
                call()
            self.assertEqual(cm.exception.code, "no_grant")
        mine = self.rp().meta()  # a reader still sees the activity
        self.assertEqual(mine["head_seq"], 1)
        self.assertTrue(mine["last_at"])

    def other_home(self):
        """A second company-mode home whose employee holds no grant on p (token tok-home2)."""
        home = Path(self.temp.name) / "home2"
        with Store(home) as store:
            other = store.initialize("Other", "member")["id"]
        os.chmod(home, 0o700)
        make_company(home, token="tok-home2")
        self.svc.tokens["tok-home2"] = ("tenant-a", other)
        return home, other

    def test_must_exist_tells_unknown_project_apart_for_a_non_reader(self):
        # o4 r1: the narrowed self call still lets open_project(must_exist) tell "no such project" from "no grant"
        home, other = self.other_home()
        with mock.patch.object(remoteproject, "urllib_transport", self.svc):
            with Store(home) as store:
                ps = capture.open_project(store, "p", must_exist=True)  # exists, no grant: opens, never unknown
                self.assertIsInstance(ps, remoteproject.RemoteProject)
                with self.assertRaises(LookupError) as cm:
                    capture.open_project(store, "nope", must_exist=True)
                self.assertIn("unknown_project", str(cm.exception))
            with Store(self.home) as store:  # a reader: unchanged
                self.assertIsInstance(capture.open_project(store, "p", must_exist=True), remoteproject.RemoteProject)
                with self.assertRaises(LookupError):
                    capture.open_project(store, "nope", must_exist=True)

    def test_sender_may_write_answers_for_a_non_reader_and_a_writer(self):
        # o4 r1: sender_may_write's own-grant self call still answers for an employee who may not read p
        home, other = self.other_home()
        with mock.patch.object(remoteproject, "urllib_transport", self.svc):
            with Store(home) as store:
                self.assertFalse(capture.sender_may_write(store, "p", other))
            with Store(self.home) as store:
                self.assertTrue(capture.sender_may_write(store, "p", self.me))
            self.ops.grant(other, "write", by="op")
            with Store(home) as store:
                self.assertTrue(capture.sender_may_write(store, "p", other))

    def test_tenants_are_apart(self):
        b = self.rp(token="tok-b")
        with self.assertRaises(LookupError):
            b.meta()
        with self.assertRaises(LookupError):
            b.append([post()], author=self.me)
        self.assertEqual(remoteproject.project_names(b.config, self.svc), [])

    def test_a_tenant_in_the_request_is_ignored(self):
        ProjectStore(Path(self.temp.name) / "opsb" / "p" / "memory.sqlite3", "p",
                     backend=self.owner(tenant="tenant-b")).close()
        status, payload = self.raw("POST", "/v1/project/p/append", {"batch": [post()], "tenant": "tenant-b"},
                                   query={"tenant": "tenant-b"})
        self.assertEqual(status, 200)
        self.assertEqual(self.ops.head_seq(), 1)
        b = ProjectStore(Path(self.temp.name) / "opsb2" / "p" / "memory.sqlite3", "p",
                         backend=self.owner(tenant="tenant-b"))
        self.addCleanup(b.close)
        self.assertEqual(b.head_seq(), 0)

    def test_fenced_append_needs_this_employees_live_run(self):
        rp = self.rp()

        def fenced(run):
            return rp.append([post()], author=self.me, run=run, fence="ignored")
        with self.assertRaises(ProjectError) as cm:
            fenced("run-1")  # never started
        self.assertEqual(cm.exception.code, "run_inactive")
        lease = self.lease("run-1")
        self.assertTrue(lease.active)
        self.assertEqual(fenced("run-1")["seq_to"], 1)
        lease.end()
        with self.assertRaises(ProjectError) as cm:
            fenced("run-1")
        self.assertEqual(cm.exception.code, "run_inactive")
        # another employee's live run: refused for me, and I can't take it over
        other = self.lease("run-o", token="tok-other")
        self.assertTrue(other.active)
        with self.assertRaises(ProjectError) as cm:
            fenced("run-o")
        self.assertEqual(cm.exception.code, "run_inactive")
        status, payload = self.raw("POST", "/v1/runs/start", {"run": "run-o", "host": "h"})
        self.assertEqual((status, payload["error"]), (409, "run_conflict"))
        status, payload = self.raw("POST", "/v1/runs/end", {"run": "run-o"})
        self.assertEqual((status, payload["error"]), (409, "run_conflict"))
        other.end()

    def test_lease_that_stopped_renewing_is_inactive(self):
        lease = self.lease("run-1")
        self.admin().execute("UPDATE projects.runs_live SET lease_until = now() - interval '1 second' "
                             "WHERE run = 'run-1'")
        status, payload = self.raw("POST", "/v1/runs/renew", {"run": "run-1"})
        self.assertEqual((status, payload["error"]), (409, "run_inactive"))
        with self.assertRaises(ProjectError) as cm:
            self.rp().append([post()], author=self.me, run="run-1", fence="x")
        self.assertEqual(cm.exception.code, "run_inactive")
        lease.end()

    def test_lease_uses_the_database_clock(self):
        status, payload = self.raw("POST", "/v1/runs/start", {"run": "run-1", "host": "h", "lease_until": "2999"})
        self.assertEqual(status, 200)
        row = self.admin().execute("SELECT lease_until - now() FROM projects.runs_live WHERE run = 'run-1'") \
            .fetchone()[0]
        self.assertLessEqual(row.total_seconds(), 120.5)
        self.assertGreater(row.total_seconds(), 100)

    def test_end_is_idempotent(self):
        self.lease("run-1")
        first = self.raw("POST", "/v1/runs/end", {"run": "run-1"})
        second = self.raw("POST", "/v1/runs/end", {"run": "run-1"})
        unknown = self.raw("POST", "/v1/runs/end", {"run": "run-never"})
        self.assertEqual([s for s, _ in (first, second, unknown)], [200, 200, 200])
        ended = self.admin().execute("SELECT ended_at FROM projects.runs_live WHERE run = 'run-1'").fetchone()[0]
        self.raw("POST", "/v1/runs/end", {"run": "run-1"})
        self.assertEqual(self.admin().execute("SELECT ended_at FROM projects.runs_live WHERE run = 'run-1'")
                         .fetchone()[0], ended)

    def test_pending_end_lands_on_the_server(self):
        lease = self.lease("run-1")
        self.svc.down = True
        lease.end()
        self.assertEqual(runlease.pending_ends(self.home), ["run-1"])
        self.svc.down = False
        self.assertEqual(runlease.retry_pending(self.home, self.cfg, self.svc), 1)
        self.assertEqual(runlease.retry_pending(self.home, self.cfg, self.svc), 0)
        self.assertIsNotNone(self.admin().execute("SELECT ended_at FROM projects.runs_live WHERE run = 'run-1'")
                             .fetchone()[0])

    def test_routes_refuse_what_they_dont_serve(self):
        for method, path, body, status, code in (
                ("GET", "/v1/project/p/nope", None, 404, "unknown_route"),
                ("POST", "/v1/project/p/state", None, 405, "method_not_allowed"),
                ("GET", "/v1/project/p/append", None, 405, "method_not_allowed"),
                ("GET", "/v1/runs/start", None, 405, "method_not_allowed"),
                ("POST", "/v1/runs/start", {}, 400, "bad_request"),
                ("GET", "/v1/project/company", None, 404, "not_found"),
                ("GET", "/v1/project/Bad..Name", None, 404, "not_found"),
                ("POST", "/v1/project/p/append", {"batch": []}, 400, "empty_batch"),
                ("POST", "/v1/project/p/append", {"batch": [post()], "expected_seq": "1"}, 400, "bad_request")):
            got = self.raw(method, path, body)
            self.assertEqual((got[0], got[1]["error"]), (status, code), path)
        got = self.raw("GET", "/v1/project/p/state", query={"as_of": "x"})
        self.assertEqual((got[0], got[1]["error"]), (400, "bad_request"))
        got = projectservice.dispatch(self.app_dsn, "", "", "GET", "/v1/project")
        self.assertEqual(got[0], 401)


if __name__ == "__main__":
    unittest.main()
