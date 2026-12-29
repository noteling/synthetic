"""The host mirror of company projects (storage P4a, P0 r0 §3.4 and §5).

In company mode (capture._company) project memory lives on the company server, and nothing on the host is
authoritative. Each host still keeps, per project its employees may read:

    <root>/projects/<p>/mirror.sqlite3     a local ProjectStore holding the server's rows verbatim
    <root>/projects/<p>/log.jsonl, view.md  written from it by ProjectStore.export / write_view, as on one box,
                                            so Lookout and anyone reading the exports keep working unchanged
    <root>/projects/<p>/.mirror-readers/<employee>   one marker per home on this host that may read p

``drain`` runs from the engine's idle step at most every DRAIN_EVERY seconds (ruling D4). One list call gives
every readable project's head (k1). Only a project whose head or redact_gen moved is read further, from its
mirror head on (k2: source bytes come with the entries). A redact_gen change rebuilds the mirror from seq 1.

Revocation (P0 GO, memory-576593cf): a project that has left my list loses my marker on the next drain, and when no
home on this host is left reading it, its mirror files go. A revoked token (401) reads as "nothing is readable".
A server that can't be reached changes nothing: the mirror stays as it was and is the snapshot's stale fallback
(``open_mirror``; the snapshot says ``projects_stale_since``). The mirror is never written to by a tool, and a
direct tool call never falls back to it.

Storage P4b1 (ruling b2): the company log (the reserved project ``company``, tenant-wide read) is mirrored the same
way into <root>/company/mirror.sqlite3 when the list's heads carry ``company``, folded by roster.company_fold, with
<root>/company/people/*.md rendered from it. There are no reader markers: every home of the tenant reads it, and a
host keeps it while any home could. Every drain that reaches the server stamps ``synced_at`` on it, unchanged or
not; ``company_state`` reports it, and a mirror never synced or synced more than COMPANY_STALE_AFTER ago is stale.
A host's own company/memory.sqlite3 is never read or written in company mode (remoteproject refuses company mode
while it holds entries, ruling b7).
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import remoteproject, roster
from .projects import EXPORT_TMP, ProjectError, ProjectStore, _canon

MIRROR_FILE = "mirror.sqlite3"
READERS = ".mirror-readers"
LOCK_FILE = ".mirror.lock"
EXPORTS = ("log.jsonl", "view.md")
DRAIN_EVERY = 30.0  # seconds (ruling D4)
META_DRAIN = "mirror_drain_at"  # home capture_meta: last drain attempt
META_OK = "mirror_ok_at"  # home capture_meta: last drain that reached the server
READER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
COMPANY_STALE_AFTER = 120.0  # seconds (four drains): older than this, the company mirror is stale (ruling b2)
META_COMPANY_SYNC = "company_synced_at"  # company mirror meta: the last drain that reached the server
_STAMP = "%Y-%m-%dT%H:%M:%S.%fZ"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _read_only(*args, **kwargs):
    raise ProjectError("project_unreachable", "this is the host's read-only mirror of a company project; the "
                       "company server could not be reached, so nothing was written")


class MirrorStore(ProjectStore):
    """A ProjectStore that only the drain writes, with the server's rows as they are (seq, id, author, at...)."""

    append = grant = revoke = redact = _read_only

    def mirror_gen(self) -> int | None:
        raw = self.backend.meta_get("mirror_gen")
        return None if raw is None else int(raw)

    def apply(self, rows: list[dict], gen: int) -> int:
        """Insert the rows after the local head, in order and without a gap, then re-fold. Returns the head."""
        be = self.backend
        be.begin()
        try:
            head = be.head_seq()
            for e in rows:
                if e["seq"] <= head:
                    continue
                if e["seq"] != head + 1:
                    raise ProjectError("mirror_gap", "mirror of %s at seq %d got seq %d" % (self.project, head,
                                                                                            e["seq"]))
                be.insert_entry(e["seq"], e["id"], e["batch"], e["kind"], e["author"], e.get("run"), e["at"],
                                _canon(e["body"]))
                if e["kind"] == "source":
                    be.source_put(e["id"], (e.get("bytes") or "").encode("utf-8"))
                head = e["seq"]
            self._materialise(be)
            be.meta_put("mirror_gen", str(int(gen)))
            be.commit()
        except BaseException:
            be.rollback()
            raise
        return head


class CompanyMirrorStore(MirrorStore):
    """The host's mirror of the company log: MirrorStore rows, folded as the company log is."""

    def __init__(self, path, project: str = "company"):
        super().__init__(path, "company")

    _fold = staticmethod(roster.company_fold)
    _fold_code = roster.FOLD_CODE

    def synced_at(self) -> str | None:
        return self.backend.meta_get(META_COMPANY_SYNC)

    def stamp(self, at: str) -> None:
        be = self.backend
        be.begin()
        try:
            be.meta_put(META_COMPANY_SYNC, at)
            be.commit()
        except BaseException:
            be.rollback()
            raise


