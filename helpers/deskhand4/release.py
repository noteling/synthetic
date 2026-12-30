"""Manager-only macOS release. Read RELEASE.md before running with python3 -IB."""
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MANAGEMENT = '/Users/david/projects/synthetics/.synthetics/management'
NAME = 'Deskhand 4.app'
MACOS = '14.0'                  # the oldest one it is built for. Info.plist and Viewer.plist say the same
ARCHS = 'arm64', 'x86_64'
VIEWER = 'Contents/Helpers/AgendaViewer.app'
EXEC = 'Contents/MacOS/AgendaViewer'
ID = 'local.synthetics.deskhand4.viewer'
UNSIGNED = 'fa56aa9c5e1b6cb46ec550ef1b83b41a2eab5d0a2d15528d64390c498bc833d5'
DEFAULT = 'Developer ID Application: Yang Lu (99DTFK53X4)'
sys.path.insert(0, str(HERE))
import check_dr as dr


def require(condition, reason):
    if not condition:
        raise SystemExit(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def run(*args, env=None):
    # Never relay tool diagnostics (especially notarytool), even on failure.
    p = subprocess.run(args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, check=False)
    require(p.returncode == 0, f'{Path(args[0]).name} failed ({p.returncode})')
    return p.stdout


def git(*args):
    return run('/usr/bin/git', '--no-replace-objects', '--no-optional-locks',
               '-c', 'core.fsmonitor=false', *args)


def frozen(sums, digest):
    manifest = sums.read_bytes()
    require(sha(manifest) == digest, 'SUMS digest mismatch')
    pin = sums.with_name('pin').read_bytes()
    require(manifest.splitlines().count(sha(pin).encode() + b'  pin') == 1,
            'review pin absent or changed')
    require((ROOT / '.git').is_dir() and
            git('rev-parse', '--show-toplevel').rstrip() == bytes(ROOT), 'wrong repository')
    require(not git('status', '--porcelain=v1', '--untracked-files=all',
                    '--ignore-submodules=none'), 'dirty source tree')
    require(git('rev-parse', 'HEAD', 'HEAD^{tree}') == pin, 'unreviewed HEAD')
    commit = pin.splitlines()[0].decode()

    def blob(name):
        return git('cat-file', 'blob', f'{commit}:helpers/deskhand4/{name}')

    for name in ('release.py', 'check_dr.py'):
        require(blob(name) == (HERE / name).read_bytes(), 'unexpected release tooling')
    return (commit, pin.splitlines()[1].decode(), blob('Info.plist'), blob('Deskhand.swift'),
            blob('Viewer.plist'), blob('AgendaViewer.swift'))


def private(path, *, shared_root=False):
    require(path.is_absolute() and path.is_dir(), 'expected absolute private directory')
    info = path.lstat()
    require(path.is_absolute() and path.resolve(strict=True) == path and
            stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and
            (not (info.st_mode & 0o022) if shared_root else stat.S_IMODE(info.st_mode) == 0o700),
            'expected canonical private directory')


def publish(app, dest, replace):
    # Darwin RENAME_SWAP preserves previous bundle; RENAME_EXCL for first release.
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    rename.argtypes = ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint
    rename.restype = ctypes.c_int
    if rename(bytes(app), bytes(dest), 2 if replace else 4):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def verify_viewer(app, identity, digest):
    child = app / VIEWER
    binary = child / EXEC
    require(binary.is_file() and sha(binary.read_bytes()) == digest, 'viewer changed')
    rule = ' and '.join([f'identifier "{ID}"', 'anchor apple generic', dr.ISSUER, dr.LEAF,
                         f'certificate leaf[subject.OU] = "{identity[-11:-1]}"',
                         f'certificate leaf[subject.CN] = "{identity}"'])
    run(dr.CODESIGN, '--verify', '--strict', '-R', '=' + rule, child)


def compile(stage, out, source, *extra):
    """One program for both kinds of Mac. Without -target, swiftc takes the macOS of the Mac that builds."""
    parts = []
    for arch in ARCHS:
        parts.append(stage / f'{out.name}-{arch}')
        run('/usr/bin/xcrun', 'swiftc', '-O', '-swift-version', '5', '-target', f'{arch}-apple-macos{MACOS}', *extra,
            '-o', parts[-1], source, '-module-cache-path', stage / 'modules', env=dict(os.environ, TMPDIR=str(stage)))
    run('/usr/bin/xcrun', 'lipo', '-create', *parts, '-output', out)


def readable(app):
    """Every account of the Mac may start it, not only the one that unpacks it. Signatures don't cover modes."""
    for path in (app, *app.rglob('*')):
        program = path.is_dir() or path.parent.name == 'MacOS'
        path.chmod(0o755 if program else 0o644)


def build(stage, identity, profile, saved, plist, swift, viewer_info, viewer_src):
    app = stage / NAME
    binary = app / 'Contents/MacOS/Deskhand'
    binary.parent.mkdir(parents=True)
    (app / 'Contents/Info.plist').write_bytes(plist)
    source = stage / 'Deskhand.swift'
    source.write_bytes(swift)
    compile(stage, binary, source, '-framework', 'AppKit', '-framework', 'ApplicationServices', '-framework', 'CoreGraphics')
    child = app / VIEWER
    executable = child / EXEC
    executable.parent.mkdir(parents=True)
    (child / 'Contents/Info.plist').write_bytes(viewer_info)
    viewer = stage / 'AgendaViewer.swift'
    viewer.write_bytes(viewer_src)
    compile(stage, executable, viewer, '-Xlinker', '-no_adhoc_codesign')
    require(sha(executable.read_bytes()) == UNSIGNED, 'unsigned viewer mismatch')
    run(dr.CODESIGN, '--force', '--options', 'runtime', '--timestamp', '--sign', identity,
        '--identifier', ID, child)
    digest = sha(executable.read_bytes())
    verify_viewer(app, identity, digest)
    run(dr.CODESIGN, '--force', '--options', 'runtime', '--timestamp', '--sign', identity,
        '--identifier', 'local.synthetics.deskhand4', app)
    team = identity[-11:-1]
    dr.check(team, str(app), str(saved), identity=identity)
    archive = stage / 'Deskhand.zip'
    run('/usr/bin/ditto', '-c', '-k', '--keepParent', app, archive)
    result = run('/usr/bin/xcrun', 'notarytool', 'submit', archive, '--keychain-profile',
                 profile, '--wait', '--output-format', 'json')
    require(json.loads(result).get('status') == 'Accepted', 'notary result not Accepted')
    run('/usr/bin/xcrun', 'stapler', 'staple', app)
    run('/usr/bin/xcrun', 'stapler', 'validate', app)
    readable(app)
    dr.check(team, str(app), str(saved), identity=identity)
    verify_viewer(app, identity, digest)
    report = json.loads(run(binary, '--selftest'))
    require(report.get('selftest') == 'ok' and report.get('exit') == 0, 'selftest failed')
    return app, sha(binary.read_bytes()), digest


def pack(stage, app):
    """The file for other people: the finished app with its ticket. What comes out of it must be what went in."""
    archive, out = stage / 'Deskhand-4.zip', stage / 'unpacked'
    run('/usr/bin/ditto', '-c', '-k', '--keepParent', app, archive)
    run('/usr/bin/ditto', '-x', '-k', archive, out)
    require(os.listdir(out) == [NAME] and bundle(out / NAME) == bundle(app), 'archive differs from the app')
    run(dr.CODESIGN, '--verify', '--strict', '--deep', out / NAME)
    return archive


def bundle(app):
    # Same digest definition as the diag6 placement tool.
    layout = {
        '': {'Contents'},
        'Contents': {'MacOS', 'Info.plist', '_CodeSignature'},
        'Contents/MacOS': {'Deskhand'},
        'Contents/_CodeSignature': {'CodeResources'},
    }
    if os.path.lexists(app / 'Contents/Helpers'):
        layout['Contents'].add('Helpers')
        layout['Contents/Helpers'] = {'AgendaViewer.app'}
        layout[VIEWER] = {'Contents'}
        layout[VIEWER + '/Contents'] = {'MacOS', 'Info.plist', '_CodeSignature'}
        layout[VIEWER + '/Contents/MacOS'] = {'AgendaViewer'}
        layout[VIEWER + '/Contents/_CodeSignature'] = {'CodeResources'}
    h = hashlib.sha256()

    def visit(name):
        path = app / name
        info = path.lstat()
        h.update(name.encode() + b'\0' + str(info.st_mode).encode() + b'\0')
        if name in layout:
            require(stat.S_ISDIR(info.st_mode), 'unexpected bundle directory')
            # Permit a regular stapled ticket, never an arbitrary extra file.
            if name == 'Contents' and os.path.lexists(path / 'CodeResources'):
                layout[name].add('CodeResources')
            require(set(os.listdir(path)) == layout[name],
                    'unexpected bundle layout')
            for entry in sorted(layout[name]):
                visit(str(Path(name) / entry))
        else:
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'unexpected file')
            h.update(hashlib.sha256(path.read_bytes()).digest())
    visit('')
    return h.hexdigest()


