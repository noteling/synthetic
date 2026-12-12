"""Storage P5a: carry a host's project logs to the company server (plan r0, rulings e1-e5 of Codex 12-11).

Company mode reads project memory from the server only (capture._company). A host whose
``<root>/projects/<p>/memory.sqlite3`` holds entries is never put in company mode until each such project is on the
server (``remoteproject._check_migrated``, b7 widened: ``projects_unmigrated``). The move is three owner steps per
project, as for the company log (storage P4d); no engine command ever holds a database login:

1. ``synthetics project push P --out FILE`` (host, owner at the terminal; ``--all --out DIR`` writes one bundle per
   project into a new directory). Reads the project file read-only (``sqlro.connect_ro`` and plain SELECTs: never
   ProjectStore, whose opener sets WAL mode and creates tables) and writes a bundle. Nothing local changes.
2. ``relay project import TENANT P FILE --by NAME [--resume]`` (the owner's relay login): ``projectservice.
   import_project_bundle`` loads it into the project's empty log in one transaction, with one ``import`` audit row.
3. ``synthetics project push P --confirm FILE`` (host, owner, company.json in place in every home on the root,
   ``companypush.homes_not_ready``). Drains P's mirror, checks server head == bundle head == local head and mirror
   fold == bundle fold, then renames ``projects/P/memory.sqlite3`` to ``memory.sqlite3.pushed-<head>-<utc>`` (kept).
   The company log goes last: ``roster company push --confirm`` refuses while any project is unpushed.
   P missing from the list route's heads (readers only) asks P's meta route once (x1): a token without a read grant
   is refused ``no_read_grant`` with the relay's ``grant_hint`` line; a project the server lacks keeps the head-0
   ``server_head_mismatch`` text.

Redactions (Codex condition 1): the bundle carries the redacted state, never the original bytes of a redacted source
or the text of a redacted post or ask. The export loads the rows into an in-memory SQLite copy and applies every
``redact`` tombstone there with ``projects._apply_redaction`` (the same code a redact runs), so a file whose rows
were left unredacted (written before B2/B5) is still carried redacted; the header lists those targets
(``reapplied_redactions``). The live file is never written. ``read_bundle`` refuses a bundle that carries text of a
redacted target.

Bundle header fields (all checked by ``read_bundle``): format, project, host, root, exported_at, head, counts
{entries, grants, keys}, fold_sha256, fold_code, body_sha256, grants_enforced, reapplied_redactions, local_audit
{count, last_seq}. Body lines are canonical JSON: {"t": "entry", ...export line} in seq order (a source carries its
bytes as ``bytes_b64``, ruling e2), {"t": "grant", employee, mode, by, at} (the original ``by``, e3) and
{"t": "key", key, payload, ids}. Bindings and the log.jsonl/view.md exports stay on the host (e5).

Rollback (docs/authority.md): rename the pushed file back to memory.sqlite3, remove company.json from every home,
then ``synthetics project export P --rebuild`` (step 3's drain rewrote log.jsonl and view.md from the mirror). While
the pushed file is there, a home without company.json refuses the project (``capture.project_path``, g2).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shlex
import socket
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .companypush import _in_git_tree, _now, homes_not_ready
from .projects import ProjectError, _apply_redaction, _canon

FORMAT = "synthetics-project-bundle/1"
SAFE_TO_DELETE = ("The bundle %s holds project %s's memory and is no longer needed: it is safe to delete (rm %s).")
_MIRROR = "mirror.sqlite3"


def fold_sha256(entries: list[dict]) -> str:
    """sha256 of the canonical project fold of ``entries`` (the value a server and a mirror must both reach)."""
    from .projectlog import fold
    return hashlib.sha256(_canon(fold(entries)).encode("utf-8")).hexdigest()


def project_file(root, project: str) -> Path:
    from .capture import RESERVED_PROJECTS, is_project_name
    if project in RESERVED_PROJECTS or not is_project_name(project):
        raise ProjectError("bad_project", "%r is not a project name" % project)
    return Path(root) / "projects" / project / "memory.sqlite3"


def unpushed(root) -> list[tuple[str, int]]:
    """(project, entries) for every ``<root>/projects/*/memory.sqlite3`` that holds entries, sorted. Read-only.
    ProjectError(project_unreadable) for a file that can't be read: unreadable is never "empty"."""
    d = Path(root) / "projects"
    if not d.is_dir():
        return []
    from .sqlro import connect_ro
    out = []
    for p in sorted(d.iterdir()):
        f = p / "memory.sqlite3"
        if not f.is_file():
            continue
        try:
            conn = connect_ro(f)
            try:
                n = conn.execute("SELECT count(*) FROM entries").fetchone()[0]
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 - unreadable is not "empty": refuse, never guess
            if "no such table" in str(exc):
                continue
            raise ProjectError("project_unreadable", "project %s's log %s could not be read (%s); company mode "
                               "needs to know it is empty" % (p.name, f, type(exc).__name__))
        if n:
            out.append((p.name, n))
    return out


def push_commands(project: str) -> str:
    return ("`synthetics project push %s --out FILE`, then `relay project import TENANT %s FILE --by NAME`, then "
            "`synthetics project push %s --confirm FILE`" % (project, project, project))


def _sqlite_rows(path: Path) -> dict:
    """The raw rows of a project file, read-only (sqlro.connect_ro and plain SELECTs)."""
    from .sqlro import connect_ro
    conn = connect_ro(path)
    try:
        return {"rows": conn.execute("SELECT seq,id,batch,kind,author,run,at,body FROM entries ORDER BY seq").fetchall(),
                "sources": dict(conn.execute("SELECT id, bytes FROM source_bytes").fetchall()),
                "keys": conn.execute("SELECT key, payload, ids FROM keys ORDER BY key").fetchall(),
                "grants": conn.execute("SELECT employee, mode, granted_by, at FROM grants ORDER BY employee").fetchall(),
                "grants_on": (conn.execute("SELECT v FROM meta WHERE k='grants'").fetchone() or [None])[0] == "on",
                "audit": conn.execute("SELECT count(*), max(seq) FROM audit").fetchone()}
    finally:
        conn.close()


def redacted(raw: dict) -> dict:
    """Condition 1: ``raw`` rows ({rows (seq,id,batch,kind,author,run,at,body text), sources {id: bytes}, keys,
    grants, grants_on, audit (count, last)}) loaded into an in-memory SQLite copy with every redact tombstone applied
    there by projects._apply_redaction. Returns {entries, sources, keys, grants, grants_enforced, audit, reapplied}."""
    from .projectstore import SqliteProjectBackend
    mem = SqliteProjectBackend(":memory:")
    try:
        for r in raw["rows"]:
            mem.insert_entry(*r)
        for k, data in raw["sources"].items():
            mem.source_put(k, bytes(data))
        for k, payload, ids in raw["keys"]:
            mem.key_put(k, payload, ids)
        before = _redaction_snapshot(mem)
        for target in mem.redact_targets():
            _apply_redaction(mem, target)
        after = _redaction_snapshot(mem)
        reapplied = sorted(t for t in after if after[t] != before.get(t))
        entries = mem.entries()
        out_sources = {e["id"]: mem.source_get(e["id"]) or b"" for e in entries if e["kind"] == "source"}
        out_keys = [list(k) for k in mem.conn.execute("SELECT key, payload, ids FROM keys ORDER BY key")]
    finally:
        mem.close()
    return {"entries": entries, "sources": out_sources, "keys": out_keys, "grants": [list(g) for g in raw["grants"]],
            "grants_enforced": bool(raw["grants_on"]),
            "audit": {"count": raw["audit"][0], "last_seq": raw["audit"][1]}, "reapplied": reapplied}


def _read_local(path: Path) -> dict:
    return redacted(_sqlite_rows(path))


def _redaction_snapshot(be) -> dict:
    """target -> what a redaction would change (its stored text and the payloads of keys naming it)."""
    out = {}
    for t in be.redact_targets():
        raw = be.entry_raw(t)
        if raw is None:
            continue
        text = be.source_get(t) if raw[0] == "source" else raw[1]
        out[t] = (text, sorted(p for _k, p in be.keys_naming(t)))
    return out


def _write_new(out: Path, data: bytes) -> None:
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


def _out_path(out) -> Path:
    out = Path(out).expanduser()
    if not out.is_absolute():
        out = Path.cwd() / out
    git = _in_git_tree(out)
    if git is not None:
        raise ProjectError("bundle_in_git", "the bundle holds project memory; write it outside the git work tree %s"
                           % git)
    if out.exists() or out.is_symlink():
        raise ProjectError("bundle_exists", "%s exists; the bundle is never written over a file" % out)
    return out


def export_bundle(root, project: str, out, *, host: str | None = None) -> dict:
    """Step 1. Writes the bundle for ``<root>/projects/<project>/memory.sqlite3`` to ``out`` (0600, new file,
    outside any git work tree). Returns {bundle, bundle_sha256, project, head, counts, fold_sha256, ...}."""
    host = host or socket.gethostname()
    out = _out_path(out)
    path = project_file(root, project)
    if not path.is_file():
        raise ProjectError("nothing_to_push", "this host has no project %s (%s)" % (project, path))
    loc = _read_local(path)
    if not loc["entries"]:
        raise ProjectError("nothing_to_push", "project %s's log %s has no entries" % (project, path))
    res = write_bundle(out, project, loc, host=host, root=str(Path(root).resolve()))
    res["next"] = ("relay project import TENANT %s %s --by NAME (the owner's relay login), then "
                   "synthetics project push %s --confirm %s" % (project, out, project, out))
    return res


def write_bundle(out: Path, project: str, loc: dict, *, host: str, root: str) -> dict:
    """Write ``loc`` (from ``redacted``) as a bundle to the new file ``out`` (0600). Returns its summary."""
    entries = loc["entries"]
    lines = []
    for e in entries:
        line = dict(e, t="entry")
        if e["kind"] == "source":
            line["bytes_b64"] = base64.b64encode(loc["sources"][e["id"]]).decode("ascii")
        lines.append(line)
    grants = [{"t": "grant", "employee": g[0], "mode": g[1], "by": g[2], "at": g[3]} for g in loc["grants"]]
    keys = [{"t": "key", "key": k, "payload": p, "ids": i} for k, p, i in loc["keys"]]
    body = "".join(_canon(x) + "\n" for x in lines + grants + keys)
    from .projectlog import FOLD_CODE
    header = {"t": "header", "format": FORMAT, "project": project, "host": host,
              "root": root, "exported_at": _now(), "head": entries[-1]["seq"] if entries else 0,
              "counts": {"entries": len(lines), "grants": len(grants), "keys": len(keys)},
              "fold_sha256": fold_sha256(entries), "fold_code": FOLD_CODE,
              "body_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
              "grants_enforced": loc["grants_enforced"], "reapplied_redactions": loc["reapplied"],
              "local_audit": loc["audit"]}
    data = (_canon(header) + "\n" + body).encode("utf-8")
    _write_new(out, data)
    return {"bundle": str(out), "bundle_sha256": hashlib.sha256(data).hexdigest(), "project": project,
            "head": header["head"], "counts": header["counts"], "fold_sha256": header["fold_sha256"],
            "grants_enforced": header["grants_enforced"], "reapplied_redactions": loc["reapplied"],
            "local_audit": header["local_audit"]}


def export_all(root, out_dir, *, host: str | None = None) -> dict:
    """``--all`` (e4, host side only): one bundle per unpushed project into a new directory (0700)."""
    out_dir = _out_path(out_dir)
    todo = unpushed(root)
    if not todo:
        raise ProjectError("nothing_to_push", "this host has no project log with entries under %s"
                           % (Path(root) / "projects"))
    os.mkdir(out_dir, 0o700)
    done = []
    for name, _n in todo:
        res = export_bundle(root, name, out_dir / ("%s.bundle" % name), host=host)
        done.append({k: res[k] for k in ("project", "bundle", "bundle_sha256", "head", "counts")})
    return {"dir": str(out_dir), "bundles": done,
            "next": "per project: relay project import TENANT P DIR/P.bundle --by NAME, then synthetics projects "
                    "push P --confirm DIR/P.bundle; the company log (roster company push) goes last"}


def read_bundle(path) -> dict:
    """Parse and check a bundle: header format, body sha, counts, seqs 1..head in order, fold sha, and no text of a
    redacted target. Returns {header, entries (source "bytes" decoded), grants, keys, sha256}."""
    data = Path(path).read_bytes()
    first, _sep, body = data.partition(b"\n")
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
        if t not in ("entry", "grant", "key"):
            raise ProjectError("bad_bundle", "unknown line type %r" % t)
        if t == "entry" and x.get("kind") == "source":
            try:
                x["bytes"] = base64.b64decode(x.pop("bytes_b64"), validate=True)
            except (KeyError, ValueError, TypeError):
                raise ProjectError("bad_bundle", "source %s has no valid bytes_b64" % x.get("id"))
        {"entry": entries, "grant": grants, "key": keys}[t].append(x)
    counts = {"entries": len(entries), "grants": len(grants), "keys": len(keys)}
    if counts != header.get("counts"):
        raise ProjectError("bad_bundle", "counts %s differ from the header's %s" % (counts, header.get("counts")))
    if [e["seq"] for e in entries] != list(range(1, len(entries) + 1)) or header.get("head") != len(entries):
        raise ProjectError("bad_bundle", "entries are not seq 1..head in order")
    if fold_sha256(entries) != header.get("fold_sha256"):
        raise ProjectError("bad_bundle", "the entries' fold differs from the header's fold_sha256")
    _check_redacted(entries, keys)
    return {"header": header, "entries": entries, "grants": grants, "keys": keys,
            "sha256": hashlib.sha256(data).hexdigest()}


def _check_redacted(entries: list[dict], keys: list[dict]) -> None:
    targets = {e["body"].get("target") for e in entries if e["kind"] == "redact"}
    for e in entries:
        if e["id"] not in targets:
            continue
        if e["kind"] == "source" and e["bytes"]:
            raise ProjectError("bad_bundle", "source %s is redacted but the bundle carries its bytes" % e["id"])
        if e["kind"] in ("post", "ask", "ask_answer") and not e["body"].get("redacted"):
            raise ProjectError("bad_bundle", "%s %s is redacted but the bundle carries its text" % (e["kind"], e["id"]))
    for k in keys:  # the same match as the backend's keys_naming: the target's JSON string inside ids
        if any(json.dumps(t) in str(k["ids"]) for t in targets) and not str(k["payload"]).startswith("sha256:"):
            raise ProjectError("bad_bundle", "idempotency key %s names a redacted entry and carries its payload"
                               % k["key"])


def grant_hint(tenant: str, project: str, employee: str) -> str:
    """x1d: the relay owner's exact command that lets ``employee`` read and write ``project``: the same
    authority.RELAY_OWNER + COMPANY_OWNER_COMMANDS form company_owner_only prints, whose parse the relay's tests pin."""
    from . import authority
    fields = {k: shlex.quote(v) for k, v in (("tenant", tenant), ("project", project), ("employee", employee))}
    return authority.RELAY_OWNER + authority.COMPANY_OWNER_COMMANDS["project grant"].format(mode="write", **fields)


def _unlisted_head(config, project: str, me: str, transport) -> dict | None:
    """x1: ``project`` is missing from the list route's heads, which name only projects this token may read. Ask
    its meta route once (it tells a non-reader its own grant): a missing project gives None (today's head-0 text);
    no read grant refuses no_read_grant with the relay's grant line; a grant that landed between the two calls gets
    one more list (x1b, no loop). A transport or 5xx error stays project_unreachable (x1c)."""
    from . import remoteproject
    try:
        meta = remoteproject.RemoteProject(config, project, me=me, transport=transport).meta()
    except LookupError:
        return None
    if not meta.get("may_read"):
        raise ProjectError("no_read_grant", "%s has no read grant on project %s on the company server; the owner "
                           "runs `%s` for each employee, then --confirm again; nothing was renamed"
                           % (me, project, grant_hint(config.tenant, project, me)))
    return (remoteproject.project_list(config, transport).get("heads") or {}).get(project)


def confirm(home, project: str, bundle, *, transport=None, now: datetime | None = None) -> dict:
    """Step 3. In company mode, after the owner's import: drain P's mirror, check the three heads and the fold, then
    rename the local project log aside (kept). Returns {project, renamed_to, head, bundle, note, rollback,
    still_unpushed}."""
    from . import authority, projectmirror, remoteproject, roster
    b = read_bundle(bundle)
    head = b["header"]["head"]
    if b["header"].get("project") != project:
        raise ProjectError("bad_bundle", "the bundle is project %s's, not %s's" % (b["header"].get("project"),
                                                                                 project))
    config = remoteproject.load_config(home, check_migrated=False)
    if config is None:
        raise ProjectError("not_company_mode", "--confirm runs after company.json is in place (step 3)")
    waiting = homes_not_ready(home, config)
    if waiting:
        raise ProjectError("homes_not_ready", "every home on this root needs company.json for the same server and "
                           "tenant before the shared project log is renamed; nothing was renamed. Not ready: %s"
                           % "; ".join(waiting))
    root = roster.root_of_home(home)
    local = project_file(root, project)
    if not local.is_file():
        raise ProjectError("nothing_to_push", "this host has no project %s (%s)" % (project, local))
    loc = _read_local(local)
    local_head = loc["entries"][-1]["seq"] if loc["entries"] else 0
    if local_head != head or fold_sha256(loc["entries"]) != b["header"]["fold_sha256"]:
        raise ProjectError("local_moved", "project %s's local log moved since the bundle was written (local head %d, "
                           "bundle head %d): re-export, then `relay project import ... --resume`"
                           % (project, local_head, head))
    me = authority.home_identity(home) or Path(home).name
    listing = remoteproject.project_list(config, transport)
    srv = (listing.get("heads") or {}).get(project)
    if srv is None:  # x1: the list shows readers only; tell "no read grant" from "no such project"
        srv = _unlisted_head(config, project, me, transport)
    srv = srv or {}
    server_head = int(srv.get("head_seq") or 0)
    if server_head != head:
        raise ProjectError("server_head_mismatch", "the company server's head of %s is %d, the bundle's %d: run the "
                           "owner's `relay project import` first (or with --resume)" % (project, server_head, head))
    d = local.parent
    with projectmirror._locked(d):
        projectmirror._sync(config, project, me, d, srv, transport)
    with projectmirror.MirrorStore(d / _MIRROR, project) as ms:
        mirror_head, mirror_sha = ms.head_seq(), fold_sha256(ms.entries())
    if mirror_head != head or mirror_sha != b["header"]["fold_sha256"]:
        raise ProjectError("fold_mismatch", "the mirror of the server's %s (head %d, fold %s) differs from the bundle "
                           "(head %d, fold %s); nothing was renamed"
                           % (project, mirror_head, mirror_sha[:12], head, b["header"]["fold_sha256"][:12]))
    conn = sqlite3.connect(str(local))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for extra in ("-wal", "-journal"):  # -shm is only the WAL index (Apple's SQLite keeps it): never data
        side = local.with_name(local.name + extra)
        if side.exists() and side.stat().st_size:
            raise ProjectError("local_busy", "%s is not empty: stop every worker on this host and retry" % side)
    now = now or datetime.now(timezone.utc)
    target = local.with_name("%s.pushed-%d-%s" % (local.name, head, now.strftime("%Y%m%dT%H%M%SZ")))
    if target.exists():
        raise ProjectError("bundle_exists", "%s exists" % target)
    os.rename(local, target)
    for extra in ("-wal", "-shm", "-journal"):
        try:
            local.with_name(local.name + extra).unlink()
        except FileNotFoundError:
            pass
    rest = [n for n, _c in unpushed(root)]
    bpath = str(Path(bundle).resolve())
    return {"project": project, "renamed_to": str(target), "head": head, "fold_sha256": b["header"]["fold_sha256"],
            "bundle": bpath, "note": SAFE_TO_DELETE % (bpath, project, bpath), "still_unpushed": rest,
            "rollback": "mv %s %s, remove company.json from every home, then synthetics project export %s --rebuild "
                        "(docs/authority.md, storage P5a)" % (target, local, project)}


# ---- storage P5b: back to a single box (the late rollback, Satchel, leaving a server) -----------------------------
def pull(home, project: str, bundle) -> dict:
    """`project pull P --from FILE` (owner, host): load a project bundle (the relay's `project export`, or a host's
    own `project push --out`) into an empty <root>/projects/P/memory.sqlite3, with every home on the root out of
    company mode. A pushed-* file and the old mirror beside it stay. Returns {project, path, head, fold_sha256}."""
    from . import roster
    from .companypush import _load, check_single_box, local_entry_count
    from .capture import open_project_file
    b = read_bundle(bundle)
    if b["header"].get("project") != project:
        raise ProjectError("bad_bundle", "the bundle is project %s's, not %s's" % (b["header"].get("project"),
                                                                                 project))
    root = roster.root_of_home(home)
    check_single_box(root, "`project pull`")
    path = project_file(root, project)
    n = local_entry_count(path)
    if n:
        raise ProjectError("not_empty", "%s already has %d entries; a pull goes into an empty log (rename it aside "
                           "first)" % (path, n))
    ps = open_project_file(path, project)
    try:
        _load(ps, b, action="pull", bundle=bundle, source_bytes=lambda e: e["bytes"])
        ps.export(rebuild=True)
    finally:
        ps.close()
    os.chmod(path, 0o600)
    return {"project": project, "path": str(path), "head": b["header"]["head"],
            "fold_sha256": b["header"]["fold_sha256"], "bundle": str(Path(bundle).resolve())}