def company_dir(home) -> Path:
    return Path(home).parent / "company"


def _company_marker(synced: str | None, head: int, now: datetime | None = None) -> dict:
    stale = True
    if synced:
        try:
            age = ((now or datetime.now(timezone.utc))
                   - datetime.strptime(synced, _STAMP).replace(tzinfo=timezone.utc)).total_seconds()
            stale = not (age <= COMPANY_STALE_AFTER)
        except ValueError:
            stale = True
    return {"synced_at": synced, "head_seq": head, "stale": stale}


def company_state(home) -> dict:
    """The company fold this host's mirror holds, plus ``mirror``: {synced_at, head_seq, stale}. Never synced: an
    empty fold, stale. Read-only: never calls the server and never touches the local company log."""
    path = company_dir(home) / MIRROR_FILE
    if not path.exists():
        st = roster.company_fold([])
        st["mirror"] = _company_marker(None, 0)
        return st
    with CompanyMirrorStore(path) as ms:
        st = ms.state()
        st["mirror"] = _company_marker(ms.synced_at(), ms.head_seq())
    return st


def _sync_company(config, me: str, home, head: dict, transport, now: datetime) -> str:
    """Bring the company mirror up to the server: "updated" or "unchanged". Stamps synced_at either way."""
    d = company_dir(home)
    gen = int(head.get("redact_gen") or 0)
    srv_head = int(head.get("head_seq") or 0)
    path = d / MIRROR_FILE
    with _locked(d):
        result = "updated"
        rebuild = True
        if path.exists():
            with CompanyMirrorStore(path) as ms:
                local_gen, local_head = ms.mirror_gen(), ms.head_seq()
            if local_gen == gen and local_head == srv_head and (d / "log.jsonl").exists():
                result = "unchanged"
            rebuild = local_gen != gen or local_head > srv_head
        if result == "updated":
            if rebuild:
                for name in (MIRROR_FILE, MIRROR_FILE + "-wal", MIRROR_FILE + "-shm", MIRROR_FILE + "-journal",
                             EXPORT_TMP) + EXPORTS:
                    try:
                        (d / name).unlink()
                    except FileNotFoundError:
                        pass
            with CompanyMirrorStore(path) as ms:
                rc = remoteproject.RemoteCompany(config, me=me, transport=transport)
                rows = rc.entries_after(ms.head_seq(), with_bytes=True)
                ms.apply(rows, gen)
                ms.export(rebuild=rebuild)
                roster.write_rendered(d, roster.render_company_files(ms.state()))
        with CompanyMirrorStore(path) as ms:
            ms.stamp(now.strftime(_STAMP))
        for name_ in (MIRROR_FILE,) + EXPORTS:
            try:
                os.chmod(d / name_, 0o600)
            except FileNotFoundError:
                pass
    return result


def _home_meta(store, k: str) -> str | None:
    row = store.db.execute("SELECT v FROM capture_meta WHERE k=?", (k,)).fetchone()
    return row[0] if row else None


