"""Owner-pinned installed policy. No environment or command line overrides."""
import hashlib
import json
import os
import secrets
import tempfile
from pathlib import Path
import re

from . import steward_boot as boot, steward_live as live, steward_review as review
from .steward_boot import require


def layout(root, pins, data):
    """Parse only canonical JSON. Leave home availability checks to live._policy:
    an unavailable employee must not prevent the owner from stopping START.
    """
    pins = pins.copy()
    require(set(pins) == {"archive", "config", "release", "runtime", "executable"})
    require(pins["archive"] == str(root / ".synthetics-steward" / "release.zip"))
    require(0 < len(data) <= 65536 and hashlib.sha256(data).hexdigest() == pins["config"])
    cfg = json.loads(data.decode("ascii"))
    require(isinstance(cfg, dict) and review._json(cfg).encode("ascii") == data)
    require(set(cfg) == (set(pins) - {"config"}) | {"v", "generation", "manager", "homes", "scope"})
    require(type(cfg["v"]) is int and cfg["v"] == 1)
    require(all(cfg[k] == v for k, v in pins.items() if k != "config"))
    generation = cfg["generation"]
    require(isinstance(generation, str) and re.fullmatch("[a-f0-9]{32}", generation))
    require(isinstance(cfg["homes"], dict))
    homes = {}
    for person, name in cfg["homes"].items():
        require(re.fullmatch(review._EMPLOYEE, person))
        require(isinstance(name, str) and name.isprintable() and name.startswith("/")
                and not name.startswith("//") and ".." not in Path(name).parts
                and str(Path(name)) == name)
        homes[person] = Path(name)
    require(len(set(homes.values())) == len(homes))
    manager, scope = cfg["manager"], cfg["scope"]
    require(isinstance(manager, str) and manager in homes)
    require(isinstance(scope, list) and 2 <= len(scope) <= 16
            and all(isinstance(i, str) and i in homes for i in scope)
            and len(set(scope)) == len(scope))

    def verify_release():
        require(boot.installed(pins) == data)
        return pins["release"]

    return live.Install(homes[manager], homes, scope, generation, verify_release, pins["config"])


def prepare(root, source, data):
    """Derive final pins without touching disk. Never accept a supplied generation."""
    require(set(source) == {"archive", "config", "release", "runtime", "executable", "policy"})
    require(source["policy"].encode("ascii") == data
            and hashlib.sha256(data).hexdigest() == source["config"])
    cfg = json.loads(data.decode("ascii"))
    require(isinstance(cfg, dict) and set(cfg) == {"v", "manager", "homes", "scope"}
            and review._json(cfg).encode("ascii") == data)
    pins = {key: source[key] for key in ("release", "runtime", "executable")}
    pins["archive"] = str(root / ".synthetics-steward" / "release.zip")
    cfg.update(pins, generation=secrets.token_hex(16))
    final = review._json(cfg).encode("ascii")
    pins["config"] = hashlib.sha256(final).hexdigest()
    return pins, final, layout(root, pins, final)


def publish(path, data, mode, *, previous=None):
    """Private install directory only. Caller serializes rotations."""
    boot.private(path.parent)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        if previous is None:
            os.link(tmp, path)
        else:
            boot.read_pin(path, previous, 16 << 20, mode)
            os.replace(tmp, path)
            tmp = None
    finally:
        if tmp is not None:
            os.unlink(tmp)
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    boot.read_pin(path, hashlib.sha256(data).hexdigest(), len(data), mode)


_USAGE = """steward-live (exact arguments, in order):
  submit ARTIFACT SHA256 --all-contributors-listed --consent-to-automated-notices
  show ID
  approve ID REVIEW_DIGEST --reviewed-provenance-and-effects
  revoke ID REVIEW_DIGEST
  queue ID REVIEW_DIGEST
Owner:
  status
  stop
  reconcile ID REVIEW_DIGEST --inspected-target-and-audit
Notices go from the submitter's home to the submitter and manager.
Stop blocks new starts; it does not cancel an in-flight action."""


def command(installed, argv):
    """Explicit allowlist: internal ledger verbs aren't installed commands."""
    action, rest = (argv[0], argv[1:]) if argv else (None, [])
    if action == "status" and not rest:
        return live.status(installed)
    if action == "stop" and not rest:
        return live.decide(installed, "stop")
    if action == "show" and len(rest) == 1:
        return live.decide(installed, "show", id=rest[0])
    if len(rest) >= 2:
        first, second, *flags = rest
        if action == "submit" and flags == ["--all-contributors-listed",
                                            "--consent-to-automated-notices"]:
            return live.decide(installed, "submit", artifact=first, digest=second,
                               listed=True, consent=True)
        request = dict(id=first, review_digest=second)
        if action in ("queue", "revoke") and not flags:
            return live.decide(installed, action, **request)
        if action == "approve" and flags == ["--reviewed-provenance-and-effects"]:
            return live.decide(installed, "approve", reviewed=True, **request)
        if action == "reconcile" and flags == ["--inspected-target-and-audit"]:
            return live.decide(installed, "reconcile", checked=True, **request)
    return dict(error="usage", usage=_USAGE, audited=False)


def entry(mode, pins, data):
    """Called after isolated bootstrap verification. Never print raw exceptions."""
    import sys

    try:
        installed = layout(live._root(), pins, data)
        if mode == "service":
            from . import steward_service
            return int("error" in steward_service.tick(installed))
        require(mode == "command")
        result = command(installed, sys.argv[1:])
    except Exception:
        result = dict(error="command_unconfirmed", recovery="Inspect installed status before retrying.")
    if result.get("error") == "usage":
        print(_USAGE, file=sys.stderr)
    else:
        print(review._json(result))
    return 1 if "error" in result else 0
