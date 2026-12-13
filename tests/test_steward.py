"""The only Steward command is a dry inspection, even on success."""

import contextlib
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from synthetics import cli

ID = "ab" * 16
AUTHOR = "employee-" + "1" * 32
NOW = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
TEXT = b"sentinel\n"
HASH = hashlib.sha256(TEXT).hexdigest()
MANIFEST = dict(v=1, artifact=ID, operation="meetings.mkdir", contributors=[AUTHOR],
                expires="2030-01-01T00:00:01Z", evidence_sha256=HASH)
RAW = json.dumps(MANIFEST).encode()


def golden(raw=RAW, text=TEXT):
    frame = (b"steward-v1\0" + struct.pack(">Q12sQQ", 12, b"evidence.txt", 384, len(text)) + text
             + struct.pack(">Q13sQQ", 13, b"manifest.json", 384, len(raw)) + raw)
    return hashlib.sha256(frame).hexdigest()


@unittest.skipIf(os.geteuid() == 0, "requires a non-root account")
class Inspect(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / ".synthetics-steward" / "inbox" / ID
        self.dirs = [self.folder.parents[1], self.folder.parent, self.folder]
        for path in self.dirs:
            path.mkdir(mode=0o700)
        self.m = self.folder / "manifest.json"
        self.e = self.folder / "evidence.txt"
        self.m.write_bytes(RAW)
        self.e.write_bytes(TEXT)
        for path in [self.m, self.e]:
            path.chmod(0o600)

    def inspect(self, artifact=ID):
        from synthetics import steward
        return steward.inspect_bundle(artifact, root=self.root, clock=lambda: NOW)

    def refused(self, artifact=ID):
        result = self.inspect(artifact)
        self.assertEqual(set(result), {"error"})
        self.assertIn(result["error"], {"invalid_id", "unsafe_bundle", "invalid_manifest",
                                        "invalid_evidence", "expired", "unsafe_account"})

    def test_report(self):
        self.assertEqual(self.inspect(), {
            "artifact": ID, "dry_run": True, "approved": False, "digest": golden(),
            "claimed_contributors": [AUTHOR], "expires": MANIFEST["expires"],
            "evidence": {"name": "evidence.txt", "bytes": len(TEXT), "sha256": HASH},
            "operation": "meetings.mkdir", "target": "account home/Synthetics-meetings",
            "effect": "Create directory 0700 only if absent; no contents access or removal.",
            "requires": ["account home", "installed runtime and policy pins"],
            "precheck": "Owned real directory 0700 is a no-op; refuse links, mismatch or race.",
            "postcheck": "Independently verify owner, real directory and mode 0700.",
            "verified_provenance": False, "checks_performed": False})
        self.m.write_bytes(RAW + b" ")
        self.assertEqual(self.inspect()["digest"], golden(RAW + b" "))

    def test_digest_order_and_mode(self):
        from synthetics.steward import _digest
        pairs = {"manifest.json": (384, RAW), "evidence.txt": (384, TEXT)}
        self.assertEqual(_digest(pairs), golden())
        self.assertEqual(_digest(dict(reversed(list(pairs.items())))), golden())
        for name, mode, body in [("Evidence.txt", 384, TEXT), ("evidence.txt", 385, TEXT),
                                 ("evidence.txt", 384, b"Sentinel\n"), ("evidence.txt", 384, TEXT+b"x")]:
            self.assertNotEqual(_digest({"manifest.json": (384, RAW), name: (mode, body)}), golden())

    def test_id(self):
        for item in ["", ID.upper(), ID+"\n", ID+"a", ID[:-1], "../"+ID, "sentinel", "\0", "１"*32]:
            self.assertEqual(self.inspect(item), {"error": "invalid_id"})

    def test_expiry(self):
        for date in ["2029-12-31T23:59:59Z", "2030-01-01T00:00:00Z", "0001-01-01T00:00:00Z"]:
            self.m.write_text(json.dumps(dict(MANIFEST, expires=date)))
            self.assertEqual(self.inspect(), {"error": "expired"})
        self.m.write_text(json.dumps(dict(MANIFEST, expires="9999-12-31T23:59:59Z")))
        self.assertFalse(self.inspect()["approved"])

    def test_manifest(self):
        for key, bad in {
            "v": [True, 1.0, 2, float("inf"), float("nan"), "1"],
            "artifact": ["1"*32, ID.upper(), None],
            "contributors": [[], AUTHOR, [AUTHOR]*2, [AUTHOR.upper()], [AUTHOR+"\n"],
                             ["employee-x"], [True], ["employee-%032x" % i for i in range(17)]],
            "expires": ["2031-1-1T00:00:00Z", "2031-02-29T00:00:00Z", "2031-01-01", None,
                        "2031-01-01T00:00:00+00:00", "2031-01-01T00:00:00Z\n"],
            "evidence_sha256": [None, HASH.upper(), "0"*64],
            "operation": [False, {}, "unknown"]
        }.items():
            for value in bad:
                self.m.write_text(json.dumps(dict(MANIFEST, **{key: value})))
                self.refused()
            self.m.write_text(json.dumps({k: v for k, v in MANIFEST.items() if k != key}))
            self.refused()
        for raw in [b"", b"[]", b"null", b'{"v":1,' + RAW[1:], b"\xff", RAW+b"{}", b"["*2000+b"]"*2000]:
            self.m.write_bytes(raw)
            self.refused()

    def test_closed_catalog(self):
        for op in ("payment purchase privacy tcc os.consent oauth signin credential.read "
                   "credential.print private.data home.delete memory.delete backup.delete "
                   "steward.change policy.change install backup i100 hire").split():
            for value in [op, ["meetings.mkdir", op]]:
                self.m.write_text(json.dumps(dict(MANIFEST, operation=value)))
                self.refused()
        for key in "command args path env plugin effect target precheck postcheck approved digest".split():
            self.m.write_text(json.dumps(dict(MANIFEST, **{key: "sentinel"})))
            self.refused()

    def test_evidence(self):
        for text in [b"", b"\xff", b"\0", b"\t", b"\r", b"\x7f", b"\xc2\x80", "\u202e".encode(), b"a"*65537]:
            self.e.write_bytes(text)
            self.m.write_text(json.dumps(dict(MANIFEST, evidence_sha256=hashlib.sha256(text).hexdigest())))
            self.refused()

    def test_limits(self):
        text = b"x"*65536
        self.e.write_bytes(text)
        raw = RAW.replace(HASH.encode(), hashlib.sha256(text).hexdigest().encode()).ljust(8192)
        self.m.write_bytes(raw)
        self.assertEqual(self.inspect()["digest"], golden(raw, text))
        self.m.write_bytes(raw+b" ")
        self.refused()

    def test_permissions_links(self):
        for path in [*self.dirs, self.m, self.e]:
            mode = path.stat().st_mode & 0o777
            for change in [0o004, 0o020, 0o1000, 0o100]:
                path.chmod(mode ^ change)
                self.refused()
                path.chmod(mode)
            old = self.root / "old"
            path.rename(old)
            self.refused()
            path.symlink_to(old)
            self.refused()
            path.unlink()
            old.rename(path)
        os.link(self.e, self.root / "link")
        self.refused()

    def test_names(self):
        extra = self.folder / ".hidden"
        extra.touch()
        self.refused()
        extra.unlink()
        self.e.rename(extra)
        extra.rename(self.folder / "Evidence.txt")
        self.refused()

    def test_special(self):
        self.e.unlink()
        self.e.mkdir()
        self.refused()
        self.e.rmdir()
        os.mkfifo(self.e, 0o600)
        code = ("from synthetics.steward import inspect_bundle; from pathlib import Path; "
                "import sys; print(inspect_bundle(sys.argv[1], root=Path(sys.argv[2])))")
        out = subprocess.check_output([sys.executable, "-B", "-c", code, ID, str(self.root)], timeout=10)
        self.assertEqual(out.strip(), b"{'error': 'unsafe_bundle'}")

    def test_drift(self):
        read = os.read
        for action in ["add", "replace", "truncate", "redirect", "short", "io"]:
            def hook(fd, n):
                data = read(fd, n)
                if action == "short":
                    return b""
                if action == "io":
                    raise OSError("sentinel")
                if action == "redirect":
                    self.folder.rename(self.root / "old")
                if action == "replace":
                    self.e.unlink()
                    self.e.write_bytes(TEXT)
                    self.e.chmod(0o600)
                if action == "truncate":
                    self.e.write_bytes(b"")
                if action == "add":
                    (self.folder / "extra").touch()
                return data
            with patch("os.read", hook):
                self.refused()
            if action == "redirect":
                (self.root / "old").rename(self.folder)
            (self.folder / "extra").unlink(missing_ok=True)
            self.e.write_bytes(TEXT)

    def test_account(self):
        with patch("os.geteuid", return_value=0), patch("pathlib.Path.lstat", side_effect=AssertionError):
            self.assertEqual(self.inspect(), {"error": "unsafe_account"})
        for uid in [0, os.geteuid()+1]:
            with patch("os.geteuid", return_value=uid):
                self.assertEqual(self.inspect(), {"error": "unsafe_account"})

    def test_pre_open_checks(self):
        from types import SimpleNamespace
        stat, opened = os.stat, os.open
        for field in ["st_uid", "st_ino"]:
            def changed(path, **kwargs):
                info = stat(path, **kwargs)
                if path != "manifest.json":
                    return info
                fields = {k: getattr(info, k) for k in dir(info) if k.startswith("st_")}
                fields[field] += 1
                return SimpleNamespace(**fields)

            def guarded(path, flags, **kwargs):
                self.assertTrue(flags & os.O_NOFOLLOW)
                self.assertTrue(flags & os.O_NONBLOCK)
                if field == "st_uid":
                    self.assertNotEqual(path, "manifest.json")
                return opened(path, flags, **kwargs)

            with patch("os.stat", changed), patch("os.open", guarded):
                self.refused()

    def test_cli(self):
        cli.parser()  # import command modules (install resolves its own __file__)
        for valid in [True, False]:
            stdout, stderr = io.StringIO(), io.StringIO()
            if not valid:
                self.m.write_bytes(b"sentinel")
            with contextlib.ExitStack() as stack:
                stack.enter_context(contextlib.redirect_stdout(stdout))
                stack.enter_context(contextlib.redirect_stderr(stderr))
                stack.enter_context(patch.dict(os.environ, HOME=str(self.root/"sentinel")))
                stack.enter_context(patch("pwd.getpwuid")).return_value.pw_dir = str(self.root)
                stack.enter_context(patch("synthetics.steward._now", return_value=NOW))
                for name in ["synthetics.cli.Store", "pathlib.Path.resolve", "os.mkdir", "os.write",
                             "subprocess.Popen", "os.system"]:
                    stack.enter_context(patch(name, side_effect=AssertionError(name)))
                stat = os.stat
                def checked(path, *args, **kwargs):
                    self.assertNotIn("Synthetics-meetings", str(path))
                    return stat(path, *args, **kwargs)
                stack.enter_context(patch("os.stat", checked))
                rc = cli.main(["--home", "~missing_sentinel/path", "steward", "inspect", ID])
            self.assertEqual(stderr.getvalue(), "")
            self.assertEqual(rc, 0 if valid else 1)
            self.assertNotIn("sentinel", stdout.getvalue())
            self.assertEqual(json.loads(stdout.getvalue()), self.inspect())
