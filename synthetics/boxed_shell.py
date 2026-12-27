"""macOS shell policy. Not a sandbox for the executor or its other tools."""
from contextlib import closing
import json
import os
import select
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path


class RootRejected(ValueError):
    def __init__(self, path, reason):
        super().__init__("Box refuses a directory root.")
        self.path = str(path)
        self.reason = reason


def _root(path):
    path = Path(path)
    if not path.is_absolute() or not str(path).isascii() or not str(path).isprintable():
        raise RootRejected(path, "requires an absolute printable ASCII path")
    try:
        exists = path.is_dir()
        canonical = exists and path.resolve() == path
    except (OSError, RuntimeError) as error:
        raise RootRejected(path, "cannot verify directory") from error
    if not exists:
        raise RootRejected(path, "requires an accessible existing directory")
    if not canonical:
        raise RootRejected(path, "requires a canonical path without symlinks")
    return path


def _overlap(a, b):
    # Conservatively reject case aliases even on a case-sensitive volume.
    a, b = Path(str(a).lower()), Path(str(b).lower())
    return a == b or a in b.parents or b in a.parents


def checked_roots(home, workspace, grants):
    roots = {_root(workspace): 'write'}
    user = Path.home().resolve()
    protected = ('Library', '.ssh', '.config', '.claude', '.codex', '.aws',
                 '.gnupg', '.kube', '.docker', '.azure')
    for grant in grants:
        path = Path(grant['path'])
        mode = grant['mode']
        if mode not in ('read', 'write'):
            raise RootRejected(path, "invalid mode")
        if len(path.parts) < 4:
            raise RootRejected(path, "too broad")
        if _overlap(path, home):
            raise RootRejected(path, "overlaps employee home")
        for name in protected:
            if _overlap(path, user / name):
                raise RootRejected(path, "overlaps ~/" + name)
        if any(_overlap(path, p) and mode != m for p, m in roots.items()):
            raise RootRejected(path, "conflicts with another directory's access mode")
        roots[_root(path)] = mode
    return roots


def profile(store):
    """Generate anew for each invocation; revocation affects subsequent launches."""
    roots = checked_roots(store.home, store.workspace, store.access_list())
    bins = ('sh bash dash cat chmod cp date echo expr ln ls mkdir mv pwd rm rmdir '
            'sleep test').split()
    programs = '(literal ' + ' '.join(json.dumps('/bin/' + name) for name in bins) + ')'
    rules = ['(version 1)', '(deny default)', '(import "dyld-support.sb")',
             '(allow process-fork)', '(allow process-exec file-read* %s)' % programs,
             '(allow file-read* (literal "/private/var/select/sh") (subpath "/usr/lib"))',
             '(allow file-read* file-write-data (literal "/dev/null"))',
             '(deny network*)']
    for path, mode in roots.items():
        rights = 'file-read* file-write*' if mode == 'write' else 'file-read*'
        rules.append('(allow %s (subpath %s))' % (rights, json.dumps(str(path))))
    return '\n'.join(rules)


def _collect(proc, timeout, limit):
    deadline = time.monotonic() + timeout
    out, err = bytearray(), bytearray()
    with selectors.DefaultSelector() as streams:
        streams.register(proc.stdout, selectors.EVENT_READ, out)
        streams.register(proc.stderr, selectors.EVENT_READ, err)
        while streams.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise ValueError('Boxed shell timeout')
            for key, _ in streams.select(left):
                chunk = os.read(key.fd, min(limit + 1, 8192))
                if not chunk:
                    streams.unregister(key.fileobj)
                    continue
                limit -= len(chunk)
                if limit < 0:
                    raise ValueError('Boxed shell output limit exceeded')
                key.data.extend(chunk)
    # EOF can precede exit (redirected output). Observe exit without
    # reaping so the PID cannot be recycled before group cleanup.
    event = select.kevent(proc.pid, filter=select.KQ_FILTER_PROC,
                          flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                          fflags=select.KQ_NOTE_EXIT)
    with closing(select.kqueue()) as queue:
        try:
            if not queue.control([event], 1, max(0, deadline - time.monotonic())):
                raise ValueError('Boxed shell timeout')
        except ProcessLookupError:
            pass  # Already exited before registration.
    return bytes(out), bytes(err)


# macOS sh's logical cd checks metadata for every ancestor, including
# directories deliberately outside the profile. Check the destination
# instead and use physical cd. This is convenience, not enforcement:
# child shells and "command cd" still rely on sandbox-exec for file access.
_CD = r"""
cd() {
    case ${1-} in -P|--) shift ;; esac
    if [ "$#" -eq 0 ]; then set -- "$HOME"; fi
    if [ "$#" -eq 1 ] && [ "$1" = - ]; then set -- "${OLDPWD-}"; fi
    if [ "$#" -ne 1 ] || [ ! -d "$1" ] || [ "$1" -ef / ]; then
        echo 'cd: expected one accessible directory' >&2
        return 1
    fi
    CDPATH= command cd -P -- "$1"
}
"""


def run(store, command, *args, timeout=5, limit=65536):
    if sys.platform != 'darwin':
        raise ValueError("Boxed shell requires macOS")
    ws = str(store.workspace)
    argv = ['/usr/bin/sandbox-exec', '-p', profile(store),
            '/bin/sh', '-c', _CD + command, 'boxed-shell', *args]
    with subprocess.Popen(argv, env=dict(PATH='/bin', HOME=ws, TMPDIR=ws, LC_ALL='C'),
                          cwd=ws, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as proc:
        try:
            out, err = _collect(proc, timeout, limit)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                # Darwin also reports EPERM for a zombie-only group, and for a
                # few milliseconds before an exiting child can be reaped.
                try:
                    proc.wait(1)
                except subprocess.TimeoutExpired:
                    pass
                if proc.returncode is None:
                    raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def preflight(home, environment, server):
    """Exercise the actual MCP launch and policy without recording a model tool call."""
    from .store import Store
    argv = server['args']
    with Store(home) as store:
        active = store.run_get(argv[argv.index('--run-id') + 1])
        if active['status'] != 'running' or active.get('kind') == 'meeting':
            raise ValueError('No active ordinary run')
        probe = run(store, 'echo ready')
        if probe.returncode or probe.stdout != b'ready\n':
            raise ValueError('Sandbox startup failed')
    request = dict(jsonrpc='2.0', id=1, method='tools/list')
    result = subprocess.run([server['command'], *argv], cwd=home,
                            input=json.dumps(request).encode() + b'\n',
                            env={**environment, **server['env']}, capture_output=True,
                            timeout=10, check=True)
    if not any(t['name'] == 'boxed_shell' for t in json.loads(result.stdout)['result']['tools']):
        raise ValueError('MCP missing boxed_shell')
