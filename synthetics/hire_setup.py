"""Owner-only staging. All installation paths and the key digest come from the operator.

Requires exclusive relay maintenance; compare before replace is not a file lock.
On failure keep the undo bundle for operator reconciliation; never replay a hire.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import authority, brainconfig, hire_profiles, roster, runtime
from .hire_profiles import _check
from .store import Store


def _save(path, raw):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())


def _encode(data):
    return (json.dumps(data, indent=2) + "\n").encode()


def _config(plan, home):
    cfg = home / "brain-codex.json"
    brain = dict(version=1, executor=dict(adapter="codex-cli", executable=plan["executable"],
                                         sandbox="host-account"), connection=dict(protocol="chatgpt-login"))
    files = {cfg.name: _encode(brain)}
    _save(cfg, files[cfg.name])
    expected = runtime.validate(dict(brain="configured", claude="", model="", budget=100,
                                     timeout=1800, poll=2, retry=60, daily_limit=0,
                                     limit_notify=plan["manager"], limit_allow=[], brain_config=str(cfg),
                                     brain_config_sha256=brainconfig.load(cfg).fingerprint,
                                     context_budget={"mode": "enforce"}))
    for name in (runtime.CONFIG_FILE, runtime.LAST_GOOD_FILE):
        files[name] = _encode(dict(expected, version=runtime.SCHEMA))
        _save(home / name, files[name])
    return files, expected


def _recheck(manager, agents, plan, staged=None):
    now = hire_profiles.preflight(manager, plan["employee"], plan["manifest_sha256"],
                                  agents=agents, staged=staged)
    _check(now == plan, "request")


@dataclass
class Pending:
    manager: Path
    agents: Path
    plan: dict
    staged: tuple
    expected: dict
    routes: Path
    candidate: Path
    before: bytes
    after: bytes
    prior: dict
    actor: str

    def extended(self, channel):
        return sorted(set(channel["routes"]) | {self.plan["employee"], Path(self.plan["home"]).name})

    def publish(self):
        _recheck(self.manager, self.agents, self.plan, self.staged)
        _check(self.routes.read_bytes() == self.before and self.candidate.read_bytes() == self.after, "routes")
        for path, (uid, channels, c) in self.prior.items():
            _check(authority.home_identity(path) == uid, "routes")
            with Store(path) as s:
                s.channel_register("fieldpost", c["key_sha256"], c["source_prefixes"], self.actor,
                                   self.extended(c), expected_channels=channels)
        with tempfile.NamedTemporaryFile(dir=self.routes.parent, delete=False) as f:
            f.write(self.after)
            f.flush()
            os.fsync(f.fileno())
        try:
            _check(self.routes.resolve() == self.routes and self.routes.read_bytes() == self.before, "routes")
            os.replace(f.name, self.routes)
        finally:
            Path(f.name).unlink(missing_ok=True)

    def verify(self):
        _recheck(self.manager, self.agents, self.plan, self.staged)
        self.verify_routes()

    def verify_routes(self):
        _check(self.routes.resolve() == self.routes and self.routes.read_bytes() == self.after, "routes")
        for path, (uid, _, c) in self.prior.items():
            _check(authority.home_identity(path) == uid, "routes")
            with Store(path) as s:
                now = next(r for r in s.channel_list() if r["id"] == "fieldpost")
                _check(now["routes"] == self.extended(c) and now["key_sha256"] == c["key_sha256"]
                       and now["source_prefixes"] == c["source_prefixes"], "routes")


def prepare(plan, manager, agents, routes, key_path, key_hash, undo):
    _recheck(manager, agents, plan)
    home, employee = Path(plan["home"]), plan["employee"]
    state = roster.company_state_for_home(manager)
    _check(routes.resolve() == routes and routes.is_file(), "routes")
    before = routes.read_bytes()
    data = json.loads(before, object_pairs_hook=hire_profiles._unique)
    edges, aliases = data["routes"], data["aliases"]
    _check(Path(data["credential_file"]).expanduser() == key_path and
           not set(aliases).intersection((home.name, employee)) and employee not in aliases.values()
           and roster.resolve(state, home.name)["id"] in (None, employee), "routes")
    locations = {}
    for edge in edges:
        for side in ("sender", "recipient"):
            uid, path = edge[side + "_id"], edge[side + "_home"]
            _check(uid != employee and path != str(home) and locations.setdefault(uid, path) == path, "routes")

    addresses = set(plan["peers"])
    prior = {}
    for uid in plan["peers"]:
        _check(uid in locations and aliases.get(uid, uid) == uid, "routes")
        path = Path(locations[uid])
        _check(path.parent == manager.parent and path.resolve() == path and
               authority.home_identity(path) == uid, "routes")
        with Store(path) as s:
            channels = s.channel_list()
        _check(not any(set(c["routes"]) & {home.name, employee} for c in channels), "routes")
        c = next((c for c in channels if c["id"] == "fieldpost"), None)
        _check(c and c["key_sha256"] == key_hash and "fieldpost" in c["source_prefixes"], "routes")
        prior[path] = (uid, channels, c)
        for alias, owner in aliases.items():
            if owner == uid:
                _check(alias.strip() == alias and roster.resolve(state, alias)["id"] in (None, uid), "routes")
                addresses.add(alias)
        for a, b, src, dst in ((uid, employee, path, home), (employee, uid, home, path)):
            edges.append(dict(sender_id=a, recipient_id=b, sender_home=str(src), recipient_home=str(dst)))

    aliases[home.name] = employee
    after = _encode(data)
    candidate = undo / "routes.after"
    _save(undo / "routes.before", before)
    _save(candidate, after)
    _save(undo / "peers.json", _encode({str(p): c for p, (_, _, c) in prior.items()}))
    _recheck(manager, agents, plan)
    files, expected = _config(plan, home)
    actor = "hire-runner"
    with Store(home) as s:
        channel = s.channel_register("fieldpost", key_hash, ["fieldpost"], actor, addresses, expected_channels=[])
    return Pending(manager, agents, plan, (files, [channel]), expected, routes, candidate,
                   before, after, prior, actor)
