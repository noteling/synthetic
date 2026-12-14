"""Owner-pinned installed policy. No environment or command line overrides."""
import hashlib
import json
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
