"""Storage P4d: carry a host's own company log to the company server (plan r0, rulings d1-d6 of Codex 12-11).

Until this lands, ``remoteproject._check_migrated`` refuses company mode on a host whose ``<root>/company/
memory.sqlite3`` holds entries (ruling b7). The move is three owner steps; no engine command ever holds a database
login (D3, ruling d5):

1. ``synthetics roster company push --out FILE`` (host, owner at the terminal). Re-verifies on this host the sources
   of every root delegation that has no ``verified_on`` (roots written before P4b1), then writes a bundle: one
   header line and the log's entries (the export lines), grants and idempotency keys. Nothing local changes.
2. ``relay company import TENANT FILE --by NAME`` (the owner's relay login). ``import_bundle`` in projectservice
   loads the bundle into the tenant's empty company log in one transaction and writes one ``import`` audit row.
3. ``synthetics roster company push --confirm FILE`` (host, owner, company.json in place in every home on the root:
   storage P4e, else ``homes_not_ready``). Drains the company mirror, checks server head == bundle head == local
   head and mirror fold == bundle fold, then renames the local file to ``memory.sqlite3.pushed-<head>-<utc>`` (kept,
   never deleted). Company mode then loads.

Rollback (docs/authority.md): rename the pushed file back to memory.sqlite3 and remove company.json from every home.
While the pushed file is there, a home without company.json refuses (``roster.refuse_if_pushed``, P4e).

The bundle holds company people and policy data: it is written 0600, never over an existing file and never inside a
git work tree. Bundle header fields (all checked by ``read_bundle``):
  format, host, root, exported_at, head, counts {entries, grants, keys}, fold_sha256, fold_code, body_sha256,
  unverified_roots [{seq, id, verified_on}] (d1: roots with no verified_on, re-verified here at export),
  preset_roots [{seq, id}] (owner_setup roots: carried as history, inert in company mode, never re-verified),
  local_audit {count, last_seq} (d4: the audit rows that stay behind in the renamed file).
Body lines are canonical JSON: {"t": "entry", ...export line} in seq order, {"t": "grant", employee, mode, by, at}
(d3: the original ``by`` travels), {"t": "key", key, payload, ids}.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
from datetime import datetime, timezone
from pathlib import Path

from .projects import ProjectError, _canon

FORMAT = "synthetics-company-bundle/1"
SAFE_TO_DELETE = ("The bundle %s holds company people and policy data and is no longer needed: it is safe to "
                  "delete (rm %s).")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def fold_sha256(entries: list[dict]) -> str:
    """sha256 of the canonical company fold of ``entries`` (the value a server and a mirror must both reach)."""
    from .roster import company_fold
    return hashlib.sha256(_canon(company_fold(entries)).encode("utf-8")).hexdigest()


def _is_preset(body: dict) -> bool:
    from .authority import OWNER_SETUP
    return any(isinstance(s, dict) and s.get("kind") == OWNER_SETUP for s in body.get("sources") or [])


def _in_git_tree(path: Path) -> Path | None:
    for d in [path.parent, *path.parent.parents]:
        if (d / ".git").exists():
            return d
    return None


def _reverify(root_entry: dict, host: str) -> str:
    """d1: re-verify a pre-P4b1 root's sources against the homes on this host that hold the events. Returns the
    verified_on text the server's import row records (the pushing host's assertion). AuthorityError if any fails."""
    from . import authority
    from .store import Store
    homes = []
    for s in root_entry["body"].get("sources") or []:
        home = s.get("home") if isinstance(s, dict) else None
        if not isinstance(home, str) or not (Path(home) / "state.sqlite3").is_file():
            raise authority.AuthorityError(
                "unknown_source", "root %s (seq %d) cites %s in home %r, which is not a home on this host"
                % (root_entry["id"], root_entry["seq"], (s or {}).get("event"), home))
        with Store(Path(home)) as store:
            try:
                got = authority.verify_sources(store, [{"event": s.get("event"), "excerpt": s.get("excerpt")}])
            except authority.AuthorityError as e:  # name the root, as the owner sees it (Codex condition 3)
                raise authority.AuthorityError(
                    e.code, "root %s (seq %d): %s" % (root_entry["id"], root_entry["seq"],
                                                     str(e).split(": ", 1)[-1]), **e.detail) from e
        if got[0]["auth"] != s.get("auth"):
            raise authority.AuthorityError(
                "source_changed", "root %s (seq %d): event %s's auth here differs from the one the root recorded"
                % (root_entry["id"], root_entry["seq"], s.get("event")))
        if str(Path(home).resolve()) not in homes:
            homes.append(str(Path(home).resolve()))
    return "%s:%s" % (host, ",".join(homes))


def export_bundle(root, out, *, host: str | None = None) -> dict:
    """Step 1. Writes the bundle for ``<root>/company/memory.sqlite3`` to ``out`` (0600, new file, outside any git
    work tree). Returns {bundle, bundle_sha256, head, counts, unverified_roots, preset_roots}."""
    from . import roster
    host = host or socket.gethostname()
    out = Path(out).expanduser()
    if not out.is_absolute():
        out = Path.cwd() / out
    git = _in_git_tree(out)
    if git is not None:
        raise ProjectError("bundle_in_git", "the bundle holds company people and policy data; write it outside the "
                           "git work tree %s" % git)
    if out.exists() or out.is_symlink():
        raise ProjectError("bundle_exists", "%s exists; the bundle is never written over a file" % out)
    path = roster.company_path(root)
    if not path.is_file():
        raise ProjectError("nothing_to_push", "this host has no company log (%s)" % path)
    with roster.CompanyStore(path) as cs:
        entries = cs.entries()
        if not entries:
            raise ProjectError("nothing_to_push", "this host's company log %s has no entries" % path)
        lines = []
        for e in entries:
            line = dict(e)
            if e["kind"] == "source":
                line["bytes"] = cs.source_bytes(e["id"]).decode("utf-8")
            lines.append(dict(line, t="entry"))
        grants = [{"t": "grant", "employee": g[0], "mode": g[1], "by": g[2], "at": g[3]} for g in cs.backend.grants()]
        keys = [{"t": "key", "key": k, "payload": p, "ids": i}
                for k, p, i in cs.db.execute("SELECT key, payload, ids FROM keys ORDER BY key")]
        n_audit, last_audit = cs.db.execute("SELECT count(*), max(seq) FROM audit").fetchone()
    unverified, presets = [], []
    for e in entries:
        if e["kind"] != "delegation" or e["body"].get("parent") is not None:
            continue
        if _is_preset(e["body"]):
            presets.append({"seq": e["seq"], "id": e["id"]})
        elif not e["body"].get("verified_on"):
            unverified.append({"seq": e["seq"], "id": e["id"], "verified_on": _reverify(e, host)})
    res = write_bundle(out, lines, grants, keys, host=host, root=str(Path(root).resolve()), unverified=unverified,
                       presets=presets, audit={"count": n_audit, "last_seq": last_audit})
    res["next"] = ("relay company import TENANT %s --by NAME (the owner's relay login), then "
                   "synthetics roster company push --confirm %s" % (out, out))
    return res


def write_bundle(out: Path, lines: list[dict], grants: list[dict], keys: list[dict], *, host: str, root: str,
                 unverified: list, presets: list, audit: dict) -> dict:
    """Write a company bundle to the new file ``out`` (0600): entry lines (``t`` entry), grant and key lines.
    Storage P5b: the relay's `company export` writes the server's log with it too."""
    entries = [{k: v for k, v in x.items() if k != "t"} for x in lines]
    body = "".join(_canon(x) + "\n" for x in lines + grants + keys)
    from .roster import FOLD_CODE
    header = {"t": "header", "format": FORMAT, "host": host, "root": root,
              "exported_at": _now(), "head": entries[-1]["seq"] if entries else 0,
              "counts": {"entries": len(lines), "grants": len(grants), "keys": len(keys)},
              "fold_sha256": fold_sha256(entries), "fold_code": FOLD_CODE,
              "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
              "unverified_roots": unverified, "preset_roots": presets, "local_audit": audit}
    data = (_canon(header) + "\n" + body).encode("utf-8")
    fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        try:
            out.unlink()
        except OSError:
            pass
        raise
    os.chmod(out, 0o600)
    return {"bundle": str(out), "bundle_sha256": hashlib.sha256(data).hexdigest(), "head": header["head"],
            "counts": header["counts"], "fold_sha256": header["fold_sha256"], "unverified_roots": unverified,
            "preset_roots": presets, "local_audit": audit}


def read_bundle(path) -> dict:
    """Parse and check a bundle: header format, body sha, counts, seqs 1..head in order, fold sha. Returns
    {header, entries, grants, keys, sha256}. ProjectError(bad_bundle) on any mismatch."""
    data = Path(path).read_bytes()
    first, sep, body = data.partition(b"\n")
    try:
        header = json.loads(first)
    except ValueError:
        raise ProjectError("bad_bundle", "the first line is not a JSON header")
    if not isinstance(header, dict) or header.get("t") != "header" or header.get("format") != FORMAT:
        raise ProjectError("bad_bundle", "not a %s file" % FORMAT)
    if hashlib.sha256(body).hexdigest() != header.get("body_sha256"):
        raise ProjectError("bad_bundle", "the body does not match the header's body_sha256")
    entries, grants, keys = [], [], []
    for raw in body.decode("utf-8").splitlines():
        if not raw.strip():
            continue
        x = json.loads(raw)
        t = x.pop("t", None)
        {"entry": entries, "grant": grants, "key": keys}.get(t, []).append(x)
        if t not in ("entry", "grant", "key"):
            raise ProjectError("bad_bundle", "unknown line type %r" % t)
    counts = {"entries": len(entries), "grants": len(grants), "keys": len(keys)}
    if counts != header.get("counts"):
        raise ProjectError("bad_bundle", "counts %s differ from the header's %s" % (counts, header.get("counts")))
    if [e["seq"] for e in entries] != list(range(1, len(entries) + 1)) or header.get("head") != len(entries):
        raise ProjectError("bad_bundle", "entries are not seq 1..head in order")
    if fold_sha256(entries) != header.get("fold_sha256"):
        raise ProjectError("bad_bundle", "the entries' fold differs from the header's fold_sha256")
    return {"header": header, "entries": entries, "grants": grants, "keys": keys,
            "sha256": hashlib.sha256(data).hexdigest()}


def homes_not_ready(home, config) -> list[str]:
    """Storage P4e (g1): the company log belongs to the root, company.json to each home. Every other home on the
    root (a folder holding state.sqlite3) needs a company.json naming the same server and tenant before step 3
    renames the shared file; otherwise it would read an empty roster and write a second log. One line per home."""
    from . import authority, remoteproject, roster
    me = Path(home).resolve()
    out = []
    for d in sorted(roster.root_of_home(home).iterdir()):
        if not d.is_dir() or not (d / "state.sqlite3").is_file() or d.resolve() == me:
            continue
        name = "%s (%s)" % (authority.home_identity(d) or d.name, d)
        if not remoteproject.is_company(d):
            out.append("%s: no company.json" % name)
            continue
        try:
            other = remoteproject.load_config(d, check_migrated=False)
        except remoteproject.CompanyConfigError as exc:
            out.append("%s: company.json refused (%s)" % (name, exc))
            continue
        if other.server != config.server:
            out.append("%s: company.json names server %s, this home %s" % (name, other.server, config.server))
        elif other.tenant != config.tenant:
            out.append("%s: company.json names tenant %s, this home %s" % (name, other.tenant, config.tenant))
    return out


def confirm(home, bundle, *, transport=None, now: datetime | None = None) -> dict:
    """Step 3. In company mode, after the owner's import: drain the company mirror, check the three heads and the
    fold, then rename the local company log aside (kept). Returns {renamed_to, head, bundle, note}."""
    from . import projectmirror, remoteproject, roster
    b = read_bundle(bundle)
    head = b["header"]["head"]
    config = remoteproject.load_config(home, check_migrated=False)
    if config is None:
        raise ProjectError("not_company_mode", "--confirm runs after company.json is in place (step 3)")
    waiting = homes_not_ready(home, config)
    if waiting:
        raise ProjectError("homes_not_ready", "every home on this root needs company.json for the same server and "
                           "tenant before the shared company log is renamed; nothing was renamed. Not ready: %s"
                           % "; ".join(waiting))
    from .projectpush import push_commands, unpushed
    left = unpushed(roster.root_of_home(home))
    if left:  # storage P5a (b7 order): the projects go first, the company log last
        raise ProjectError("projects_unmigrated", "push this host's projects before the company log; nothing was "
                           "renamed. Not pushed: %s" % "; ".join("%s: %s" % (n, push_commands(n)) for n, _c in left))
    local = roster.company_path(roster.root_of_home(home))
    if not local.is_file():
        raise ProjectError("nothing_to_push", "this host has no company log (%s)" % local)
    with roster.CompanyStore(local) as cs:
        local_head, local_sha = cs.head_seq(), fold_sha256(cs.entries())
    if local_head != head or local_sha != b["header"]["fold_sha256"]:
        raise ProjectError("local_moved", "the local company log moved since the bundle was written (local head %d, "
                           "bundle head %d): re-export, then `relay company import ... --resume`" % (local_head, head))
    listing = remoteproject.project_list(config, transport)
    server_head = int(((listing.get("heads") or {}).get("company") or {}).get("head_seq") or 0)
    if server_head != head:
        raise ProjectError("server_head_mismatch", "the company server's head is %d, the bundle's %d: run the "
                           "owner's `relay company import` first (or with --resume)" % (server_head, head))
    from . import authority
    me = authority.home_identity(home) or Path(home).name
    now = now or datetime.now(timezone.utc)
    projectmirror._sync_company(config, me, home, listing["heads"]["company"], transport, now)
    mpath = projectmirror.company_dir(home) / projectmirror.MIRROR_FILE
    with projectmirror.CompanyMirrorStore(mpath) as ms:
        mirror_head, mirror_sha = ms.head_seq(), fold_sha256(ms.entries())
    if mirror_head != head or mirror_sha != b["header"]["fold_sha256"]:
        raise ProjectError("fold_mismatch", "the mirror of the server's company log (head %d, fold %s) differs from "
                           "the bundle (head %d, fold %s); nothing was renamed"
                           % (mirror_head, mirror_sha[:12], head, b["header"]["fold_sha256"][:12]))
    import sqlite3
    conn = sqlite3.connect(str(local))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for extra in ("-wal", "-journal"):  # -shm is only the WAL index (Apple's SQLite keeps it): never data
        side = local.with_name(local.name + extra)
        if side.exists() and side.stat().st_size:
            raise ProjectError("local_busy", "%s is not empty: stop every worker on this host and retry" % side)
    target = local.with_name("%s.pushed-%d-%s" % (local.name, head, now.strftime("%Y%m%dT%H%M%SZ")))
    if target.exists():
        raise ProjectError("bundle_exists", "%s exists" % target)
    os.rename(local, target)
    for extra in ("-wal", "-shm", "-journal"):
        side = local.with_name(local.name + extra)
        try:
            side.unlink()
        except FileNotFoundError:
            pass
    remoteproject.load_config(home)  # company mode now loads (b7 passes): raises if it still would not
    bpath = str(Path(bundle).resolve())
    return {"renamed_to": str(target), "head": head, "fold_sha256": b["header"]["fold_sha256"], "bundle": bpath,
            "note": SAFE_TO_DELETE % (bpath, bpath),
            "rollback": "mv %s %s and remove company.json from every home (docs/authority.md, storage P4d)"
                        % (target, local)}


# ---- storage P5b: back to a single box (the late rollback, Satchel, leaving a server) -----------------------------
def homes_in_company_mode(root) -> list[str]:
    """Every home on ``root`` (a folder holding state.sqlite3) that still has company.json, one line each."""
    from . import authority, remoteproject
    out = []
    for d in sorted(Path(root).iterdir()):
        if d.is_dir() and (d / "state.sqlite3").is_file() and remoteproject.is_company(d):
            out.append("%s (%s)" % (authority.home_identity(d) or d.name, d))
    return out


def check_single_box(root, what: str) -> None:
    on = homes_in_company_mode(root)
    if on:
        raise ProjectError("company_mode_on", "%s writes the log back into this root for single-box use: remove "
                           "company.json from every home on the root first; nothing was written. Still in company "
                           "mode: %s" % (what, "; ".join(on)))


def local_entry_count(path: Path) -> int:
    """Entries in an existing local log file, read-only; 0 for a missing file or one without tables."""
    if not path.is_file():
        return 0
    from .sqlro import connect_ro
    try:
        conn = connect_ro(path)
        try:
            return conn.execute("SELECT count(*) FROM entries").fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - unreadable is not "empty"
        if "no such table" in str(exc):
            return 0
        raise ProjectError("local_unreadable", "%s could not be read (%s); nothing was written"
                           % (path, type(exc).__name__))


def pull(home, bundle) -> dict:
    """`roster company pull --from FILE` (owner, host): load a company bundle (the relay's `company export`) into an
    empty <root>/company/memory.sqlite3, with every home on the root out of company mode. A pushed-* file beside it
    stays. Returns {head, fold_sha256, path}."""
    from . import roster
    from .projectstore import SqliteProjectBackend
    b = read_bundle(bundle)
    root = roster.root_of_home(home)
    check_single_box(root, "`roster company pull`")
    path = roster.company_path(root)
    n = local_entry_count(path)
    if n:
        raise ProjectError("not_empty", "%s already has %d entries; a pull goes into an empty log (rename it aside "
                           "first)" % (path, n))
    be = SqliteProjectBackend(path)  # never through CompanyStore(path): it refuses beside a pushed file (P4e)
    cs = roster.CompanyStore(path, backend=be)
    try:
        _load(cs, b, action="pull", bundle=bundle)
        cs.export(rebuild=True)
        cs.render()
    finally:
        cs.close()
    os.chmod(path, 0o600)
    return {"path": str(path), "head": b["header"]["head"], "fold_sha256": b["header"]["fold_sha256"],
            "bundle": str(Path(bundle).resolve())}


def _load(store, b: dict, *, action: str, bundle, source_bytes=None) -> None:
    """Insert a read bundle's entries, grants and keys into ``store``'s empty backend in one transaction, check the
    fold, materialise, write one ``action`` audit row. ``source_bytes(e)``: the bytes of a source entry."""
    be = store.backend
    be.begin()
    try:
        if be.head_seq():
            raise ProjectError("not_empty", "the target log is not empty")
        for e in b["entries"]:
            be.insert_entry(e["seq"], e["id"], e["batch"], e["kind"], e["author"], e["run"], e["at"],
                            _canon(e["body"]))
            if e["kind"] == "source":
                be.source_put(e["id"], source_bytes(e) if source_bytes else e.get("bytes", "").encode("utf-8"))
        for g in b["grants"]:
            be.grant_put(g["employee"], g["mode"], g["by"], g["at"])
        for k in b["keys"]:
            be.key_put(k["key"], k["payload"], k["ids"])
        if b["header"].get("grants_enforced"):  # a project bundle's flag (the company log always enforces grants)
            be.meta_put("grants", "on")
        if _fold_sha(store, be.entries()) != b["header"]["fold_sha256"]:
            raise ProjectError("fold_mismatch", "the fold after loading differs from the bundle's (fold code here %s, "
                               "bundle %s); nothing was written" % (store._fold_code, b["header"].get("fold_code")))
        store._materialise(be)
        be.audit(_now(), action, _canon({"bundle_sha256": b["sha256"], "bundle": str(Path(bundle).resolve()),
                                         "head": b["header"]["head"], "host": b["header"].get("host"),
                                         "fold_sha256": b["header"]["fold_sha256"]}))
        be.commit()
    except BaseException:
        be.rollback()
        raise


def _fold_sha(store, entries: list[dict]) -> str:
    return hashlib.sha256(_canon(store._fold(entries)).encode("utf-8")).hexdigest()
