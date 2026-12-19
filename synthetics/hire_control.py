"""Owner-side launchd operations. The relay must already be installed and running."""
from __future__ import annotations

import hashlib
import os
import plistlib
import re
import subprocess
import time

from . import authority, hire_setup, hire_worker, install
from .hire_profiles import _check
from .store import Store, read_credential_file


class Control:
    job = staticmethod(install._owner_job)

    def __init__(self):
        self.domain = "gui/%d" % os.getuid()

    def _call(self, *args):
        return subprocess.check_output(["/bin/launchctl", *args], timeout=20, text=True,
                                       stderr=subprocess.DEVNULL)

    def pid(self, path):
        out = self._call("print", self.domain + "/" + path.stem)
        _check(re.findall(r"^\t?path = (.+)$", out, re.M) == [str(path)], "ownership")
        ids = re.findall(r"^\t?pid = (.+)$", out, re.M)
        states = re.findall(r"^\t?state = (.+)$", out, re.M)
        if ids:
            _check(states == ["running"], "ownership")
            _check(len(ids) == 1 and re.fullmatch("[1-9][0-9]*", ids[0]), "ownership")
            return int(ids[0])
        _check(states in (["not running"], ["exited"], ["waiting"]), "ownership")
        return None

    def restart(self, label):
        self._call("kickstart", "-k", self.domain + "/" + label)

    def bootstrap(self, path):
        self._call("bootstrap", self.domain, str(path))

    def bootout(self, label):
        self._call("bootout", self.domain + "/" + label)


def start(plan, stage, manager, agents, routes, key, digest, relay, pin, undo, ctl):
    _check(authority.SESSION_ENV not in os.environ and authority.HOME_ENV not in os.environ, "session")
    stage("relay")
    _check(agents.resolve() == agents and relay.parent == agents and relay.suffix == ".plist", "relay")

    def inspect():
        _check(relay.resolve() == relay and relay.is_file() and key.resolve() == key
               and key.is_file() and Store.credential_hash(read_credential_file(key)) == digest, "relay")
        raw = relay.read_bytes()
        _check(hashlib.sha256(raw).hexdigest() == pin, "relay")
        job = plistlib.loads(raw)
        args = job["ProgramArguments"]
        _check(job["Label"] == relay.stem and args[1:5] == ["-u", "-m", "fieldpost", "relay"]
               and args.count("-m") == args.count("--config") == 1
               and args[args.index("--config")+1] == str(routes), "relay")
        return ctl.pid(relay)

    old = inspect()
    _check(old, "relay")
    stage("config")
    undo = undo / plan["employee"]
    undo.mkdir(mode=0o700)
    pending = hire_setup.prepare(plan, manager, agents, routes, key, digest, undo)
    stage("doctor")
    hire_worker.doctor(pending, candidate=True)
    stage("routes")
    _check(inspect() == old, "relay")
    pending.publish()
    stage("relay")
    pending.verify()
    _check(inspect() == old, "relay")
    ctl.restart(relay.stem)
    for _ in range(20):
        time.sleep(.5)
        new = inspect()
        if new and new != old:
            break
    _check(new and new != old, "relay")

    def stable():
        _check(inspect() == new, "relay")

    time.sleep(1)
    stable()
    return hire_worker.launch(pending, ctl, stable, stage)
