"""Only synthetic files; never exercise a live employee's grants."""
import json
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

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_workspace_cd(self):
        office = self.ws / 'Office'
        child = office / 'in progress'
        nested = child / 'nested'
        nested.mkdir(parents=True)
        args = (child.name, '', '-P', 'a "quote" $x; *', 'two\nlines')
        result = boxed_shell.run(self.store, r"""
            mark() { pwd && echo "$1" > note && cat note; }
            cd Office && mark first && cd "$1" && mark child &&
            cd nested && mark nested && cd ../.. && mark back &&
            cd "$HOME" && pwd && printf '%s\0' "$0" "$@"
        """, *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b'')
        paths = [(office, 'first'), (child, 'child'), (nested, 'nested'), (office, 'back')]
        expected = ''.join(f'{path}\n{label}\n' for path, label in paths)
        expected += f'{self.ws}\n' + ''.join(arg + '\0' for arg in ('boxed-shell', *args))
        self.assertEqual(result.stdout, expected.encode())
        for path, label in paths[1:]:
            self.assertEqual((path / 'note').read_text(), label + '\n')

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_parent_cd(self):
        (self.ws / 'back').symlink_to(self.store.home)
        for path in ('..', str(self.store.home), 'back', '/'):
            with self.subTest(path=path):
                result = boxed_shell.run(self.store, 'cd "$1"', path)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b'cd:', result.stderr)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_parent_files(self):
        (self.ws / 'back').symlink_to(self.store.home)
        # Bypass the convenience function for physical traversal. Require
        # proof of a successful cd before counting a file denial.
        for path in ('..', str(self.store.home), 'back'):
            for traverse in (False, True):
                prefix = 'command cd -P "$1" && echo entered && ' if traverse else ''
                target = '.' if traverse else '"$1"'
                for op in ('ls {}/', 'cat {}/fixture', 'echo bad > {}/forbidden'):
                    with self.subTest(path=path, traverse=traverse, op=op):
                        result = boxed_shell.run(self.store, prefix + op.format(target), path)
                        self.assertNotEqual(result.returncode, 0, result)
                        self.assertEqual(result.stdout, b'entered\n' if traverse else b'', result)
                        self.assertIn(b'Operation not permitted', result.stderr)
                        self.assertFalse((self.store.home / 'forbidden').exists())
                        self.assertFalse((self.ws / 'forbidden').exists())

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

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_exit_not_yet_reapable(self):
        # killpg can say EPERM shortly before the exited child can be reaped.
        # Hide the exit from poll and wait for 50 ms to hold that window open.
        ready = []

        def refuse(*args):
            ready.append(time.monotonic() + .05)
            raise PermissionError(1, 'x')

        def hide(real, empty):
            def call(proc, *args, **kwargs):
                if ready and time.monotonic() < ready[0]:
                    return empty
                return real(proc, *args, **kwargs)
            return call

        popen = subprocess.Popen
        with patch.object(popen, '_internal_poll', hide(popen._internal_poll, None)), \
                patch.object(popen, '_try_wait', hide(popen._try_wait, (0, 0))), \
                patch.object(boxed_shell.os, 'killpg', side_effect=refuse):
            result = boxed_shell.run(self.store, 'echo ok; exit 3')
        self.assertEqual((result.returncode, result.stdout), (3, b'ok\n'))

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_refused_kill_of_live_child_still_raises(self):
        with patch.object(boxed_shell.os, 'killpg', side_effect=PermissionError(1, 'x')):
            with self.assertRaises(PermissionError):
                boxed_shell.run(self.store, '/bin/sleep 3', timeout=.2)

    def brain(self, boxed=True):
        from synthetics.configuredbrain import ConfiguredBrain
        config = self.root / 'brain.json'
        executor = dict(adapter='claude-cli', executable=sys.executable)
        if boxed:
            executor['sandbox'] = 'boxed-shell'
        config.write_text(json.dumps(dict(version=1, executor=executor,
                                          connection=dict(protocol='claude-login'))))
        return ConfiguredBrain(self.store.home, config)

    def test_local_doctor_explains_first_refusal(self):
        from synthetics import doctor
        self.brain()
        config = self.root / 'brain.json'

        def diagnose():
            with patch.object(Path, 'home', return_value=self.root), \
                    patch.object(subprocess, 'Popen', side_effect=AssertionError):
                return doctor.diagnose(self.store.home, brain_config=config)

        for path, reason in ((self.root / 'Library' / 'example', '~/Library'),
                             (self.root / 'missing', 'existing directory'),
                             (self.ro, 'conflicts'),
                             (Path('/'), 'too broad'),
                             (self.store.home, 'employee home')):
            with self.subTest(path=path):
                grant = self.grant(path, 'write')
                report = diagnose()
                self.assertIn('boxed_root_rejected', {f['code'] for f in report['findings']})
                problem = report['access']['box_refusal']
                self.assertIn(json.dumps(str(path)), problem)
                self.assertIn(reason, problem)
                self.assertIn('whole box', problem)
                self.assertIn(problem, doctor.render(report))
                self.store.access_revoke(grant['id'], 'fixture')
                self.assertNotIn('box_refusal', diagnose()['access'])

    def test_full_argv(self):
        brain = self.brain(False)
        args = brain.delegate.command('run-test', self.store.access_list())
        native = 'Read,Write,Edit,Grep,Glob,Bash,ToolSearch'
        self.assertEqual(args[args.index('--tools')+1], native)
        self.assertEqual(args[args.index('--allowedTools')+1], native + ',mcp__synthetics__*')
        self.assertEqual(args[args.index('--add-dir')+1:args.index('--model')],
                         [g['path'] for g in self.store.access_list()])
        self.assertNotIn('--boxed-shell', args[args.index('--mcp-config')+1])
        self.assertEqual(brain.capabilities['shell_sandbox'], 'host-account')

    def test_boxed_argv_and_doctor(self):
        from synthetics import doctor
        brain = self.brain()
        args = brain.delegate.command('run-test', self.store.access_list())
        self.assertEqual(args[args.index('--tools')+1], 'ToolSearch')
        self.assertEqual(args[args.index('--allowedTools')+1], 'ToolSearch,mcp__synthetics__*')
        self.assertNotIn('--add-dir', args)
        self.assertIn('--boxed-shell', args[args.index('--mcp-config')+1])
        self.assertEqual(brain.capabilities['shell_sandbox'], 'boxed-shell')
        report = doctor.diagnose(self.store.home, brain_config=brain.configuration.path)
        self.assertEqual(report['access']['mode'], 'Boxed shell (Claude only)')
        self.assertIn('denied', report['access']['network'])

    def test_start_failure_never_launches_model(self):
        from synthetics.brain import BrainError
        brain = self.brain()
        self.grant(self.root, 'write')
        with patch.object(brain.delegate, '_run_stream') as launch:
            with self.assertRaisesRegex(BrainError, 'boxed_shell'):
                brain.run(dict(run=self.store.run_begin()))
            launch.assert_not_called()

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_preflight_and_mcp(self):
        from synthetics.mcp import Server
        brain = self.brain()
        run = self.store.run_begin()
        rid = run['id']
        with patch.object(brain.delegate, '_run_stream') as launch, patch.object(brain.delegate, '_result'):
            brain.run(dict(run=run))
            launch.assert_called_once()
            self.assertNotEqual(Path(launch.call_args.args[1]).resolve(), self.ws)
        for enabled in (False, True):
            server = Server(self.store, rid, boxed=enabled)
            self.assertEqual('boxed_shell' in {t['name'] for t in server.tools()}, enabled)
            if not enabled:
                with self.assertRaises(ValueError):
                    server.call('boxed_shell', {'command': 'echo private-marker'})
        command = 'echo private-marker > note && cat note'
        self.assertEqual(server.call('boxed_shell', dict(command=command))['stdout'], 'private-marker\n')
        self.assertNotIn('private-marker', (self.store.home / 'runs' / (rid+'.mcp.jsonl')).read_text())
        server.meeting = 'meeting'
        self.assertNotIn('boxed_shell', {t['name'] for t in server.tools()})
        with self.assertRaises(ValueError):
            server.call('boxed_shell', dict(command=':'))
        server.meeting = None
        self.store.run_finish(rid, 'done')
        with self.assertRaises(ValueError):
            server.call('boxed_shell', dict(command=':'))

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS sandbox')
    def test_configured_stdio_and_failed_discovery(self):
        from synthetics.brain import BrainError
        brain = self.brain()
        run = self.store.run_begin()
        args = brain.delegate.command(run['id'])
        server = json.loads(args[args.index('--mcp-config')+1])['mcpServers']['synthetics']
        request = dict(jsonrpc='2.0', id=1, method='tools/call',
                       params=dict(name='boxed_shell', arguments=dict(command='cat fixture > copy && cat copy')))
        result = subprocess.run([server['command'], *server['args']], cwd=self.store.home,
                                env={**os.environ, **server['env']}, capture_output=True,
                                input=json.dumps(request).encode()+b'\n', timeout=10, check=True)
        response = json.loads(result.stdout)['result']
        self.assertEqual(json.loads(response['content'][0]['text'])['stdout'], 'synthetic\n')
        self.assertTrue((self.ws / 'copy').exists())
        server['args'].remove('--boxed-shell')
        args[args.index('--mcp-config')+1] = json.dumps(dict(mcpServers=dict(synthetics=server)))
        with patch.object(brain.delegate, 'command', return_value=args), patch.object(
                brain.delegate, '_run_stream') as launch:
            with self.assertRaisesRegex(BrainError, 'boxed_shell'):
                brain.run(dict(run=run))
            launch.assert_not_called()
