"""Bounded shell policy check: fake local Store, no live employee/credentials."""
from pathlib import Path
from synthetics.store import Store
import json
import os
import subprocess
import tempfile


def profile(ws, grants):
    def sub(path):
        assert str(path).isascii() and str(path).startswith('/private/tmp/vesper-box-')
        return '(subpath %s)' % json.dumps(str(path))
    rules = ['(version 1)', '(deny default)', '(import "system.sb")',
             '(allow process-fork)', '(allow process-exec (subpath "/bin"))',
             '(allow file-read* (literal "/private/var/select/sh") (subpath "/bin"))',
             '(allow file-read* file-write* %s)' % sub(ws)]
    for grant in grants:
        rights = {'read':'file-read*', 'write':'file-read* file-write*'}[grant['mode']]
        rules.append('(allow %s %s)' % (rights, sub(grant['path'])))
    return '\n'.join(rules)

if __name__ != "__main__" or not __debug__:
    raise RuntimeError("Run manually without -O")

with tempfile.TemporaryDirectory(dir='/private/tmp',prefix='vesper-box-') as tmp:
    root = Path(tmp)
    home = root/'employee'
    ws = home/'workspace'
    ws.mkdir(parents=True)
    store = Store(home)
    store.initialize('Synthetic', 'fixture')
    other = root/'other'
    ro = root/'read "quoted"'
    rw = root/'write space'
    for d in [ws, home, other, ro, rw]:
        d.mkdir(exist_ok=True)
        (d/'fixture').write_text('synthetic\n')
    store.access_grant(ro,'read','fixture','fixture')
    grant = store.access_grant(rw,'write','fixture','fixture')
    for name, target in [('outside',other), ('readonly',ro), ('grant',rw)]:
        (ws/name).symlink_to(target)
    for active in [True,False]:
        if not active:
            store.access_revoke(grant['id'], 'fixture')
        policy = profile(ws, store.access_list())
        count = 0
        for d, r, w in [(ws,1,1),(ro,1,0),(rw,active,active),(other,0,0),(home,0,0),
                         (ws/'outside',0,0),(ws/'readonly',1,0),(ws/'grant',active,active),
                         (ws/'..',0,0)]:
            for cmd, allowed in [('read x < "$1/fixture" && test "$x" = synthetic',r),
                                 ('echo ok > "$1/output"',w)]:
                result = subprocess.run(['/usr/bin/sandbox-exec','-p',policy,'/bin/sh','-c',
                    '/bin/sh -c "$1" child "$2"', 'parent',cmd,str(d)],
                    env=dict(PATH='/bin',HOME=str(ws),TMPDIR=str(ws)),cwd=ws,
                    stdin=subprocess.DEVNULL,capture_output=True,timeout=5)
                assert (result.returncode==0)==allowed and (not result.stderr if allowed else
                    b'Operation not permitted' in result.stderr and result.returncode>0), (d,cmd,result)
                assert (d/'output').exists()==bool(w and cmd.startswith('echo'))
                if (d/'output').exists():
                    assert (d/'output').read_text()=='ok\n'
                    (d/'output').unlink()
                count += 1
        print('active' if active else 'revoked',count,'PASS')
    # A file already linked into an allowed directory shares its inode.
    os.link(other/'fixture', ws/'alias')
    result = subprocess.run(
        ['/usr/bin/sandbox-exec', '-p', policy, '/bin/sh', '-c',
         'read x < alias && test "$x" = synthetic && echo changed >> alias'],
        env=dict(PATH='/bin', HOME=str(ws), TMPDIR=str(ws)), cwd=ws,
        stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    print('hard link shared mutation:', (other/'fixture').read_text() != 'synthetic\n')
    store.close()
print('END')
