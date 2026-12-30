"""Offline only: allow git and ditto in a private fixture, fake every other Apple tool."""
import hashlib
import json
import os
import shutil
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1] / 'helpers/deskhand4'
sys.path.insert(0, str(HERE))
import release as r
import check_dr as dr

PRODUCTION = r.MANAGEMENT
TEAM = 'AA12345678'
NAME = 'Developer ID Application: Example Company (' + TEAM + ')'
RULE = ' and '.join([dr.IDENTIFIER, 'anchor apple generic', dr.ISSUER, dr.LEAF,
                     'certificate leaf[subject.OU] = ' + TEAM])
real = subprocess.run


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Release(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        temp = tempfile.TemporaryDirectory(dir=HERE.parents[2])
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.management = self.root / 'management'
        self.management.mkdir(mode=0o700)
        (self.management / 'screen-guard').mkdir(mode=0o700)
        self.out = self.management / 'screen-guard/deskhand4'
        self.out.mkdir(mode=0o700)
        self.app = self.out / 'Deskhand 4.app'
        repo = self.root / 'repo'
        folder = repo / 'helpers/deskhand4'
        folder.mkdir(parents=True)
        for name in ('release.py', 'check_dr.py', 'Info.plist', 'Deskhand.swift', 'AgendaViewer.swift', 'Viewer.plist'):
            (folder / name).write_bytes((HERE / name).read_bytes())

        def git(*args):
            return real(['/usr/bin/git', '-c', 'user.name=Fixture', '-c',
                         'user.email=test@example.invalid', '-c', 'commit.gpgsign=false',
                         '-c', 'core.hooksPath=/dev/null', *args], cwd=repo,
                        check=True, capture_output=True).stdout
        git('init')
        git('add', '.')
        git('commit', '-m', 'fixture')
        self.commit = git('rev-parse', 'HEAD').decode().strip()
        self.pin = self.root / 'pin'
        self.pin.write_bytes(git('rev-parse', 'HEAD', 'HEAD^{tree}'))
        sums = self.root / 'SHA256SUMS'
        sums.write_text(sha(self.pin.read_bytes()) + '  pin\n')
        saved = self.root / 'first.dr'
        saved.write_text(RULE + '\n')
        self.args = [sums, sha(sums.read_bytes()), saved, sha(saved.read_bytes())]
        self.calls, self.compilers = [], []
        self.failure = None
        self.status = 'Accepted'
        self.rule = RULE
        self.payload = b'one'
        self.repo = repo
        self.damage = ''
        for patch in [mock.patch.object(r, 'UNSIGNED', sha(b'viewer'), create=True),
                      mock.patch.object(r, 'MANAGEMENT', str(self.management)), mock.patch.object(r, 'ROOT', repo),
                      mock.patch.dict(os.environ, DESKHAND_SIGNER=NAME, NOTARY_PROFILE='fake',
                                      DESKHAND_ROOT=str(self.management)),
                      mock.patch.object(subprocess, 'run', self.fake)]:
            patch.start()
            self.addCleanup(patch.stop)

    def fake(self, args, **kw):
        args = list(map(str, args))
        if args[0] == '/usr/bin/git':
            return real(args, **kw)
        self.calls.append(args)
        if self.failure in args:
            return subprocess.CompletedProcess(args, 1, b'')
        output = ''
        if 'swiftc' in args:
            self.compiler = args, kw.get('env') or {}
            self.compilers.append(args)
            target = Path(args[args.index('-o') + 1])
            target.write_bytes(b'viewer' if target.name.startswith('AgendaViewer') and
                               self.damage != 'compile' else self.payload)
        if 'lipo' in args:
            parts = args[args.index('-create') + 1:args.index('-output')]
            self.assertEqual([p.rsplit('-', 1)[1] for p in parts], ['arm64', 'x86_64'])
            Path(args[-1]).write_bytes(Path(parts[0]).read_bytes())
        if '/usr/bin/ditto' in args:
            done = real(args, **kw)
            if '-x' in args and self.damage == 'zip':
                (Path(args[-1]) / 'Deskhand 4.app/Contents/Info.plist').write_bytes(b'other')
            return done
        if args[-1].endswith('AgendaViewer.app') and '--verify' in args and self.damage == 'unsigned':
            return subprocess.CompletedProcess(args, 1, b'')
        if 'staple' in args and self.damage in ('missing', 'swap'):
            child = Path(args[-1]) / 'Contents/Helpers/AgendaViewer.app/Contents/MacOS/AgendaViewer'
            if child.exists():
                child.unlink() if self.damage == 'missing' else child.write_bytes(b'other')
        if '--sign' in args:
            sig = Path(args[-1]) / 'Contents/_CodeSignature'
            sig.mkdir()
            (sig / 'CodeResources').write_bytes(b'fake')
        if 'staple' in args:
            (Path(args[-1]) / 'Contents/CodeResources').write_bytes(b'ticket')
        if '-dr-' in args:
            output = 'Executable=test\ndesignated => ' + self.rule + '\n'
        if 'notarytool' in args:
            output = '{"status":"' + self.status + '"}'
        if '--selftest' in args:
            output = '{"selftest":"ok","exit":0}'
        return subprocess.CompletedProcess(args, 0, output if kw.get('text') else output.encode())

    def refuse(self, reason):
        with self.assertRaisesRegex(SystemExit, reason):
            r.release(*self.args)
        self.assertFalse(self.app.exists())

    def test_missing_identity(self):
        self.failure = '--sign'
        self.refuse('codesign failed')
        self.assertFalse(any('notarytool' in c for c in self.calls))

    def test_staple(self):
        self.failure = 'validate'
        self.refuse('xcrun failed')

    def test_selftest(self):
        self.failure = '--selftest'
        self.refuse('Deskhand failed')

    def test_unreviewed(self):
        self.pin.write_bytes(b'0' * 40 + self.pin.read_bytes()[40:])
        self.args[0].write_text(sha(self.pin.read_bytes()) + '  pin\n')
        self.args[1] = sha(self.args[0].read_bytes())
        self.refuse('unreviewed')
        self.assertFalse(self.calls)

    def test_history(self):
        r.release(*self.args)
        (self.out / 'release.log').write_text('{"notarized":"yes"}\n')
        with self.assertRaisesRegex(SystemExit, 'previous'):
            r.release(*self.args)

    def test_dirty(self):
        (self.repo / 'extra').touch()
        self.refuse('dirty')
        self.assertFalse(self.calls)

    def test_signer(self):
        os.environ['DESKHAND_SIGNER'] = ''
        self.refuse('signer')
        self.assertFalse(self.calls)

    def test_profile(self):
        os.environ.pop('NOTARY_PROFILE')
        self.refuse('NOTARY_PROFILE')
        self.assertFalse(self.calls)

    def test_digest(self):
        self.args[1] = '0' * 64
        self.refuse('SUMS')
        self.assertFalse(self.calls)

    def test_review(self):
        self.pin.write_text('wrong')
        self.refuse('pin')
        self.assertFalse(self.calls)

    def test_saved(self):
        self.args[3] = '0' * 64
        self.refuse('first.dr')
        self.assertFalse(self.calls)

    def test_dr(self):
        self.rule = RULE.replace(TEAM, 'ZZ98765432')
        self.refuse('unexpected Deskhand')
        self.assertFalse(any('--selftest' in c or 'notarytool' in c for c in self.calls))

    def test_notary(self):
        self.status = 'Invalid'
        self.refuse('Accepted')
        self.assertFalse(any('stapler' in c for c in self.calls))

    def test_destination(self):
        self.assertEqual(PRODUCTION, '/Users/david/projects/synthetics/.synthetics/management')
        for copied in (False, True):
            with self.subTest(copied=copied):
                alternate = self.root / str(copied)
                if copied:
                    r.release(*self.args)
                shutil.copytree(self.management, alternate)
                self.assertEqual(alternate.stat().st_mode & 0o777, 0o700)
                before = {p: p.stat() for p in alternate.rglob('*')}
                with mock.patch.dict(os.environ, DESKHAND_ROOT=str(alternate)), \
                        mock.patch.object(subprocess, 'run') as tool:
                    with self.assertRaisesRegex(SystemExit, 'unapproved destination'):
                        r.release(*self.args)
                    tool.assert_not_called()
                self.assertEqual(before, {p: p.stat() for p in alternate.rglob('*')})

    def test_relative(self):
        os.environ['DESKHAND_ROOT'] = 'relative'
        self.refuse('unapproved destination')

    def test_link(self):
        link = self.root / 'alias'
        link.symlink_to(self.management)
        os.environ['DESKHAND_ROOT'] = str(link)
        with mock.patch.object(r, 'MANAGEMENT', str(link)):
            self.refuse('private')

    def test_tmp(self):
        r.release(*self.args)
        args, env = self.compiler
        stage = next(self.out.glob('.stage-*'))
        self.assertEqual(env.get('TMPDIR'), str(stage))

    def test_cache(self):
        r.release(*self.args)
        args, _ = self.compiler
        stage = next(self.out.glob('.stage-*'))
        self.assertIn('-module-cache-path', args)
        self.assertEqual(args[args.index('-module-cache-path') + 1], str(stage / 'modules'))

    def test_owner(self):
        with mock.patch.object(os, 'getuid', return_value=os.getuid()+1):
            self.refuse('private')
        self.assertFalse((self.out / 'in-progress').exists())

    def test_mode(self):
        self.management.chmod(0o755)
        r.release(*self.args, dry=True)
        self.assertFalse(self.calls)
        self.assertEqual(list(self.out.iterdir()), [])
        for folder in (self.out.parent, self.out):
            with self.subTest(folder=folder):
                folder.chmod(0o755)
                self.refuse('private')
                folder.chmod(0o700)

    def test_root_write(self):
        for mode in (0o775, 0o757):
            with self.subTest(mode=oct(mode)):
                self.management.chmod(mode)
                self.refuse('private')
                self.assertFalse(self.calls)
                self.assertEqual(list(self.out.iterdir()), [])

    def test_unknown(self):
        self.app.mkdir()
        with self.assertRaisesRegex(SystemExit, 'previous'):
            r.release(*self.args)
        self.assertEqual(list(self.app.iterdir()), [])
        self.assertFalse(self.calls)

    def test_changed(self):
        r.release(*self.args)
        binary = self.app / 'Contents/CodeResources'
        binary.write_bytes(b'changed')
        with self.assertRaisesRegex(SystemExit, 'previous'):
            r.release(*self.args)
        self.assertEqual(binary.read_bytes(), b'changed')

    def test_team(self):
        os.environ['DESKHAND_SIGNER'] = NAME.replace(TEAM, 'DD12345678')
        self.refuse('unexpected Deskhand')
        self.assertFalse(self.calls)

    def test_id(self):
        self.rule = RULE.replace('deskhand4', 'other')
        self.refuse('unexpected Deskhand')
        self.assertFalse(any('notarytool' in c for c in self.calls))

    def test_dry(self):
        r.release(*self.args, dry=True)
        self.assertFalse(self.calls)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_order(self):
        r.release(*self.args)
        signs = [c for c in self.calls if '--sign' in c]
        self.assertEqual([Path(c[-1]).name for c in signs], ['AgendaViewer.app', 'Deskhand 4.app'])
        self.assertIn('local.synthetics.deskhand4.viewer', signs[0])
        checks = [c for c in self.calls if '--verify' in c and c[-1].endswith('AgendaViewer.app')]
        self.assertEqual(len(checks), 3)
        for check in checks:
            for token in ('--strict', f'subject.OU] = "{TEAM}"', NAME, 'local.synthetics.deskhand4.viewer',
                          'anchor apple generic', dr.LEAF, dr.ISSUER):
                self.assertIn(token, ' '.join(check))
        self.assertLess(self.calls.index(checks[0]), self.calls.index(signs[1]))
        self.assertEqual(json.loads((self.out / 'release.log').read_text()).get('viewer'), sha(b'viewer'))

    def test_other_macs(self):
        r.release(*self.args)
        targets = [c[c.index('-target') + 1] for c in self.compilers]
        self.assertEqual(targets, ['arm64-apple-macos14.0', 'x86_64-apple-macos14.0'] * 2)
        for name in ('Info.plist', 'Viewer.plist'):
            self.assertEqual(plistlib.loads((HERE / name).read_bytes())['LSMinimumSystemVersion'], r.MACOS)
        for path in (self.app, *self.app.rglob('*')):       # built under umask 077
            want = 0o755 if path.is_dir() or path.parent.name == 'MacOS' else 0o644
            self.assertEqual(path.stat().st_mode & 0o777, want, path)

    def test_archive(self):
        r.release(*self.args)
        row = json.loads((self.out / 'release.log').read_text())
        archive, out = Path(row['archive']), self.root / 'other Mac'
        self.assertEqual(row['archive_sha'], sha(archive.read_bytes()))
        real(['/usr/bin/ditto', '-x', '-k', archive, out], check=True)
        self.assertEqual(r.bundle(out / 'Deskhand 4.app'), row['bundle'])
        self.assertEqual((out / 'Deskhand 4.app/Contents/CodeResources').read_bytes(), b'ticket')

    def test_archive_differs(self):
        self.damage = 'zip'
        self.refuse('archive differs')
        self.assertFalse((self.out / 'release.log').read_text())

    def test_unsigned(self):
        self.damage = 'unsigned'
        self.refuse('codesign failed')
        self.assertFalse(any('notarytool' in c for c in self.calls))

    def test_compile(self):
        self.damage = 'compile'
        self.refuse('unsigned viewer')
        self.assertFalse(any('--sign' in c for c in self.calls))

    def test_missing(self):
        self.damage = 'missing'
        self.refuse('viewer changed')

    def test_swap(self):
        self.damage = 'swap'
        self.refuse('viewer changed')

    def test_legacy(self):
        r.release(*self.args)
        history = self.out / 'release.log'
        row = json.loads(history.read_text())
        if (self.app / 'Contents/Helpers').exists():
            shutil.rmtree(self.app / 'Contents/Helpers')
        row.pop('viewer', None)
        row['bundle'] = r.bundle(self.app)
        history.write_text(json.dumps(row) + chr(10))
        r.release(*self.args)
        last = json.loads(history.read_text().splitlines()[-1])
        self.assertEqual(r.bundle(Path(last['previous'])), row['bundle'])
        self.assertEqual(last.get('viewer'), sha(b'viewer'))

    def test_publish(self):
        binary = self.app / 'Contents/MacOS/Deskhand'
        r.release(*self.args)
        self.assertEqual(binary.read_bytes(), b'one')
        self.payload = b'two'
        self.status = 'Invalid'
        with self.assertRaisesRegex(SystemExit, 'Accepted'):
            r.release(*self.args)
        self.assertEqual(binary.read_bytes(), b'one')
        self.assertTrue((self.out / 'in-progress').is_file())
        (self.out / 'in-progress').unlink()  # simulated manual resolution
        self.status = 'Accepted'
        r.release(*self.args)
        self.assertEqual(binary.read_bytes(), b'two')
        previous = list(self.out.glob('.stage-*/Deskhand 4.app/Contents/MacOS/Deskhand'))
        self.assertIn(b'one', [p.read_bytes() for p in previous])
        lines = (self.out / 'release.log').read_text().splitlines()
        self.assertEqual(len(lines), 2)
        for line, data in zip(lines, [b'one', b'two']):
            row = json.loads(line)
            self.assertEqual(row['dr'], RULE)
            self.assertEqual(row['notarized'], 'yes')
            self.assertEqual(len(row['tree']), 40)
            self.assertEqual(len(row['bundle']), 64)
            for field in [self.commit, self.args[1], sha(data), NAME, 'notarized', RULE.split(' and ')[1]]:
                self.assertIn(field, line)
        for flag in ['--timestamp', 'runtime', 'staple', 'validate', '--selftest', NAME]:
            self.assertTrue(any(flag in c for c in self.calls), flag)


if __name__ == '__main__':
    print(sys.executable, sys.version, r.__file__, dr.__file__, flush=True)
    unittest.main(verbosity=2)