def _put_home_meta(store, k: str, v: str) -> None:
    with store._tx():
        store.db.execute("INSERT INTO capture_meta(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                         (k, v))


def synced_at(store) -> str | None:
    """When this home's drain last reached the server (the snapshot's projects_stale_since)."""
    return _home_meta(store, META_OK)


@contextmanager
def _locked(d: Path):
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(d / LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _remove_files(d: Path) -> None:
    for name in (MIRROR_FILE, MIRROR_FILE + "-wal", MIRROR_FILE + "-shm", MIRROR_FILE + "-journal",
                 EXPORT_TMP) + EXPORTS:
        try:
            (d / name).unlink()
        except FileNotFoundError:
            pass


def _readers(d: Path) -> list[str]:
    r = d / READERS
    return sorted(p.name for p in r.iterdir()) if r.is_dir() else []


def _sync(config, name: str, me: str, d: Path, head: dict, transport) -> bool:
    """Bring one project's mirror up to the server. Returns True when anything was written."""
    gen = int(head.get("redact_gen") or 0)
    srv_head = int(head.get("head_seq") or 0)
    path = d / MIRROR_FILE
    rebuild = False
    if path.exists():
        with MirrorStore(path, name) as ms:
            local_gen, local_head = ms.mirror_gen(), ms.head_seq()
        if local_gen == gen and local_head == srv_head and (d / "log.jsonl").exists():
            return False
        rebuild = local_gen != gen or local_head > srv_head
    else:
        rebuild = True
    if rebuild:
        _remove_files(d)
    with MirrorStore(path, name) as ms:
        rp = remoteproject.RemoteProject(config, name, me=me, transport=transport)
        rows = rp.entries_after(ms.head_seq(), with_bytes=True)
        ms.apply(rows, gen)
        ms.export(rebuild=rebuild)
    for name_ in (MIRROR_FILE,) + EXPORTS:
        try:
            os.chmod(d / name_, 0o600)
        except FileNotFoundError:
            pass
    return True


def drain(store, *, transport=None, force: bool = False, now: datetime | None = None) -> dict:
    """One mirror drain for this home. Never raises for a server problem (the result says what happened)."""
    from . import capture
    config = capture._company(store)
    if config is None:
        return {"mode": "single"}
    now = now or datetime.now(timezone.utc)
    if not force:
        last = _home_meta(store, META_DRAIN)
        if last is not None:
            try:
                age = (now - datetime.strptime(last, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc))
                if 0 <= age.total_seconds() < DRAIN_EVERY:
                    return {"skipped": True}
            except ValueError:
                pass
    _put_home_meta(store, META_DRAIN, now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    me = capture.home_id(store)
    if not READER_NAME.fullmatch(me):
        return {"error": "bad_reader"}
    try:
        listing = remoteproject.project_list(config, transport)
    except ProjectError as exc:
        if exc.code != "project_unauthorized":
            return {"error": exc.code}  # unreachable: the mirror stays; the snapshot marks it stale
        listing = {"projects": [], "heads": {}}  # a revoked token reads nothing
    root = capture.projects_root(store)
    readable = [n for n in listing["projects"] if capture.is_project_name(n) and n not in capture.RESERVED_PROJECTS]
    out = {"updated": [], "removed": [], "failed": {}, "skipped_local": [], "heads": {}}
    for name in readable:
        d = root / name
        if (d / "memory.sqlite3").exists():
            out["skipped_local"].append(name)  # a single-box project file here: never mix the two
            continue
        head = listing["heads"].get(name) or {}
        out["heads"][name] = head
        try:
            with _locked(d):
                (d / READERS).mkdir(mode=0o700, exist_ok=True)
                (d / READERS / me).touch(mode=0o600)
                if _sync(config, name, me, d, head, transport):
                    out["updated"].append(name)
        except Exception as exc:  # noqa: BLE001 - one project's failure never stops the others
            out["failed"][name] = "%s: %s" % (type(exc).__name__, exc)
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if d.name in readable or not (d / READERS / me).exists():
                continue
            with _locked(d):
                try:
                    (d / READERS / me).unlink()
                except FileNotFoundError:
                    pass
                if not _readers(d):
                    _remove_files(d)
                    shutil.rmtree(d / READERS, ignore_errors=True)
                    out["removed"].append(d.name)
    chead = listing["heads"].get("company")
    if isinstance(chead, dict):
        try:
            out["company"] = _sync_company(config, me, store.home, chead, transport, now)
        except Exception as exc:  # noqa: BLE001 - the projects above are already drained
            out["company"] = "failed"
            out["failed"]["company"] = "%s: %s" % (type(exc).__name__, exc)
    else:
        out["company"] = "absent"  # no company log on the server for this tenant (or an older server)
    if not out["failed"]:
        _put_home_meta(store, META_OK, _now())
    return out


def prune(store) -> dict:
    """Owner CLI only (``project mirror-drain``): drop the reader markers of employees on this host who are retired
    in the company log or have no home under the root any more. Their engines never drain again, so without this
    their markers would keep a mirror on disk forever. A project left with no marker loses its mirror files."""
    from . import authority, capture, roster
    home = Path(store.home).resolve()
    root = capture.projects_root(store)
    company_root = roster.root_of_home(home)
    people = roster.company_state_for_home(home).get("people", {})
    out = {"markers_removed": [], "removed": []}
    if not root.is_dir():
        return out
    gone: dict[str, bool] = {}
    for d in sorted(root.iterdir()):
        if not (d / READERS).is_dir():
            continue
        with _locked(d):
            for name in _readers(d):
                if name not in gone:
                    person = people.get(name) or {}
                    gone[name] = bool(person.get("retired")) or authority.home_of(company_root, name) is None
                if gone[name]:
                    try:
                        (d / READERS / name).unlink()
                    except FileNotFoundError:
                        pass
                    out["markers_removed"].append("%s/%s" % (d.name, name))
            if not _readers(d):
                _remove_files(d)
                shutil.rmtree(d / READERS, ignore_errors=True)
                out["removed"].append(d.name)
    return out


def mirror_names(store) -> list[str]:
    """Projects whose mirror this home may use (its marker is there), sorted."""
    from . import capture
    me = capture.home_id(store)
    root = capture.projects_root(store)
    if not root.is_dir():
        return []
    return sorted(d.name for d in root.iterdir()
                  if (d / READERS / me).exists() and (d / MIRROR_FILE).exists()
                  and d.name not in capture.RESERVED_PROJECTS)


def open_mirror(store, project: str) -> MirrorStore:
    """The read-only stale fallback for the snapshot. Only a mirror this home reads; else project_unreachable."""
    from . import capture
    me = capture.home_id(store)
    d = capture.projects_root(store) / project
    if not capture.is_project_name(project) or not (d / READERS / me).exists() or not (d / MIRROR_FILE).exists():
        raise ProjectError("project_unreachable", "the company server could not be reached and this host has no "
                           "mirror of project %s for this employee" % project)
    return MirrorStore(d / MIRROR_FILE, project)
