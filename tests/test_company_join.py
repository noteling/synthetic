"""Corp deploy CD4: `synthetics company join` and doctor's company checks (plan-cd4 r0, Codex GO 12-12, f1-f5).

No live root and no live relay: temporary roots, a fake relay transport, and for the timeout one real loopback socket
that accepts and never answers (bounded: every call that could block runs in a thread with a bounded join).
PG: PostgresProjectBackend.schema_state (skipped with no driver).
"""

import contextlib
import hashlib
import io
import json
import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib import parse as urlparse

from synthetics import __version__, companyjoin, doctor, remoteproject
from synthetics.cli import main
from synthetics.projects import ProjectError, ProjectStore
from synthetics.store import Store

from tests.pgcluster import PgDatabase

TOKEN_A = "tok-CD4-SECRET-aaaa1111"
TOKEN_B = "tok-CD4-SECRET-bbbb2222"
SERVER = "https://relay.corp.test"
TENANT = "acme"
PIN = "c" * 40
PINNED = ("synthetics/projectservice.py", "synthetics/projectlog.py")


def local_pin_files():
    root = companyjoin.engine_root()
    return {n: hashlib.sha256(root.joinpath(*n.split("/")).read_bytes()).hexdigest() for n in PINNED}


def bounded(fn, seconds=20):
    """Run fn in a thread; fail (never hang) if it does not return in time."""
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - handed back to the test
            box["error"] = exc
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if t.is_alive():
        raise AssertionError("call did not return within %ss" % seconds)
    if "error" in box:
        raise box["error"]
    return box.get("value")


class FakeRelay:
    """The relay's routes join and doctor use. Records every call (method, path, headers)."""

    def __init__(self, tokens, grants=None):
        self.tokens = dict(tokens)  # token -> employee
        self.grants = dict(grants or {})  # employee -> grant_mode
        self.health = (200, {"ok": True, "error": None, "schema": 4, "projects": "on", "project_schema": 3,
                             "pin": PIN, "pin_files": local_pin_files(), "engine_version": __version__})
        self.calls = []

    def __call__(self, method, url, headers, data, timeout):
        parts = urlparse.urlsplit(url)
        self.calls.append({"method": method, "path": parts.path, "headers": dict(headers), "timeout": timeout})
        if parts.path == "/v1/health":
            status, body = self.health
            return status, body if isinstance(body, bytes) else json.dumps(body).encode()
        auth = headers.get("Authorization", "")
        emp = self.tokens.get(auth[len("Bearer "):]) if auth.startswith("Bearer ") else None
        if emp is None:
            return 401, json.dumps({"error": "invalid token"}).encode()
        if parts.path == "/v1/project":
            return 200, json.dumps({"projects": ["p"], "heads": {}}).encode()
        if parts.path == "/v1/company":
            return 200, json.dumps({"project": "company", "employee": emp, "grant_mode": self.grants.get(emp),
                                    "may_read": True, "head_seq": 0}).encode()
        return 404, json.dumps({"error": "unknown_route", "message": parts.path}).encode()


