"""Disposable owner root only. No launcher or real employee data."""
import os
import subprocess
import sys
import time
from unittest.mock import patch

from tests import test_steward_live as fixtures


class Runner(fixtures.LiveFixture):

    def setUp(self):
        from synthetics import steward_runner as runner
        self.runner = runner
        super().setUp()
        self.service = self.private / "service"
        self.service.mkdir(mode=0o700)
        self.enable()
        self.q = self.queue()

    def claim(self):
        return self.runner.claim(self.install, **self.q)

    def test_verified_stage(self):
        original = self.runner._verify
        def inspect(fd, report):
            self.assertEqual(os.fstat(fd).st_mode & 0o777, 0o500)
            for name in ("manifest.json", "evidence.txt"):
                self.assertEqual(os.stat(name, dir_fd=fd).st_mode & 0o777, 0o400)
            return original(fd, report)
        with patch.object(self.runner, "_verify", side_effect=inspect) as check:
            with self.claim() as result:
                self.assertEqual(result["status"], "started")
                check.assert_called_once()
                self.act(None, "show", **self.q)
                with self.claim() as other:
                    self.assertEqual(other["error"], "service_busy")
        self.assertEqual(list(self.service.iterdir()), [])
        with self.claim() as spent:
            self.assertEqual(spent["error"], "spent")

    def test_refusal_audit(self):
        with patch.object(self.runner, "_verify", side_effect=OSError("sentinel")):
            with self.claim() as result:
                self.assertEqual(result, dict(error="unsafe_stage", audited=True))
        with fixtures.closing(fixtures.sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT action, request, digest, reason FROM audit "
                                        "ORDER BY rowid DESC LIMIT 1").fetchone(),
                             ("preflight", self.q["id"], self.q["review_digest"], "unsafe_stage"))
            self.assertEqual(list(db.execute("SELECT * FROM spends")), [])
        self.act(None, "preflight", "unsafe_stage", reason="sentinel", **self.q)

    def test_cleanup_on_verify_failure(self):
        with patch.object(self.runner, "_verify", side_effect=ValueError("sentinel")):
            with self.claim() as result:
                self.assertEqual(result["error"], "unsafe_stage")
        self.assertEqual(list(self.service.iterdir()), [])

    def test_stage_corruption(self):
        original = self.runner._verify
        for edit in ("bytes", "extra", "mode"):
            def corrupt(fd, report):
                os.fchmod(fd, 0o700)
                name = "extra" if edit == "extra" else "evidence.txt"
                if edit != "extra":
                    os.chmod(name, 0o600, dir_fd=fd)
                if edit != "mode":
                    out = os.open(name, os.O_CREAT | os.O_WRONLY, 0o400, dir_fd=fd)
                    os.write(out, b"x")
                    os.close(out)
                    os.chmod(name, 0o400, dir_fd=fd)
                os.fchmod(fd, 0o500)
                return original(fd, report)
            with patch.object(self.runner, "_verify", side_effect=corrupt):
                with self.claim() as r:
                    self.assertEqual(r["error"], "unsafe_stage")
            self.assertEqual(self.act(None, "show", **self.q)["status"], "queued")

    def test_change_after_stage(self):
        original = self.runner._verify
        def swap(fd, report):
            result = original(fd, report)
            self.bundle("author", "other")
            return result
        with patch.object(self.runner, "_verify", side_effect=swap):
            with self.claim() as r:
                self.assertEqual(r["error"], "bundle_changed")
        self.assertEqual(self.act(None, "show", **self.q)["status"], "queued")

    def test_revoke_after_stage(self):
        original = self.runner._verify
        def revoke(fd, report):
            result = original(fd, report)
            self.act("two", "revoke", **self.q)
            return result
        with patch.object(self.runner, "_verify", side_effect=revoke):
            with self.claim() as r:
                self.assertEqual(r["error"], "revoked")

    def test_unsafe_service(self):
        self.service.rmdir()
        self.service.symlink_to(self.folder)
        with self.claim() as r:
            self.assertIn("error", r)
        self.assertEqual(self.act(None, "show", **self.q)["status"], "queued")

    def child(self):
        return self.runner._child(self.install, **self.q)

    def test_effect_and_independent_proof(self):
        with self.assertRaises(self.runner.Refusal):
            self.child()
        self.assertFalse(self.target.exists())
        with self.claim() as claim:
            with patch("os.mkdir", wraps=os.mkdir) as make:
                proof = self.child()
                self.assertEqual(sum(os.path.basename(c.args[0]) == self.target.name
                                     for c in make.call_args_list), 1)
                self.assertEqual(make.call_args.args, (self.target.name, 0o700))
                self.assertIsInstance(make.call_args.kwargs["dir_fd"], int)
            self.assertEqual(self.target.stat().st_mode & 0o7777, 0o700)
            pins = claim["pins"]
            check = self.runner._postcheck
            self.assertEqual(check(pins, proof), "created")
            with self.assertRaises(self.runner.Refusal):
                self.child()
            for bad in (None, "", "0"*64, proof+"\n"):
                self.assertEqual(check(pins, bad), "uncertain")
            self.target.rename(self.root / "first")
            self.target.mkdir(mode=0o700)
            self.assertEqual(check(pins, proof), "uncertain")
            self.target.rmdir()
            self.target.symlink_to(self.root / "first")
            self.assertEqual(check(pins, proof), "uncertain")

    def test_existing_no_touch(self):
        self.target.mkdir(mode=0o700)
        sentinel = self.target / "sentinel"
        sentinel.write_bytes(b"private")
        self.q = self.queue()
        before = self.target.stat()
        with self.claim() as claim, patch("os.mkdir", wraps=os.mkdir) as make:
            proof = self.child()
            self.assertFalse(any(os.path.basename(c.args[0]) == self.target.name
                                 for c in make.call_args_list))
            self.assertEqual(self.runner._postcheck(claim["pins"], proof), "unchanged")
        self.assertEqual(before.st_ctime_ns, self.target.stat().st_ctime_ns)
        self.assertEqual(sentinel.read_bytes(), b"private")

    def test_after_handoff_swap(self):
        original = self.live.decide
        def race(*a, **kw):
            r = original(*a, **kw)
            self.assertEqual(r["status"], "handed_off")
            self.target.symlink_to(self.folder)
            return r
        with self.claim(), patch.object(self.live, "decide", side_effect=race):
            with self.assertRaises(self.runner.Refusal):
                self.child()
            self.assertTrue(self.target.is_symlink())

    def test_missing_handoff_ack(self):
        original = self.live.decide
        def lost(*a, **kw):
            self.assertEqual(original(*a, **kw)["status"], "handed_off")
            return dict(error="storage", audited=False)
        with self.claim():
            with patch.object(self.live, "decide", side_effect=lost):
                with self.assertRaises(self.runner.Refusal):
                    self.child()
            with self.assertRaises(self.runner.Refusal):
                self.child()
        self.assertFalse(self.target.exists())

    def archive(self, body):
        import hashlib
        import zipfile
        path = self.private / "release.zip"
        path.unlink(missing_ok=True)
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("synthetics/__init__.py", "")
            z.writestr("synthetics/steward_service.py",
                       "import os, sys\ndef child_main(key, digest, pins, data):\n" +
                       "".join("    "+line+"\n" for line in body.splitlines()))
        path.chmod(0o400)
        pins = self.act(None, "show", **self.q)["pins"]
        config = self.private / "config.json"
        config.write_bytes(b"policy")
        config.chmod(0o600)
        pins["policy"]["config"] = hashlib.sha256(config.read_bytes()).hexdigest()
        pins["policy"]["release"] = hashlib.sha256(path.read_bytes()).hexdigest()
        return pins

    def launch(self, pins):
        from contextlib import ExitStack
        with ExitStack() as stack:
            return self.runner._launch(pins, self.runner._service(stack, self.root))

    def test_isolated_channel(self):
        pins = self.archive("""
assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
assert os.getcwd() == '/' and not sys.stdin.read()
assert os.getpid() == os.getpgrp()
assert not set(os.environ) - {'LC_CTYPE'}
print('sentinel')
return digest
""")
        launch = self.launch
        # Some Python builds disable bytecode even without -B. Check argv too.
        proc = self.runner.subprocess
        with patch.object(proc, "Popen", wraps=proc.Popen) as spawn:
            self.assertEqual(launch(pins), self.live._digest(pins))
        self.assertEqual(spawn.call_args.args[0][1:5], ["-I", "-S", "-B", "-c"])
        pins["policy"]["release"] = "f"*64
        self.assertIsNone(launch(pins))

    def test_child_has_independent_deadline(self):
        pins = self.archive("""
import signal
assert signal.getsignal(signal.SIGALRM) == signal.SIG_DFL
assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= 30
return digest
""")
        self.assertEqual(self.launch(pins), self.live._digest(pins))

    def test_child_requires_pinned_config(self):
        pins = self.archive("assert data == b'policy'\nreturn digest")
        self.assertEqual(self.launch(pins), self.live._digest(pins))
        (self.private / "config.json").write_bytes(b"other")
        self.assertIsNone(self.launch(pins))

    def test_bad_proof_and_timeout(self):
        for body in ("return 'f'*65", "raise RuntimeError('sentinel')",
                     "import time; time.sleep(5)"):
            pins = self.archive(body)
            with patch.object(self.runner, "_LIMIT", 0.5):
                self.assertIsNone(self.launch(pins))

    def test_run_and_replay(self):
        with patch.object(self.runner, "_launch", side_effect=lambda pins, service: self.child()) as launch:
            self.assertEqual(self.runner.run(self.install, **self.q)["status"], "created")
            self.assertEqual(self.runner.run(self.install, **self.q)["error"], "spent")
            launch.assert_called_once()

    def test_no_proof_blocks_queue(self):
        other = self.queue()
        with patch.object(self.runner, "_launch", return_value=None) as launch:
            self.assertEqual(self.runner.run(self.install, **self.q)["status"], "uncertain")
            self.assertEqual(self.runner.run(self.install, **other)["error"], "reconciliation_required")
            launch.assert_called_once()

    def test_start_ack_lost(self):
        original = self.live.decide
        def lost(layout, action, **kw):
            r = original(layout, action, **kw)
            return dict(error="lost", audited=False) if action == "start" else r
        with patch.object(self.live, "decide", side_effect=lost), patch.object(self.runner, "_launch") as launch:
            self.assertEqual(self.runner.run(self.install, **self.q)["error"], "lost")
            launch.assert_not_called()
        self.assertEqual(self.act(None, "show", **self.q)["status"], "started")

    def test_inherited_writer_deadline(self):
        import signal
        pins = self.archive("""
import subprocess
subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(5)'],
                 pass_fds=(int(sys.argv[-1]),))
return digest
""")
        with patch.object(self.runner, "_LIMIT", 1), patch("os.killpg", wraps=os.killpg) as kill:
            self.assertIsNone(self.launch(pins))
            kill.assert_called_once()
            self.assertEqual(kill.call_args.args[1], signal.SIGKILL)

    def ended(self, pid):
        """Ended, but not reaped yet."""
        return subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], stdout=subprocess.PIPE).stdout.startswith(b"Z")

    def test_a_child_that_ends_just_before_the_kill_is_reaped(self):
        # It sends too much and ends. Until it is reaped, macOS answers killpg with EPERM.
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        child = subprocess.Popen([sys.executable, "-c", "import os, sys; os.write(int(sys.argv[1]), b'x' * 200)", str(w)],
                                 pass_fds=(w,), start_new_session=True)
        os.close(w)
        end = time.monotonic() + 10
        while not self.ended(child.pid) and time.monotonic() < end:
            time.sleep(0.02)
        self.assertTrue(self.ended(child.pid))
        self.assertIsNone(self.runner._receive(child, r, time.monotonic() + 5))
        self.assertEqual(child.returncode, 0)

    def test_late_ready_proof(self):
        from unittest.mock import Mock
        child = Mock(returncode=0)
        child.wait.return_value = 0
        r, w = os.pipe()
        os.write(w, b"f"*64)
        os.close(w)
        with os.fdopen(r, "rb"):
            self.assertIsNone(self.runner._receive(child, r, 0))

    def test_orphan(self):
        other = self.queue()
        with self.claim():
            self.assertEqual(self.runner.recover(self.install)["error"], "service_busy")
        self.assertEqual(self.runner.recover(self.install)["status"], "uncertain")
        self.assertEqual(self.runner.recover(self.install)["status"], "idle")
        with self.assertRaises(self.runner.Refusal):
            self.child()
        self.act(None, "start", "reconciliation_required", **other)
        self.act("one", "reconcile", "owner_required", checked=True, **self.q)
        self.act(None, "reconcile", "inspection_required", **self.q)
        self.act(None, "reconcile", "review_digest_mismatch", checked=True,
                 **dict(self.q, review_digest="0"*64))
        self.act(None, "reconcile", checked=True, **self.q)
        self.act(None, "reconcile", "already_reconciled", checked=True, **self.q)
        self.assertEqual(self.act(None, "show", **self.q)["status"], "uncertain")
        self.act(None, "start", "spent", **self.q)
        self.act(None, "start", **other)
        self.assertFalse(self.target.exists())

    def test_service_lock_passed(self):
        pins = self.archive("""
import stat
assert stat.S_ISDIR(os.fstat(int(sys.argv[-2])).st_mode)
return digest
""")
        from contextlib import ExitStack
        with ExitStack() as stack:
            fd = self.runner._service(stack, self.root)
            self.assertEqual(self.runner._launch(pins, fd), self.live._digest(pins))

    def test_handoff_target_read_failure(self):
        with self.claim(), patch.object(self.live, "_target", side_effect=OSError("sentinel")):
            r = self.live.decide(self.install, "handoff", **self.q)
            self.assertEqual(r, dict(error="target_unavailable", audited=True))
        with fixtures.closing(fixtures.sqlite3.connect(self.path)) as db:
            self.assertEqual(list(db.execute("SELECT * FROM handoffs")), [])

    def _interrupt(self, after_start, action):
        import threading
        paused, resume = threading.Event(), threading.Event()
        results = []
        original = self.runner._verify

        def pause():
            paused.set()
            if not resume.wait(5):
                raise TimeoutError

        def verify(fd, report):
            original(fd, report)
            if not after_start:
                pause()

        def launch(*args):
            if after_start:
                pause()
            return self.child()

        def run():
            results.append(self.runner.run(self.install, **self.q))

        with patch.object(self.runner, "_verify", side_effect=verify), patch.object(
                self.runner, "_launch", side_effect=launch) as spawn:
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            try:
                self.assertTrue(paused.wait(5))
                with self.claim() as other:
                    self.assertEqual(other["error"], "service_busy")
                if action == "stop":
                    stopped = self.act(None, "stop")
                    self.assertEqual(stopped["in_flight"], [self.q["id"]] if after_start else [])
                else:
                    self.act("one", "revoke", "in_flight" if after_start else None, **self.q)
            finally:
                resume.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(spawn.call_count, int(after_start))
            self.assertEqual(self.target.exists(), after_start)
            if after_start:
                self.assertEqual(results[0]["status"], "created")
            else:
                self.assertEqual(results[0]["error"], "disabled" if action == "stop" else "revoked")

    def test_stop_during_stage(self):
        self._interrupt(False, "stop")

    def test_revoke_during_stage(self):
        self._interrupt(False, "revoke")

    def test_stop_during_launch(self):
        self._interrupt(True, "stop")

    def test_revoke_during_launch(self):
        self._interrupt(True, "revoke")