def safe_log(info):
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and
            info.st_uid == os.getuid() and not info.st_mode & 0o077, 'unsafe log')


def previous(dest, history, rule):
    if not os.path.lexists(history):
        require(not os.path.lexists(dest), 'not a previous team release')
        return False
    safe_log(history.lstat())
    raw = history.read_bytes()
    require(raw.endswith(b'\n') and dest.is_dir(), 'previous release missing')
    last = json.loads(raw.splitlines()[-1])
    require(isinstance(last, dict) and
            set(last) - {'viewer', 'archive', 'archive_sha'} == {'time', 'commit', 'tree', 'sums', 'binary', 'bundle',
                          'dr', 'signer', 'notarized', 'previous'} and
            all(re.fullmatch('[0-9a-f]{40}', last[k]) for k in ('commit', 'tree')) and
            re.fullmatch('[0-9a-f]{64}', last['sums']) and
            re.fullmatch(dr.NAME, last['signer']), 'invalid previous release log')
    require(last['notarized'] == 'yes' and last['dr'] == rule and
            last['bundle'] == bundle(dest) and
            last['binary'] == sha((dest / 'Contents/MacOS/Deskhand').read_bytes()),
            'previous release mismatch')
    if os.path.lexists(dest / 'Contents/Helpers'):
        require(last.get('viewer') == sha((dest / VIEWER / EXEC).read_bytes()),
                'previous viewer mismatch')
    else:
        require('viewer' not in last, 'previous viewer missing')
    return True


