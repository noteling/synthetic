"""Only synthetic files; never exercise a live employee's grants."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from synthetics import boxed_shell
from synthetics.store import Store


class Box(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = Store(self.root / 'employee')
        self.addCleanup(self.store.close)
        self.store.initialize('Synthetic', 'fixture')
        self.ws = self.store.workspace
        self.other = self.root / 'other'
        self.ro = self.root / 'read "quoted"'
        self.rw = self.root / 'write space'
        for folder in (self.other, self.ro, self.rw, self.ws, self.store.home):
            folder.mkdir(exist_ok=True)
            (folder / 'fixture').write_text('synthetic\n')
        self.grant(self.ro, 'read')
        self.write = self.grant(self.rw, 'write')

    def grant(self, path, mode):
        return self.store.access_grant(path, mode, 'fixture', 'fixture')

    def test_invalid_roots(self):
        for path in (self.store.home, self.root, self.root / 'missing',
                     self.ro, self.root / 'bad\nname', Path('/')):
            with self.subTest(path=path):
                grant = self.grant(path, 'write')
                with self.assertRaises(ValueError):
                    boxed_shell.profile(self.store)
                self.store.access_revoke(grant['id'], 'fixture')

    def test_sensitive(self):
        with patch.object(Path, 'home', return_value=self.root):
            for directory in ('.gnupg', '.kube', 'Library', '.ssh'):
                folder = self.root / directory
                folder.mkdir()
                grant = self.grant(folder, 'read')
                with self.assertRaises(ValueError):
                    boxed_shell.profile(self.store)
                self.store.access_revoke(grant['id'], 'fixture')

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_links(self):
        for folder in (self.other, self.ro):
            result = boxed_shell.run(self.store, 'ln "$1/fixture" new', str(folder))
            self.assertNotEqual(result.returncode, 0, result)
            self.assertIn(b'Operation not permitted', result.stderr)
            self.assertFalse((self.ws / 'new').exists())

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_limits(self):
        with self.assertRaisesRegex(ValueError, "output"):
            boxed_shell.run(self.store, 'while :; do echo abc >&2; done', limit=1024)
        with self.assertRaisesRegex(ValueError, "timeout"):
            boxed_shell.run(self.store, 'exec >/dev/null 2>&1; sleep 2', timeout=0.2)
        with self.assertRaisesRegex(ValueError, "timeout"):
            boxed_shell.run(self.store, 'sleep 2 & wait', timeout=0.2)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_background_cleanup(self):
        result = boxed_shell.run(self.store,
                                 '(sleep 0.3; echo late > late) >/dev/null 2>&1 & echo ready')
        self.assertEqual(result.stdout, b'ready\n', result)
        time.sleep(0.5)
        self.assertFalse((self.ws / 'late').exists())

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_file_task(self):
        result = boxed_shell.run(self.store, 'mkdir docs && cat "$1/fixture" >docs/task && cat docs/task', str(self.ro))
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, b'synthetic\n')
        self.assertEqual(result.stderr, b'')

    def test_redirected(self):
        for path in (self.rw, self.ws):
            path.rename(self.root / 'saved')
            path.symlink_to(self.other)
            with self.assertRaises(ValueError):
                boxed_shell.profile(self.store)
            path.unlink()
            (self.root / 'saved').rename(path)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_network_denied(self):
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            port = str(listener.getsockname()[1])
            command = """/bin/bash -c 'echo test >/dev/tcp/127.0.0.1/"$1"' child "$1" """
            listener.settimeout(2)
            subprocess.run(['/bin/sh', '-c', command, 'control', port],
                           env=dict(PATH='/bin', HOME=str(self.ws)), cwd=self.ws,
                           timeout=3, check=True)
            with listener.accept()[0] as conn:
                conn.settimeout(2)
                self.assertEqual(conn.makefile('rb').readline(), b'test\n')
            result = boxed_shell.run(self.store, command, port)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b'Operation not permitted', result.stderr)
            listener.setblocking(False)
            with self.assertRaises(BlockingIOError):
                listener.accept()

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_policy(self):
        for name, target in [('outside', self.other), ('readonly', self.ro), ('grant', self.rw)]:
            (self.ws / name).symlink_to(target)
        with patch.dict(os.environ, BOX_TEST_SECRET='private'):
            result = boxed_shell.run(self.store, 'test -z "$BOX_TEST_SECRET" && test "$HOME" = "$PWD"')
            self.assertEqual(result.returncode, 0, result)
        for active in (True, False):
            if not active:
                self.store.access_revoke(self.write['id'], 'fixture')
            for path, read, write in [(self.store.home, False, False), (self.ws / "..", False, False),
                                      (self.ws, True, True), (self.ro, True, False),
                                      (self.rw, active, active), (self.other, False, False),
                                      (self.ws / 'outside', False, False),
                                      (self.ws / 'readonly', True, False),
                                      (self.ws / 'grant', active, active)]:
                for cmd, allowed in [('read x < "$1/fixture" && test "$x" = synthetic', read),
                                     ('echo ok > "$1/output"', write)]:
                    with self.subTest(active=active, path=path, cmd=cmd):
                        result = boxed_shell.run(self.store, '/bin/sh -c "$1" child "$2"', cmd, str(path))
                        self.assertEqual(result.returncode == 0, allowed, result)
                        if not allowed:
                            self.assertIn(b'Operation not permitted', result.stderr)
                        output = path / 'output'
                        self.assertEqual(output.exists(), write and cmd.startswith('echo'))
                        if output.exists():
                            output.unlink()
        # Explicit scope limit: an existing hard link shares the underlying file.
        os.link(self.other / 'fixture', self.ws / 'alias')
        result = boxed_shell.run(self.store, 'echo changed > alias')
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual((self.other / 'fixture').read_text(), 'changed\n')
