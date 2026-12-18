"""Creation-time input, not a permission grant. Never infer authority from free text."""
from contextlib import closing
import json
import sqlite3

from .sqlro import connect_ro

NEEDS = ("screen", "app", "meeting", "developer", "network")


def declared(profile, needs):
    if not isinstance(needs, list) or any(n not in NEEDS for n in needs):
        raise ValueError("needs must be a list drawn from " + ", ".join(NEEDS))
    return sorted(set(needs + (["developer"] if profile == "developer" else [])))


def refusal(identity, store=None):
    needs = identity["non_file_needs"]
    if needs:
        return ("Configured Claude: %s outside file-only scope; owner must select executor.sandbox=full. "
                "Configured executors do not support live meetings." % ", ".join(needs))
    if store is not None:
        from .boxed_shell import RootRejected, checked_roots
        try:
            checked_roots(store.home, store.workspace, store.access_list())
        except RootRejected as e:
            return ("Configured Claude: boxed-shell refused (%s); correct the root or have the owner "
                    "select executor.sandbox=full." % e.reason)
    return None


DEFAULT_NOTICE = "Configured Claude: boxed-shell by default (file-only)."


def notice(identity, store):
    return refusal(identity, store) or DEFAULT_NOTICE


def read_identity(home):
    try:
        with closing(connect_ro(home / "state.sqlite3")) as db:
            row = db.execute("SELECT data FROM identity LIMIT 1").fetchone()
            if row:
                identity = json.loads(row[0])
                if isinstance(identity, dict) and identity.get("id"):
                    return identity
    except (sqlite3.Error, ValueError, TypeError) as e:
        raise ValueError("Cannot verify employee shell default.") from e
    raise ValueError("Missing employee identity for shell default.")


def shell(config, identity):
    """Return (delegate sandbox, default applied). Absent marker means pre-feature."""
    if config.adapter != "claude-cli":
        return config.sandbox, False
    if config.sandbox == "full":
        return None, False
    if "non_file_needs" not in identity:
        return config.sandbox, False
    if identity["non_file_needs"] != []:
        raise ValueError(refusal(identity))
    return "boxed-shell", config.sandbox is None