class Root(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / "root"
        self.root.mkdir()
        self.a, self.b = self.root / "a", self.root / "b"
        with Store(self.a) as s:
            self.ea = s.initialize("Ann", "dev")["id"]
        with Store(self.b) as s:
            self.eb = s.initialize("Bo", "dev")["id"]
        self.tokens = base / "tokens"
        self.tokens.mkdir(mode=0o700)
        os.chmod(self.tokens, 0o700)
        self.put_token(self.ea, TOKEN_A)
        self.put_token(self.eb, TOKEN_B)
        self.relay = FakeRelay({TOKEN_A: self.ea, TOKEN_B: self.eb}, {self.ea: "write", self.eb: "write"})
        env = {k: v for k, v in os.environ.items() if k not in ("SYNTHETICS_SESSION_RUN", "SYNTHETICS_HOME")}
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def put_token(self, emp, token, mode=0o600, d=None):
        f = (d or self.tokens) / (emp + ".token")
        f.write_text(token + "\n")
        os.chmod(f, mode)
        return f

    def join(self, **kw):
        args = dict(server=SERVER, tenant=TENANT, token_dir=self.tokens, all_homes=True, transport=self.relay)
        args.update(kw)
        return companyjoin.join(self.a, **args)

    def cli(self, *argv, transport=None):
        out, err = io.StringIO(), io.StringIO()
        real = companyjoin.join

        def with_transport(*a, **kw):
            kw.setdefault("transport", transport or self.relay)
            return real(*a, **kw)
        with mock.patch.object(companyjoin, "join", with_transport), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            try:
                code = main(["--home", str(self.a), "company", "join", *argv])
            except SystemExit as exc:  # argparse usage errors
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def written(self):
        return [h.name for h in (self.a, self.b) if os.path.lexists(h / "company.json")]


# ---- dry run, confirm, all or none (f1) ------------------------------------------------------------------------
class Join(Root):
    def test_dry_run_checks_every_home_and_writes_nothing(self):
        r = self.join()
        self.assertTrue(r["ok"])
        self.assertEqual([h["employee"] for h in r["homes"]], [self.ea, self.eb])
        self.assertEqual({h["company_json"] for h in r["homes"]}, {"would write"})
        self.assertEqual(self.written(), [])
        self.assertEqual(r["written"], [])

    def test_confirm_writes_0600_in_every_home_with_an_absolute_token_file(self):
        r = self.join(confirm=True)
        self.assertTrue(r["ok"])
        self.assertEqual(self.written(), ["a", "b"])
        for home, emp in ((self.a, self.ea), (self.b, self.eb)):
            cj = home / "company.json"
            self.assertEqual(os.stat(cj).st_mode & 0o777, 0o600)
            data = json.loads(cj.read_text())
            self.assertEqual(data, {"server": SERVER, "tenant": TENANT,
                                    "token_file": str(self.tokens.absolute() / (emp + ".token"))})
            cfg = remoteproject.load_config(home, check_migrated=False)
            self.assertEqual((cfg.server, cfg.tenant), (SERVER, TENANT))
        self.assertEqual(list(self.a.glob(".company.json.join-*")), [])

    def test_one_home_refused_writes_nothing_anywhere(self):
        self.relay.tokens.pop(TOKEN_B)
        r = self.join(confirm=True)
        self.assertFalse(r["ok"])
        self.assertEqual(self.written(), [])
        self.assertEqual(len(r["failed"]), 1)
        self.assertIn(self.eb, r["failed"][0])
        self.assertIn("token_refused", r["failed"][0])
        self.assertIn("nothing was written", r["note"])

    def test_every_failing_home_and_every_reason_is_named(self):
        self.put_token(self.ea, TOKEN_A, mode=0o640)
        (self.b / "company.json").write_text("{}")
        os.chmod(self.b / "company.json", 0o600)
        self.relay.tokens.pop(TOKEN_B)
        r = self.join(confirm=True)
        self.assertEqual(len(r["failed"]), 2)
        self.assertIn("token_file_unsafe", r["failed"][0])
        self.assertIn("company_json_exists", r["failed"][1])
        self.assertIn("token_refused", r["failed"][1])
        by = {h["employee"]: h for h in r["homes"]}
        self.assertEqual(by[self.eb]["errors"], ["company_json_exists", "token_refused"])

    def test_a_write_that_fails_part_way_leaves_no_home_written(self):
        real = companyjoin._write_private
        seen = []

        def flaky(path, data):
            seen.append(path)
            if len(seen) == 2:
                raise OSError("disk full")
            return real(path, data)
        with mock.patch.object(companyjoin, "_write_private", flaky):
            with self.assertRaises(OSError):
                self.join(confirm=True)
        self.assertEqual(self.written(), [])

    def test_only_this_home_without_all_homes(self):
        r = companyjoin.join(self.a, server=SERVER, tenant=TENANT, token_file=self.tokens / (self.ea + ".token"),
                             confirm=True, transport=self.relay)
        self.assertTrue(r["ok"])
        self.assertEqual(self.written(), ["a"])

    def test_symlinked_home_and_company_folder_are_skipped(self):
        os.symlink(self.b, self.root / "link")
        (self.root / "company").mkdir()
        (self.root / "company" / "state.sqlite3").write_text("")
        r = self.join()
        self.assertEqual([Path(h["home"]).name for h in r["homes"]], ["a", "b"])


# ---- company.json already there (f2) ---------------------------------------------------------------------------
class Existing(Root):
    def test_a_different_company_json_is_refused_with_its_exact_path(self):
        cj = self.b / "company.json"
        cj.write_text(json.dumps({"server": "https://other.test", "tenant": TENANT, "token_file": "x"}))
        os.chmod(cj, 0o600)
        before = cj.read_bytes()
        r = self.join(confirm=True)
        self.assertFalse(r["ok"])
        self.assertIn("rm %s" % cj, r["failed"][0])
        self.assertEqual(cj.read_bytes(), before)
        self.assertEqual(self.written(), ["b"])  # only the old one; a was not written
        self.assertEqual(sorted(p.name for p in self.b.iterdir() if p.name.startswith("company.json")),
                         ["company.json"])

    def test_another_tenant_is_refused(self):
        self.join(confirm=True)
        r = self.join(confirm=True, tenant="other")
        self.assertFalse(r["ok"])
        self.assertEqual({h["error"] for h in r["homes"]}, {"company_json_exists"})

    def test_the_same_company_json_is_unchanged(self):
        self.join(confirm=True)
        before = (self.a / "company.json").stat().st_mtime_ns
        r = self.join(confirm=True)
        self.assertTrue(r["ok"])
        self.assertEqual({h["company_json"] for h in r["homes"]}, {"unchanged"})
        self.assertEqual(r["written"], [])
        self.assertEqual((self.a / "company.json").stat().st_mtime_ns, before)


# ---- tokens (f3) -----------------------------------------------------------------------------------------------
class Tokens(Root):
    def test_token_dir_reachable_by_group_or_others_is_refused_before_any_call(self):
        for mode in (0o750, 0o705, 0o770):
            os.chmod(self.tokens, mode)
            with self.assertRaises(companyjoin.JoinError) as cm:
                self.join()
            self.assertEqual(cm.exception.code, "token_dir_unsafe")
            self.assertIn("700", str(cm.exception))
        self.assertEqual(self.relay.calls, [])

    def test_token_dir_symlink_or_missing_is_refused(self):
        link = Path(self.temp.name) / "tlink"
        os.symlink(self.tokens, link)
        for d in (link, Path(self.temp.name) / "nope"):
            with self.assertRaises(companyjoin.JoinError) as cm:
                self.join(token_dir=d)
            self.assertEqual(cm.exception.code, "token_dir_unsafe")

    def test_token_file_wrong_mode_empty_missing_or_symlink(self):
        cases = []
        self.put_token(self.eb, TOKEN_B, mode=0o640)
        cases.append("token_file_unsafe")
        r = self.join()
        self.assertEqual(r["homes"][1]["error"], "token_file_unsafe")
        self.put_token(self.eb, "")
        self.assertEqual(self.join()["homes"][1]["error"], "token_unusable")
        self.put_token(self.eb, "two words")
        self.assertEqual(self.join()["homes"][1]["error"], "token_unusable")
        (self.tokens / (self.eb + ".token")).unlink()
        self.assertEqual(self.join()["homes"][1]["error"], "token_missing")
        real = self.put_token("elsewhere", TOKEN_B)
        os.symlink(real, self.tokens / (self.eb + ".token"))
        self.assertEqual(self.join()["homes"][1]["error"], "token_file_unsafe")
        self.assertTrue(self.join()["homes"][0]["ok"])

    def test_token_file_with_all_homes_is_a_usage_error(self):
        with self.assertRaises(companyjoin.JoinError) as cm:
            self.join(token_dir=None, token_file=self.tokens / (self.ea + ".token"))
        self.assertEqual(cm.exception.code, "usage_error")
        code, out, err = self.cli("--server", SERVER, "--tenant", TENANT, "--all-homes",
                                  "--token-file", str(self.tokens / (self.ea + ".token")))
        self.assertEqual(code, 2)
        self.assertIn("usage_error", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.relay.calls, [])

    def test_token_file_and_token_dir_together_is_a_usage_error(self):
        code, out, err = self.cli("--server", SERVER, "--tenant", TENANT, "--token-dir", str(self.tokens),
                                  "--token-file", str(self.tokens / (self.ea + ".token")))
        self.assertEqual(code, 2)
        with self.assertRaises(companyjoin.JoinError) as cm:
            companyjoin.join(self.a, server=SERVER, tenant=TENANT, transport=self.relay)
        self.assertEqual(cm.exception.code, "usage_error")

    def test_the_token_never_shows(self):
        self.relay.tokens.pop(TOKEN_B)
        for argv in (["--all-homes"], ["--all-homes", "--confirm"]):
            code, out, err = self.cli("--server", SERVER, "--tenant", TENANT, "--token-dir", str(self.tokens),
                                      "--json", *argv)
            for t in (TOKEN_A, TOKEN_B):
                self.assertNotIn(t, out + err)
        self.put_token(self.eb, TOKEN_B, mode=0o644)
        r = self.join()
        self.assertNotIn(TOKEN_B, json.dumps(r))

    def test_health_gets_no_token_and_only_gets_are_made(self):
        self.join(confirm=True)
        health = [c for c in self.relay.calls if c["path"] == "/v1/health"]
        self.assertTrue(health)
        for c in health:
            self.assertNotIn("Authorization", c["headers"])
        self.assertEqual({c["method"] for c in self.relay.calls}, {"GET"})  # f5: no grant, import or push
        self.assertEqual({c["path"] for c in self.relay.calls}, {"/v1/health", "/v1/project", "/v1/company"})


# ---- server, health and pin ------------------------------------------------------------------------------------
class Server(Root):
    def test_http_to_a_non_loopback_host_is_refused_before_any_call(self):
        for server in ("http://relay.corp.test", "http://10.1.2.3:8080", "relay.corp.test"):
            with self.assertRaises(companyjoin.JoinError) as cm:
                self.join(server=server)
            self.assertEqual(cm.exception.code, "server_not_https")
        self.assertEqual(self.relay.calls, [])

    def test_health_not_ok_fails_every_home_with_its_reason(self):
        self.relay.health = (503, {"ok": False, "error": "store_unavailable", "pin": PIN})
        r = self.join(confirm=True)
        self.assertFalse(r["ok"])
        self.assertEqual({h["error"] for h in r["homes"]}, {"server_not_ready"})
        self.assertIn("store_unavailable", r["failed"][0])
        self.assertEqual(self.written(), [])

    def test_ok_false_with_200_still_fails(self):
        self.relay.health = (200, {"ok": False, "error": "schema_behind"})
        self.assertEqual({h["error"] for h in self.join()["homes"]}, {"server_not_ready"})

    def test_a_relay_without_health_says_so(self):
        self.relay.health = (404, b"not found")
        self.assertEqual({h["error"] for h in self.join()["homes"]}, {"health_missing"})

    def test_pin_mismatch_names_both_sides_and_who_upgrades(self):
        body = self.relay.health[1]
        body["pin_files"] = dict(body["pin_files"], **{PINNED[0]: "0" * 64})
        for theirs, side in (("999.0.0", "upgrade this laptop's engine"), ("0.0.1", "upgrade the relay"),
                             (__version__, "reinstall this laptop's engine")):
            body["engine_version"] = theirs
            r = self.join(confirm=True)
            self.assertFalse(r["ok"])
            self.assertEqual({h["error"] for h in r["homes"]}, {"pin_mismatch"})
            line = r["failed"][0]
            self.assertIn(PIN, line)
            self.assertIn(__version__, line)
            self.assertIn(theirs, line)
            self.assertIn(side, line)
            self.assertIn(PINNED[0], line)
        self.assertEqual(self.written(), [])

    def test_a_missing_pinned_file_is_a_mismatch(self):
        body = self.relay.health[1]
        body["pin_files"] = dict(body["pin_files"], **{"synthetics/not_here.py": "0" * 64})
        self.assertEqual({h["error"] for h in self.join()["homes"]}, {"pin_mismatch"})

    def test_a_server_that_lists_no_pin_files_cannot_be_checked(self):
        for files in (None, {}, "x"):
            self.relay.health[1]["pin_files"] = files
            self.assertEqual({h["error"] for h in self.join()["homes"]}, {"pin_unverifiable"})

    def test_the_pin_check_passes_on_the_same_files(self):
        companyjoin.pin_check(self.relay.health[1])


class PinRule(Root):
    """Codex GO h1 conditions 2-5 and 7 (event-596b53af)."""

    def mismatch(self, theirs):
        body = self.relay.health[1]
        body["pin_files"] = dict(body["pin_files"], **{PINNED[0]: "0" * 64})
        body["engine_version"] = theirs
        r = self.join()
        self.assertEqual({h["error"] for h in r["homes"]}, {"pin_mismatch"})
        return r["failed"][0]

    def test_the_version_has_one_source_of_truth(self):
        text = Path(__file__).resolve().parent.parent.joinpath("pyproject.toml").read_text(encoding="utf-8")
        found = re.findall(r'(?m)^version = "([^"]+)"$', text)
        self.assertEqual(found, [__version__])

    def test_versions_compare_as_numbers(self):
        self.assertIn("upgrade this laptop's engine to 0.10.0", companyjoin.upgrade_side("0.9.0", "0.10.0", PIN))
        self.assertIn("upgrade the relay", companyjoin.upgrade_side("0.10.0", "0.9.0", PIN))
        with mock.patch.object(companyjoin, "__version__", "0.10.0"):
            line = self.mismatch("0.9.0")
        self.assertIn("upgrade the relay", line)
        self.assertIn("0.10.0", line)

    def test_a_version_that_does_not_parse_gives_no_direction(self):
        for theirs in ("0.2.0rc1", "x", None, "", "1..0", 3, [0, 2]):
            line = self.mismatch(theirs)
            self.assertIn("install both from the same release", line)
            self.assertNotIn("upgrade", line)
            self.assertNotIn("reinstall", line)
        with mock.patch.object(companyjoin, "__version__", "dev"):
            self.assertIn("install both from the same release", self.mismatch(__version__))

    def test_equal_versions_with_different_files_reinstall_this_laptop(self):
        line = self.mismatch(__version__)
        self.assertIn("reinstall this laptop's engine from release %s" % __version__, line)

    def test_the_message_names_this_engines_commit_when_it_runs_from_git(self):
        with mock.patch.object(companyjoin, "engine_commit", lambda root=None: "e" * 40):
            self.assertIn("e" * 40, self.mismatch(__version__))
        with mock.patch.object(companyjoin, "engine_commit", lambda root=None: None):
            self.assertNotIn("commit", self.mismatch(__version__).split(" differ ")[0])

    def test_engine_commit_reads_a_checkout_and_is_none_without_git(self):
        d = Path(self.temp.name)
        self.assertIsNone(companyjoin.engine_commit(d))
        git = shutil.which("git")
        if not git:
            self.skipTest("no git")
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        repo = d / "checkout"
        repo.mkdir()
        repo.joinpath("f").write_text("x")
        for cmd in (["init", "-q"], ["add", "f"], ["commit", "-q", "-m", "x"]):
            subprocess.run([git, "-C", str(repo)] + cmd, check=True, env=env, stdin=subprocess.DEVNULL,
                           capture_output=True)
        head = subprocess.run([git, "-C", str(repo), "rev-parse", "HEAD"], env=env, capture_output=True,
                              text=True).stdout.strip()
        self.assertEqual(companyjoin.engine_commit(repo), head)

    def test_pin_files_that_are_not_name_to_hash_cannot_be_checked(self):
        for files in ({PINNED[0]: 5}, {PINNED[0]: None}, [PINNED[0]]):
            self.relay.health[1]["pin_files"] = files
            self.assertEqual({h["error"] for h in self.join()["homes"]}, {"pin_unverifiable"})

    def test_join_has_no_flag_to_skip_the_pin(self):
        ap = argparse.ArgumentParser()
        companyjoin.add_parser(ap.add_subparsers())
        company = [a for a in ap._actions if isinstance(a, argparse._SubParsersAction)][0].choices["company"]
        join = [a for a in company._actions if isinstance(a, argparse._SubParsersAction)][0].choices["join"]
        flags = {o for a in join._actions for o in a.option_strings}
        self.assertEqual(flags, {"-h", "--help", "--server", "--tenant", "--token-file", "--token-dir",
                                 "--all-homes", "--confirm", "--json"})

    def test_pinned_differences_hashes_raw_bytes_and_counts_a_missing_file(self):
        d = Path(self.temp.name) / "eng"
        (d / "synthetics").mkdir(parents=True)
        raw = b"a = 1\r\n\xff"
        d.joinpath("synthetics", "x.py").write_bytes(raw)
        good = hashlib.sha256(raw).hexdigest()
        self.assertEqual(companyjoin.pinned_differences(d, {"synthetics/x.py": good}), [])
        self.assertEqual(companyjoin.pinned_differences(d, {"synthetics/x.py": good, "synthetics/y.py": good}),
                         ["synthetics/y.py"])
        self.assertEqual(companyjoin.pinned_differences(d, {"synthetics/x.py": "0" * 64}), ["synthetics/x.py"])


BUILD_PY = os.environ.get("SYNTHETICS_TEST_BUILD_PYTHON")


@unittest.skipUnless(BUILD_PY, "INSTALLED ENGINE PIN TEST SKIPPED: set SYNTHETICS_TEST_BUILD_PYTHON to a python with "
                               "setuptools>=77 (offline pip install --target)")
class InstalledEngine(unittest.TestCase):
    """Condition 1: the pin check runs against the engine as a laptop installs it (pip install --target, offline,
    --no-deps, --no-build-isolation), with pin_files built from the same source tree."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cd4inst-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        src_root = Path(__file__).resolve().parent.parent
        self.src = Path(self.tmp) / "src"
        self.src.mkdir()
        for name in ("pyproject.toml", "LICENSE", "NOTICE", "README.md"):
            shutil.copy2(src_root / name, self.src / name)
        shutil.copytree(src_root / "synthetics", self.src / "synthetics",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.target = Path(self.tmp) / "site"
        out = subprocess.run([BUILD_PY, "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                              "--target", str(self.target), "--no-deps", "--no-build-isolation", "--no-index",
                              str(self.src)], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                             timeout=300, cwd=self.tmp)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.files = {}
        for p in sorted(self.src.joinpath("synthetics").rglob("*.py")):
            rel = p.relative_to(self.src).as_posix()
            self.files[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        self.assertIn("synthetics/projectstore/postgres.py", self.files)

    def check(self):
        script = ("import json, sys\nsys.path.insert(0, sys.argv[1])\nfrom synthetics import companyjoin\n"
                  "assert str(companyjoin.engine_root()) == sys.argv[1], companyjoin.engine_root()\n"
                  "health = {'ok': True, 'pin': 'c' * 40, 'engine_version': companyjoin.__version__,\n"
                  "          'pin_files': json.loads(sys.argv[2])}\n"
                  "try:\n    companyjoin.pin_check(health)\n    print('PIN-OK')\n"
                  "except companyjoin.JoinError as exc:\n    print('PIN-' + exc.code + ' ' + str(exc))\n")
        out = subprocess.run([sys.executable, "-I", "-B", "-c", script, str(self.target.resolve()),
                              json.dumps(self.files)], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                             timeout=120, cwd=self.tmp)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip()

    def test_the_installed_engine_matches_pin_files_from_its_own_tree(self):
        self.assertEqual(self.check(), "PIN-OK")

    def test_an_edited_installed_file_is_a_mismatch(self):
        p = self.target / "synthetics" / "projectlog.py"
        p.write_bytes(p.read_bytes() + b"\n")
        line = self.check()
        self.assertTrue(line.startswith("PIN-pin_mismatch "), line)
        self.assertIn("synthetics/projectlog.py", line)
        self.assertNotIn("commit", line.split(" differ ")[0])

    def test_a_file_missing_from_the_install_is_a_mismatch(self):
        (self.target / "synthetics" / "projectstore" / "postgres.py").unlink()
        line = self.check()
        self.assertTrue(line.startswith("PIN-pin_mismatch "), line)
        self.assertIn("synthetics/projectstore/postgres.py", line)


# ---- what join leaves to the owner (f5) ------------------------------------------------------------------------
class NextSteps(Root):
    def test_unpushed_project_logs_are_next_steps_not_a_refusal(self):
        with ProjectStore(self.root / "projects" / "alpha" / "memory.sqlite3", "alpha") as ps:
            ps.append([{"kind": "post", "body": {"topic": "t", "body": "b"}}], author=self.ea)
        r = self.join(confirm=True)
        self.assertTrue(r["ok"])
        self.assertEqual(self.written(), ["a", "b"])
        steps = "\n".join(r["next_steps"])
        self.assertIn("projects_unmigrated", steps)
        self.assertIn("synthetics project push alpha --out FILE", steps)

    def test_a_missing_company_grant_is_shown_with_its_relay_command(self):
        self.relay.grants.pop(self.eb)
        r = self.join()
        self.assertTrue(r["ok"])
        self.assertIn("`relay company grant %s %s`" % (TENANT, self.eb), "\n".join(r["next_steps"]))
        self.assertNotIn("grant %s %s`" % (TENANT, self.ea), "\n".join(r["next_steps"]))

    def test_refused_inside_a_session(self):
        with mock.patch.dict(os.environ, {"SYNTHETICS_SESSION_RUN": "run-x"}):
            with self.assertRaises(companyjoin.JoinError) as cm:
                self.join(confirm=True)
            self.assertEqual(cm.exception.code, "owner_only")
            code, out, err = self.cli("--server", SERVER, "--tenant", TENANT, "--token-dir", str(self.tokens),
                                      "--all-homes", "--confirm")
            self.assertNotEqual(code, 0)
        self.assertEqual(self.written(), [])
        self.assertEqual(self.relay.calls, [])

    def test_cli_dry_run_and_confirm_exit_codes(self):
        code, out, err = self.cli("--server", SERVER, "--tenant", TENANT, "--token-dir", str(self.tokens),
                                  "--all-homes")
        self.assertEqual(code, 0, err)
        self.assertIn("dry run", out)
        self.assertEqual(self.written(), [])
        self.relay.tokens.pop(TOKEN_B)
        code, out, err = self.cli("--server", SERVER, "--tenant", TENANT, "--token-dir", str(self.tokens),
                                  "--all-homes", "--confirm")
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)
        self.assertEqual(self.written(), [])


# ---- timeouts --------------------------------------------------------------------------------------------------
class Hanging:
    """A loopback socket that accepts and never answers."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.conns = []
        self.stop = False
        self.t = threading.Thread(target=self._accept, daemon=True)
        self.t.start()

    def _accept(self):
        self.sock.settimeout(0.2)
        while not self.stop:
            try:
                c, _ = self.sock.accept()
                self.conns.append(c)
            except OSError:
                continue

    def close(self):
        self.stop = True
        self.t.join(5)
        for c in self.conns:
            c.close()
        self.sock.close()


class Timeouts(Root):
    def test_the_network_wait_is_longer_than_the_database_connect_timeout(self):
        self.assertGreater(companyjoin.NET_TIMEOUT_S, companyjoin.RELAY_DB_CONNECT_TIMEOUT_S)
        self.join()
        self.assertEqual({c["timeout"] for c in self.relay.calls}, {companyjoin.NET_TIMEOUT_S})

    def test_urllib_transport_names_a_timeout(self):
        h = Hanging()
        self.addCleanup(h.close)
        with self.assertRaises(remoteproject.TimedOut):
            bounded(lambda: remoteproject.urllib_transport("GET", "http://127.0.0.1:%d/v1/health" % h.port, {},
                                                           None, 0.5))
        self.assertTrue(issubclass(remoteproject.TimedOut, remoteproject.Unreachable))

    def test_a_hanging_server_ends_in_server_timeout_not_a_traceback(self):
        h = Hanging()
        self.addCleanup(h.close)
        server = "http://127.0.0.1:%d" % h.port
        r = bounded(lambda: companyjoin.join(self.a, server=server, tenant=TENANT, token_dir=self.tokens,
                                             all_homes=True, confirm=True, timeout=0.5))
        self.assertEqual({x["error"] for x in r["homes"]}, {"server_timeout"})
        self.assertEqual(self.written(), [])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(companyjoin, "NET_TIMEOUT_S", 0.5), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = bounded(lambda: main(["--home", str(self.a), "company", "join", "--server", server, "--tenant",
                                         TENANT, "--token-dir", str(self.tokens), "--all-homes"]))
        self.assertEqual(code, 1)
        self.assertIn("server_timeout", out.getvalue())
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())