def release(sums, digest, saved, dr_digest, dry=False):
    # Configuration can confirm the reviewed location, never redirect it.
    require(os.environ.get('DESKHAND_ROOT', MANAGEMENT) == MANAGEMENT,
            'unapproved destination')
    identity = os.environ.get('DESKHAND_SIGNER', DEFAULT)
    require(re.fullmatch(dr.NAME, identity) and identity.isprintable(), 'invalid or missing signer')
    profile = os.environ.get('NOTARY_PROFILE', '')
    require(profile.strip() and profile.isprintable() and not profile.startswith('-'),
            'set NOTARY_PROFILE to an existing notarytool Keychain profile name')
    commit, tree, plist, swift, info, src = frozen(sums, digest)
    root = Path(MANAGEMENT)
    out = root / 'screen-guard/deskhand4'     # not the installed place: /Applications gets a copy, as on any other Mac
    private(root, shared_root=True)
    for folder in (out.parent, out):
        private(folder)
    require(saved.is_absolute() and saved.resolve(strict=True) == saved and saved.is_file()
            and out not in saved.parents and sha(saved.read_bytes()) == dr_digest,
            'expected original external first.dr and SHA256')
    team = identity[-11:-1]
    rule = saved.read_text().removesuffix('\n')
    dr.validate(rule, team)
    lock = out / 'in-progress'
    dest = out / NAME
    history = out / 'release.log'
    require(not os.path.lexists(lock), 'release pending; manual review required')
    replace = previous(dest, history, rule)
    if dry:
        print(f'DRY ONLY commit={commit} tree={tree} SUMS={digest} replace={replace} dest={dest}')
        return
    lock.touch(mode=0o600, exist_ok=False)
    require(previous(dest, history, rule) == replace, 'previous release changed')
    if replace:
        dr.check(team, str(dest), str(saved))
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(history, flags, 0o600), 'ab', buffering=0) as log:
        safe_log(os.fstat(log.fileno()))
        stage = Path(tempfile.mkdtemp(dir=out, prefix='.stage-'))
        print(f'commit={commit} SUMS={digest} stage={stage}', flush=True)
        app, binary, viewer = build(stage, identity, profile, saved, plist, swift, info, src)
        require(frozen(sums, digest)[0] == commit and sha(saved.read_bytes()) == dr_digest,
                'inputs changed')
        digest_app = bundle(app)
        archive = pack(stage, app)
        if replace:
            require(previous(dest, history, rule), 'previous release changed')
        publish(app, dest, replace)
        require(bundle(dest) == digest_app, 'published bundle changed')
        require(sha((dest / 'Contents/MacOS/Deskhand').read_bytes()) == binary,
                'published binary changed')
        dr.check(team, str(dest), str(saved), identity=identity)
        verify_viewer(dest, identity, viewer)
        now = datetime.now(timezone.utc).isoformat()
        record = dict(time=now, commit=commit, tree=tree, sums=digest, binary=binary,
                      bundle=digest_app, viewer=viewer, dr=rule, signer=identity, notarized='yes',
                      archive=str(archive), archive_sha=sha(archive.read_bytes()),
                      previous=str(app) if replace else None)
        line = (json.dumps(record, sort_keys=True) + '\n').encode()
        require(log.write(line) == len(line), 'short release log write')
        os.fsync(log.fileno())
    lock.unlink()
    print(line.decode(), end='')


if __name__ == '__main__':
    dry = sys.argv[1:2] == ['--dry-run']
    if dry:
        del sys.argv[1]
    require(len(sys.argv) == 5, 'usage: release.py [--dry-run] SHA256SUMS SUMS_SHA FIRST_DR DR_SHA')
    os.umask(0o077)
    os.environ['PATH'] = '/usr/bin:/bin:/usr/sbin:/sbin'
    try:
        release(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), sys.argv[4], dry)
    except Exception as exc:
        sys.exit(f'{type(exc).__name__}: STOP; inspect stage, installed app and log manually')