# ---- doctor ----------------------------------------------------------------------------------------------------
class Doctor(Root):
    def diagnose(self, **kw):
        kw.setdefault("company_transport", self.relay)
        return doctor.diagnose(self.a, launchd=lambda label: None, **kw)

    def codes(self, report, level=None):
        return [f["code"] for f in report["findings"] if level is None or f["level"] == level]

    def joined(self):
        self.assertTrue(self.join(confirm=True)["ok"])
        self.relay.calls.clear()

    def test_no_company_json_means_no_company_check_and_no_call(self):
        r = self.diagnose()
        self.assertNotIn("company", r)
        self.assertEqual(self.relay.calls, [])
        self.assertFalse(set(self.codes(r)) & {"company_ok", "company_config", "server_timeout", "pin_mismatch",
                                               "pin_unverifiable", "server_not_ready", "token_refused"})

    def test_a_joined_home_is_company_ok(self):
        self.joined()
        r = self.diagnose()
        self.assertIn("company_ok", self.codes(r, "info"))
        self.assertEqual(r["company"]["pin"], PIN)
        self.assertNotIn(TOKEN_A, json.dumps(r))

    def baseline_errors(self):
        self.joined()
        return set(self.codes(self.diagnose(), "error"))

    def test_each_tamper_hits_exactly_one_check(self):
        base = self.baseline_errors()

        def tampered(setup, undo):
            setup()
            try:
                return set(self.codes(self.diagnose(), "error")) - base
            finally:
                undo()
        tok = self.tokens / (self.ea + ".token")
        self.assertEqual(tampered(lambda: self.relay.tokens.pop(TOKEN_A),
                                  lambda: self.relay.tokens.__setitem__(TOKEN_A, self.ea)), {"token_refused"})
        files = self.relay.health[1]["pin_files"]
        self.assertEqual(tampered(lambda: self.relay.health[1].__setitem__("pin_files", {PINNED[0]: "0" * 64}),
                                  lambda: self.relay.health[1].__setitem__("pin_files", files)), {"pin_mismatch"})
        good = self.relay.health
        self.assertEqual(tampered(lambda: setattr(self.relay, "health", (503, {"ok": False, "error": "clock_skew"})),
                                  lambda: setattr(self.relay, "health", good)), {"server_not_ready"})
        self.assertEqual(tampered(lambda: os.chmod(self.a / "company.json", 0o644),
                                  lambda: os.chmod(self.a / "company.json", 0o600)), {"company_config"})
        self.assertEqual(tampered(lambda: os.chmod(tok, 0o640), lambda: os.chmod(tok, 0o600)), {"company_config"})

        def add_project():
            with ProjectStore(self.root / "projects" / "beta" / "memory.sqlite3", "beta") as ps:
                ps.append([{"kind": "post", "body": {"topic": "t", "body": "b"}}], author=self.ea)
        self.assertEqual(tampered(add_project, lambda: None), {"projects_unmigrated"})

    def test_a_failed_health_check_stops_before_the_token_call(self):
        self.joined()
        self.relay.health = (503, {"ok": False, "error": "clock_skew"})
        r = self.diagnose()
        self.assertIn("server_not_ready", self.codes(r, "error"))
        self.assertNotIn("company_ok", self.codes(r))
        self.assertEqual([c["path"] for c in self.relay.calls], ["/v1/health"])
        self.assertFalse(any("Authorization" in c["headers"] for c in self.relay.calls))

    def test_a_hanging_server_is_server_timeout(self):
        self.joined()
        h = Hanging()
        self.addCleanup(h.close)
        cj = self.a / "company.json"
        data = json.loads(cj.read_text())
        data["server"] = "http://127.0.0.1:%d" % h.port
        cj.write_text(json.dumps(data))
        r = bounded(lambda: doctor.diagnose(self.a, launchd=lambda label: None, company_timeout=0.5))
        self.assertIn("server_timeout", self.codes(r, "error"))


# ---- the public schema read (Codex's CD2 ruling 1) -------------------------------------------------------------
class SchemaState(PgDatabase, unittest.TestCase):
    def setUp(self):
        self.pg_setup()

    def test_migrated(self):
        from synthetics.projectstore import postgres as pg
        be = self.owner()
        st = be.schema_state()
        self.assertEqual(st, {"version": max(v for v, _n, _s in pg.MIGRATIONS), "missing": []})
        self.assertEqual(st["version"], be.schema_version())

    def test_behind_lists_what_is_missing(self):
        from synthetics.projectstore import postgres as pg
        last = max(v for v, _n, _s in pg.MIGRATIONS)
        be = self.owner()
        be.conn.execute("DELETE FROM projects.schema_migrations WHERE version = %s", (last,))
        st = pg.PostgresProjectBackend(self.owner_dsn, "tenant-a", "p", migrating=True)
        self.addCleanup(st.close)
        self.assertEqual(st.schema_state(), {"version": last - 1, "missing": [last]})


if __name__ == "__main__":
    unittest.main()
