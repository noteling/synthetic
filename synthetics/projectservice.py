"""Project memory as a service (storage P3a, P0 r0 3.3/4): what the relay's /v1/project and /v1/runs routes run.

Pure functions, no HTTP: the relay authenticates the token, takes the tenant and the employee from it (never from
the request), and hands ``dispatch`` the method, the path, the query and the parsed JSON body. ``dispatch`` returns
``(status, payload)``; an error payload is ``{"error": code, "message": text, ...detail}``. The engine's
``RemoteProject`` (remoteproject.py) is the client of exactly these routes, so the contract lives in one place.

Rules that live here and only here (p6): read and write grants (``ProjectStore`` checks them on Postgres rows), the
author (always the token's employee; a request naming another is refused ``author_mismatch``), the run fence (a
fenced append must name a run this employee holds in ``runs_live``, live and not ended; else ``run_inactive``), and
no operator appends from a token (operator actions are the owner's CLI, ruling D3).

Routes (every one needs a relay token; P is a project name):
  GET  /v1/project                       {"projects": [readable names], "heads": {name: {head_seq, redact_gen,
                                         last_at}}} (P4 k1: the board wake and the host mirror poll this)
  GET  /v1/project/P?employee=E          {project, grants_enforced, employee, grant_mode, may_read}
                                         + head_seq, last_at for a reader only (a non-reader asking
                                         about itself learns its own grant, not the activity)
  POST /v1/project/P/append              {batch, run?, key?, expected_seq?, fenced?, author?} -> append result
                                         {batch, key?, ingest: true}: capture over a token (P4 k3, _ingest)
  GET  /v1/project/P/state?as_of=        the fold
  GET  /v1/project/P/entries?after=&limit=   {"entries": [...], "head_seq": n}; a source carries "bytes" (P4 k2)
  GET  /v1/project/P/get?ref=&history=&cursor=&part=&as_of=
  GET  /v1/project/P/search?query=&kind=&status=&limit=&as_of=
  GET  /v1/project/P/quote?id=&cursor=
  POST /v1/runs/start {run, host}  /v1/runs/renew {run}  /v1/runs/end {run}
A batch item on the wire is {kind, body} plus either "bytes" (text) or "bytes_b64" (binary source bytes).

The company log (storage P4b1, rulings b1-b3): the tenant's reserved project ``company`` (roster.CompanyStore rules,
company_mode on). Every token of the tenant reads it; a token writes it only as a session: the author is the token's
employee, ``run`` names a run this employee holds in runs_live (always fenced), and the company write grant is
needed. Owner appends (people, roots, policies, retracts) are the relay CLI's, never a token's; an owner root carries
``verified_on`` from `synthetics authority delegate ... --export` (the owner's assertion; the server does not
re-verify it). Host-coupled rules can't run here: a session's worker.defaults policy (H2) and an owner_setup preset
root (H3) are refused. The list route's ``heads`` carries ``company`` for every token when the log exists.
  GET  /v1/company                       {project: company, grants_enforced, employee, grant_mode, may_read, head_seq,
                                         last_at}
  GET  /v1/company/state | /v1/company/entries?after=&limit=   as for a project
  POST /v1/company/append                {batch, run, fenced: true, key?, expected_seq?}
"""

from __future__ import annotations

import base64
import binascii
import json
import re

from .projects import ProjectError, ProjectStore, _canon
from .projectstore import postgres as pg
from .roster import CompanyStore

PROJECT_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
ENTRIES_PAGE_MAX = 1000
ENTRIES_PAGE_BYTES = 4 * 1024 * 1024  # P4 k2: a page stops after this many source bytes (at least one entry)
INGEST_SOURCE_MAX = 200
GET_KEYS = ("history", "cursor", "as_of")

STATUS = {
    "no_grant": 403, "author_mismatch": 403, "operator_only": 403, "owner_only": 403,
    "not_found": 404, "unknown_project": 404, "unknown_route": 404, "ingest_home_mismatch": 403,
    "run_inactive": 409, "run_conflict": 409, "stale_seq": 409, "key_conflict": 409, "run_required": 400,
    "company_unsupported": 403, "unverified_root": 400,
    "not_delegated": 403, "delegation_retracted": 409,
    "too_large": 413, "method_not_allowed": 405,
}

# P0 3.2 L8 (choice p4): no per-copy entry cache. The probe (30k-entry log, PG 18) gave warm 462 ms vs cold 508 ms
# per append (0.91x, not under the 0.5x bar): the cost is ProjectStore's fold and validation, not the read.


class _ServerProject(ProjectStore):
    """ProjectStore on Postgres rows for one request: no local exports (the mirror is the engine's, P4)."""

    server_stamps = True  # P4c: this copy stamps capture.vouched_by at ingest (_ingest), after dropping any client one

    def __init__(self, backend, project: str):
        self.path = None
        self.project = project
        self.backend = backend
        self.export_path = None
        self.view_path = None

    def export(self, rebuild: bool = False) -> int:
        return 0

    rebuild_export = export  # no log.jsonl on the server

    def write_view(self) -> bool:
        return False


class _ServerCompany(CompanyStore):
    """The company log on Postgres rows for one request (P4b1): CompanyStore rules with company_mode on."""

    company_mode = True

    def __init__(self, backend):
        self.path = None
        self.project = "company"
        self.backend = backend
        self.export_path = None
        self.view_path = None

    def export(self, rebuild: bool = False) -> int:
        return 0

    rebuild_export = export  # no log.jsonl on the server

    def write_view(self) -> bool:
        return False

    def render(self) -> dict:
        return {}  # the hosts render from their mirrors

    def may_read(self, employee: str) -> bool:
        return True  # b1: every token of the tenant reads the company log

    def _project_exists(self, name: str) -> bool:
        """P4c: a vouch names a project of this tenant (its row in `projects`)."""
        return bool(self.backend._one("SELECT 1 FROM projects WHERE tenant_id = %s AND name = %s",
                                      (self.backend.tenant, name)))


def open_company(conninfo: str, tenant: str, *, create: bool = False) -> _ServerCompany:
    """The tenant's company log (the relay CLI opens it with the owner login; ``create`` makes its row, grants on).
    LookupError(unknown_project) when it does not exist and ``create`` is false."""
    be = pg.PostgresProjectBackend(conninfo, tenant, "company", create=create)
    try:
        if not be._one("SELECT 1 FROM projects WHERE tenant_id = %s AND name = %s", (tenant, "company")):
            raise LookupError("unknown_project: no company log for tenant %s (relay `company add` makes it)" % tenant)
    except BaseException:
        be.close()
        raise
    return _ServerCompany(be)


def open_server_project(conninfo: str, tenant: str, project: str, *, create: bool = False) -> _ServerProject:
    """One project of the tenant, open_company's twin (OSP r0, rulings o1-o2): the relay CLI opens it with the owner
    login (``create`` makes its row), the serving path with create=False. A bad name or the reserved ``company`` is
    ProjectError(bad_project) before any connection; a missing project is LookupError(unknown_project). Whatever
    the row check raises, the backend is closed first."""
    if not isinstance(project, str) or not PROJECT_NAME.fullmatch(project) or project == "company":
        raise ProjectError("bad_project", "%r is not a project name (company is the company log)" % (project,))
    be = pg.PostgresProjectBackend(conninfo, tenant, project, create=create)
    try:
        if not be._one("SELECT 1 FROM projects WHERE tenant_id = %s AND name = %s", (tenant, project)):
            raise LookupError("unknown_project: no project %s for tenant %s (relay `project add` makes it)"
                              % (project, tenant))
    except BaseException:
        be.close()
        raise
    return _ServerProject(be, project)


ROOT_KEYS = frozenset({"grantee", "actions", "scope", "sources", "verified_on", "context_refs", "note"})


def check_exported_root(body) -> dict:
    """The shape of a root written by `synthetics authority delegate ... --export` (H1), before the relay CLI appends
    it as the owner: no parent, sources each with event, excerpt and non-null auth, a verified_on. Returns it."""
    if not isinstance(body, dict):
        raise ProjectError("bad_entry", "an exported root is a JSON object")
    extra = sorted(set(body) - ROOT_KEYS)
    if extra:  # "parent" is not in ROOT_KEYS, so a parent (even null) is an extra key (P4c: s12's dead clause gone)
        raise ProjectError("bad_entry", "an exported root has no parent and no keys %s" % extra)
    srcs = body.get("sources")
    if not isinstance(srcs, list) or not srcs or not all(
            isinstance(x, dict) and x.get("event") and x.get("excerpt") and x.get("auth") and "kind" not in x
            for x in srcs):
        raise ProjectError("not_human_source", "an exported root cites verified sources [{event, excerpt, auth}]")
    von = body.get("verified_on")
    if not isinstance(von, str) or not von.strip():
        raise ProjectError("unverified_root", "an exported root carries verified_on")
    return body


# ---- storage P4d: a host's own company log carried to the server (rulings d1-d6, Codex 12-11) --------------------
def _row(e: dict) -> tuple:
    return (e["seq"], e["id"], e["batch"], e["kind"], e["author"], e["run"], e["at"], _canon(e["body"]))


def import_bundle(cs: _ServerCompany, bundle, *, by: str, resume: bool = False) -> dict:
    """Step 2 of `roster company push`: the relay CLI's `company import TENANT FILE --by NAME`, on the owner login
    (``cs`` from open_company). In one transaction, with the company row locked: refuses a company log that already
    has entries unless ``resume`` (then every server entry must equal the bundle's at its seq, and only the rest is
    inserted); inserts entries as written (history, no validation: d1, d2), grants with their original ``by`` (d3)
    and idempotency keys (an equal row already there is kept; a different one is refused); checks that the fold now
    equals the bundle's; writes ONE ``import`` audit row (d4) naming the bundle sha, the pushing host, the roots
    whose verified_on is the pushing host's assertion (d1) and the local audit rows that stayed behind."""
    from . import companypush
    b = companypush.read_bundle(bundle)
    h = b["header"]
    if not isinstance(by, str) or not by.strip():
        raise ProjectError("bad_request", "--by names the owner who imports")
    be = cs.backend
    be.begin()
    try:
        head = be.head_seq()
        if head and not resume:
            raise ProjectError("not_empty", "the company log of tenant %s already has %d entries; an import goes into "
                               "an empty log, or continues an equal prefix with --resume" % (be.tenant, head))
        if head > h["head"]:
            raise ProjectError("resume_mismatch", "the server's head %d is past the bundle's %d" % (head, h["head"]))
        if head:
            have = be.entries()
            for got, want in zip(have, b["entries"][:head]):
                if _row(got) != _row(want):
                    raise ProjectError("resume_mismatch", "server entry seq %d differs from the bundle's; nothing "
                                       "was imported" % got["seq"])
        for e in b["entries"][head:]:
            be.insert_entry(e["seq"], e["id"], e["batch"], e["kind"], e["author"], e["run"], e["at"],
                            _canon(e["body"]))
            if e["kind"] == "source":
                be.source_put(e["id"], e.get("bytes", "").encode("utf-8"))
        have_grants = {g[0]: g for g in be.grants()}
        added_grants = []
        for g in b["grants"]:
            old = have_grants.get(g["employee"])
            if old is None:
                be.grant_put(g["employee"], g["mode"], g["by"], g["at"])
                added_grants.append({"employee": g["employee"], "mode": g["mode"], "by": g["by"], "at": g["at"]})
            elif old[1] != g["mode"]:
                raise ProjectError("grant_conflict", "the server already grants %s %s, the bundle %s"
                                   % (g["employee"], old[1], g["mode"]))
        added_keys = 0
        for k in b["keys"]:
            old = be.key_get(k["key"])
            if old is None:
                be.key_put(k["key"], k["payload"], k["ids"])
                added_keys += 1
            elif tuple(old) != (k["payload"], k["ids"]):
                raise ProjectError("key_conflict", "idempotency key %s differs on the server" % k["key"])
        entries = be.entries()
        if companypush.fold_sha256(entries) != h["fold_sha256"]:
            raise ProjectError("fold_mismatch", "the server's fold after the import differs from the bundle's (fold "
                               "code here %s, bundle %s); nothing was imported" % (cs._fold_code, h["fold_code"]))
        cs._materialise(be)
        from .projects import _now
        detail = {"bundle_sha256": b["sha256"], "host": h["host"], "root": h["root"], "head": h["head"],
                  "by": "operator:%s" % by.strip(), "resumed_from": head,
                  "fold_sha256": h["fold_sha256"],
                  "unverified_roots": [dict(r, verified_on="asserted by host %s at import: %s"
                                            % (h["host"], r["verified_on"])) for r in h["unverified_roots"]],
                  "preset_roots": h["preset_roots"], "grants": added_grants, "keys": added_keys,
                  "local_audit": h["local_audit"]}
        be.audit(_now(), "import", _canon(detail))
        be.commit()
    except BaseException:
        be.rollback()
        raise
    return {"imported": h["head"] - head, "head": h["head"], "resumed_from": head, "grants": len(added_grants),
            "keys": added_keys, "fold_sha256": h["fold_sha256"], "bundle_sha256": b["sha256"]}


# ---- the one public way to make a server project closed (Codex hook ruling 12-11, work-3bf94d9c) ------------------
def _close(be, by: str) -> bool:
    """Inside the caller's write transaction: turn grants on with one ``grants_on`` audit row; False when already on."""
    if be.meta_get("grants") == "on":
        return False
    from .projects import _now
    be.meta_put("grants", "on")
    be.audit(_now(), "grants_on", _canon({"by": by}))
    return True


def make_closed(ps: _ServerProject, *, by: str) -> bool:
    """Make project ``ps`` closed: its grants are enforced from now on, so no token of the tenant reads or writes it
    until a grant names it (a single-box project is open until its first grant; a server one is closed from the
    start). One write transaction on the owner login; ``by`` names who closed it in the ``grants_on`` audit row.
    Idempotent: returns True when it turned grants on, False when they were already on (no second row). The relay's
    `project add` and `project import` call this instead of the private _ServerProject/_warranted."""
    if not isinstance(by, str) or not by.strip():
        raise ProjectError("bad_request", "by names who makes the project closed")
    return ps._warranted(None, lambda be: _close(be, by.strip()))


# ---- storage P5a: a host's project log carried to the server (rulings e1-e5, Codex 12-11) --------------------------
def import_project_bundle(ps: _ServerProject, bundle, *, by: str, resume: bool = False) -> dict:
    """Step 2 of `project push P`: the relay CLI's `project import TENANT P FILE --by NAME`, on the owner login
    (``ps`` a _ServerProject of P on it). As import_bundle, in one transaction: refuses a log that already has
    entries unless ``resume`` over an equal prefix; inserts entries as written (history, not re-validated), source
    bytes exactly (e2; a source that is not UTF-8 is refused, since the entries route serves text), grants with their
    original ``by`` (e3) and idempotency keys (equal kept, different refused); turns grants on when the bundle's
    project had them on; checks the fold; writes ONE ``import`` audit row. A project the server already enforces
    grants on stays enforced (reported as ``grants_enforced``)."""
    from . import projectpush
    b = projectpush.read_bundle(bundle)
    h = b["header"]
    if not isinstance(by, str) or not by.strip():
        raise ProjectError("bad_request", "--by names the owner who imports")
    if h["project"] != ps.project:
        raise ProjectError("bad_bundle", "the bundle is project %s's, not %s's" % (h["project"], ps.project))
    for e in b["entries"]:
        if e["kind"] == "source":
            try:
                e["bytes"].decode("utf-8")
            except UnicodeDecodeError:
                raise ProjectError("bad_bundle", "source %s is not UTF-8 text; the server serves source bytes as text "
                                   "and its mirrors could not read it" % e["id"])
    be = ps.backend
    be.begin()
    try:
        head = be.head_seq()
        if head and not resume:
            raise ProjectError("not_empty", "project %s of tenant %s already has %d entries; an import goes into an "
                               "empty log, or continues an equal prefix with --resume" % (ps.project, be.tenant, head))
        if head > h["head"]:
            raise ProjectError("resume_mismatch", "the server's head %d is past the bundle's %d" % (head, h["head"]))
        if head:
            for got, want in zip(be.entries(), b["entries"][:head]):
                if _row(got) != _row(want) or (got["kind"] == "source"
                                               and (be.source_get(got["id"]) or b"") != want["bytes"]):
                    raise ProjectError("resume_mismatch", "server entry seq %d differs from the bundle's; nothing "
                                       "was imported" % got["seq"])
        for e in b["entries"][head:]:
            be.insert_entry(e["seq"], e["id"], e["batch"], e["kind"], e["author"], e["run"], e["at"],
                            _canon(e["body"]))
            if e["kind"] == "source":
                be.source_put(e["id"], e["bytes"])
        have_grants = {g[0]: g for g in be.grants()}
        added_grants = []
        for g in b["grants"]:
            old = have_grants.get(g["employee"])
            if old is None:
                be.grant_put(g["employee"], g["mode"], g["by"], g["at"])
                added_grants.append({"employee": g["employee"], "mode": g["mode"], "by": g["by"], "at": g["at"]})
            elif old[1] != g["mode"]:
                raise ProjectError("grant_conflict", "the server already grants %s %s on %s, the bundle %s"
                                   % (g["employee"], old[1], ps.project, g["mode"]))
        added_keys = 0
        for k in b["keys"]:
            old = be.key_get(k["key"])
            if old is None:
                be.key_put(k["key"], k["payload"], k["ids"])
                added_keys += 1
            elif tuple(old) != (k["payload"], k["ids"]):
                raise ProjectError("key_conflict", "idempotency key %s differs on the server" % k["key"])
        if h.get("grants_enforced"):
            _close(be, "operator:%s" % by.strip())
        if projectpush.fold_sha256(be.entries()) != h["fold_sha256"]:
            raise ProjectError("fold_mismatch", "the server's fold of %s after the import differs from the bundle's "
                               "(fold code here %s, bundle %s); nothing was imported"
                               % (ps.project, ps._fold_code, h["fold_code"]))
        ps._materialise(be)
        from .projects import _now
        enforced = be.meta_get("grants") == "on"
        detail = {"bundle_sha256": b["sha256"], "project": ps.project, "host": h["host"], "root": h["root"],
                  "head": h["head"], "by": "operator:%s" % by.strip(), "resumed_from": head,
                  "fold_sha256": h["fold_sha256"], "grants": added_grants, "keys": added_keys,
                  "bundle_grants_enforced": bool(h.get("grants_enforced")), "grants_enforced": enforced,
                  "reapplied_redactions": h.get("reapplied_redactions") or [], "local_audit": h["local_audit"]}
        be.audit(_now(), "import", _canon(detail))
        be.commit()
    except BaseException:
        be.rollback()
        raise
    return {"project": ps.project, "imported": h["head"] - head, "head": h["head"], "resumed_from": head,
            "grants": len(added_grants), "keys": added_keys, "grants_enforced": enforced,
            "bundle_grants_enforced": bool(h.get("grants_enforced")), "fold_sha256": h["fold_sha256"],
            "bundle_sha256": b["sha256"]}


# ---- storage P5b: a project or the company log carried back from the server (the relay's `export`) ------------------
def _server_rows(be) -> dict:
    """One consistent read of a project's rows inside a transaction (rolled back: nothing is written)."""
    be.begin()
    try:
        entries = be.entries()
        rows = [(e["seq"], e["id"], e["batch"], e["kind"], e["author"], e["run"], e["at"], _canon(e["body"]))
                for e in entries]
        sources = {e["id"]: be.source_get(e["id"]) or b"" for e in entries if e["kind"] == "source"}
        keys = [tuple(r) for r in be._q("SELECT key, payload, ids FROM keys WHERE tenant_id = %s AND project = %s "
                                        "ORDER BY key", (be.tenant, be.project))]
        audit = tuple(be._one("SELECT count(*), max(seq) FROM audit WHERE tenant_id = %s AND project = %s",
                              (be.tenant, be.project)))
        return {"rows": rows, "sources": sources, "keys": keys, "grants": be.grants(),
                "grants_on": be.meta_get("grants") == "on", "audit": audit}
    finally:
        be.rollback()


def export_project_bundle(ps: _ServerProject, out, *, host: str = "company server") -> dict:
    """The relay CLI's `project export TENANT P --out FILE` (owner login): project P as a project bundle (the format
    of `synthetics project push --out`), for `synthetics project pull P --from FILE` on a host. Redactions are applied
    as on a host (projectpush.redacted); the header's local_audit counts the server's audit rows of P."""
    from . import projectpush
    out = projectpush._out_path(out)
    loc = projectpush.redacted(_server_rows(ps.backend))
    if not loc["entries"]:
        raise ProjectError("nothing_to_export", "project %s of tenant %s has no entries" % (ps.project, ps.backend.tenant))
    return projectpush.write_bundle(out, ps.project, loc, host=host, root="tenant:%s" % ps.backend.tenant)


def export_company_bundle(cs: _ServerCompany, out, *, host: str = "company server") -> dict:
    """The relay CLI's `company export TENANT --out FILE` (owner login): the tenant's company log as a company bundle
    (the format of `roster company push --out`), for `synthetics roster company pull --from FILE` on a host. Roots are
    carried as written; none is listed as unverified (a server root has verified_on, or was imported asserting it)."""
    from . import companypush, projectpush
    out = projectpush._out_path(out)
    raw = _server_rows(cs.backend)
    if not raw["rows"]:
        raise ProjectError("nothing_to_export", "the company log of tenant %s has no entries" % cs.backend.tenant)
    lines = [{"t": "entry", "seq": r[0], "id": r[1], "batch": r[2], "kind": r[3], "author": r[4], "run": r[5],
              "at": r[6], "body": json.loads(r[7])} for r in raw["rows"]]
    presets = [{"seq": x["seq"], "id": x["id"]} for x in lines
               if x["kind"] == "delegation" and x["body"].get("parent") is None and companypush._is_preset(x["body"])]
    grants = [{"t": "grant", "employee": g[0], "mode": g[1], "by": g[2], "at": g[3]} for g in raw["grants"]]
    keys = [{"t": "key", "key": k, "payload": p, "ids": i} for k, p, i in raw["keys"]]
    return companypush.write_bundle(out, lines, grants, keys, host=host, root="tenant:%s" % cs.backend.tenant,
                                    unverified=[], presets=presets,
                                    audit={"count": raw["audit"][0], "last_seq": raw["audit"][1]})


class _Reply(Exception):
    def __init__(self, status: int, code: str, message: str, **detail):
        super().__init__(message)
        self.status, self.code, self.message, self.detail = status, code, message, detail


def _err(code: str, message: str, **detail):
    return _Reply(STATUS.get(code, 400), code, message, **detail)


def _int(query: dict, name: str, default=None, *, lo: int | None = 0):
    raw = query.get(name)
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except (TypeError, ValueError):
        raise _err("bad_request", "%s must be an integer" % name)
    if lo is not None and v < lo:
        raise _err("bad_request", "%s must be >= %d" % (name, lo))
    return v


def _open(conninfo: str, tenant: str, project: str) -> _ServerProject:
    """The serving path's opener: the hook, never creating (projects are made by the owner, D3), with the replies
    it always gave (OSP c3)."""
    try:
        return open_server_project(conninfo, tenant, project, create=False)
    except ProjectError as e:
        if e.code != "bad_project":
            raise
        raise _err("not_found", "no project %s" % project)
    except LookupError as e:
        if not str(e).startswith("unknown_project: "):
            raise
        raise _err("unknown_project", "no project %s" % project)


def _readable(ps: _ServerProject, employee: str) -> None:
    if not ps.may_read(employee):
        raise _err("no_grant", "%s has no read grant on project %s" % (employee, ps.project), need="read")


def _batch(raw) -> list[dict]:
    if not isinstance(raw, list) or not raw:
        raise _err("empty_batch" if raw == [] else "bad_request", "batch must be a non-empty list")
    out = []
    for item in raw:
        if not isinstance(item, dict):
            raise _err("bad_request", "every batch item is an object")
        x = {"kind": item.get("kind"), "body": item.get("body", {})}
        if "bytes_b64" in item:
            try:
                x["bytes"] = base64.b64decode(item["bytes_b64"], validate=True)
            except (binascii.Error, TypeError, ValueError):
                raise _err("bad_request", "bytes_b64 is not base64")
        elif "bytes" in item:
            x["bytes"] = item["bytes"]
        out.append(x)
    return out


def _fence_guard(tenant: str, employee: str, run: str):
    """Inside the append transaction, after ProjectStore's own fence check: the run must be this employee's."""
    def guard(conn):
        row = conn.execute("SELECT employee FROM runs_live WHERE tenant_id = %s AND run = %s",
                           (tenant, run)).fetchone()
        if row is None or row[0] != employee:
            raise ProjectError("run_inactive",
                               "This run is no longer active; stale work cannot modify project memory.", run=run)
    return guard


def _append(ps: _ServerProject, tenant: str, employee: str, body: dict) -> dict:
    if body.get("author") not in (None, employee):
        raise _err("author_mismatch", "the author is the token's employee (%s)" % employee)
    if body.get("operator"):
        raise _err("operator_only", "operator appends are the owner's CLI on the relay, never a token's")
    run = body.get("run")
    key = body.get("key")
    expected = body.get("expected_seq")
    for name, v in (("run", run), ("key", key)):
        if v is not None and not isinstance(v, str):
            raise _err("bad_request", "%s must be a string" % name)
    if expected is not None and (not isinstance(expected, int) or isinstance(expected, bool)):
        raise _err("bad_request", "expected_seq must be an integer")
    fenced = bool(body.get("fenced"))
    guard = _fence_guard(tenant, employee, run) if fenced and run else None
    batch = _batch(body.get("batch"))
    _stamp_via(batch, employee)
    return ps.append(batch, author=employee, run=run, key=key, expected_seq=expected,
                     guard=guard, fence="runs_live" if fenced else None)


def _stamp_via(batch: list[dict], employee: str) -> None:
    """P4 k3(b): every source a token appends (plain or ingest) records the token's employee as capture.via,
    overwriting whatever the client sent. The fold then judges that source on via: never a human-role source.
    Only the owner's CLI (operator appends on the relay, D3) writes sources without it."""
    for item in batch:
        if item["kind"] == "source" and isinstance(item["body"], dict):
            cap = item["body"].get("capture")
            if cap is None:
                cap = item["body"]["capture"] = {}
            if not isinstance(cap, dict):
                raise _err("bad_request", "capture must be an object")
            cap["via"] = employee
            cap.pop("vouched_by", None)  # P4c: only _ingest stamps it, from an owner vouch; never the client's


def active_vouch(conninfo: str, tenant: str, project: str, employee: str) -> str | None:
    """P4c: the id of the owner's active vouch for ``employee`` in ``project``, or None (also when the tenant has no
    company log). Read from the company log's own rows when the capture is appended."""
    try:
        cs = open_company(conninfo, tenant)
    except LookupError:
        return None
    try:
        for vid, v in cs.state()["vouches"].items():
            if v["project"] == project and v["employee"] == employee:
                return vid
        return None
    finally:
        cs.close()


def _ingest(ps: _ServerProject, employee: str, body: dict, vouch=None) -> dict:
    """P4 k3 (P3a ruling o1): the capture drain of a company-mode home. Only ``source`` items, each from this
    token's own home (origin.home), one source channel per batch. The author is ``ingest:<source>`` as on one box,
    and ``capture.via`` records the employee whose token claimed it. The token's employee needs a write grant,
    checked inside the append transaction. The key, if any, is this employee's own capture key."""
    if body.get("operator") or body.get("author") is not None or body.get("run") is not None \
            or body.get("fenced") or body.get("expected_seq") is not None:
        raise _err("bad_ingest", "an ingest append takes only batch and key")
    batch = _batch(body.get("batch"))
    sources = set()
    for item in batch:
        if item["kind"] != "source" or not isinstance(item["body"], dict):
            raise _err("bad_ingest", "an ingest batch holds source items only")
        origin = item["body"].get("origin")
        if not isinstance(origin, dict) or origin.get("home") != employee:
            raise _err("ingest_home_mismatch", "a capture comes from the token's own home (%s)" % employee)
        sources.add(origin.get("source") if origin.get("source") is not None else "")
        if not isinstance(item["body"].get("capture", {}), dict):
            raise _err("bad_ingest", "capture must be an object")
    _stamp_via(batch, employee)
    if len(sources) != 1:
        raise _err("bad_ingest", "one source channel per ingest batch")
    source = sources.pop()
    if not isinstance(source, str) or len(source) > INGEST_SOURCE_MAX or any(ord(c) < 32 for c in source):
        raise _err("bad_ingest", "origin.source must be a short printable string")
    key = body.get("key")
    if key is not None and (not isinstance(key, str) or not key.startswith("capture:%s:" % employee)):
        raise _err("bad_ingest", "an ingest key is this employee's capture key (capture:%s:...)" % employee)

    def guard(conn):
        ps._check_grant(ps.backend, employee, "write")
        # P4c (plan r0 v2/v3): inside the append transaction, an authenticated capture claiming role human from an
        # employee the owner vouched for in this project gets capture.vouched_by = that vouch's id. Permanent: a
        # later unvouch stops future stamps only (redact is the remedy for past sources).
        wanted = [item for item in batch if item["body"].get("origin", {}).get("role") == "human"
                  and item["body"]["origin"].get("auth")]
        vid = vouch() if wanted and vouch is not None else None
        if vid:
            for item in wanted:
                item["body"]["capture"]["vouched_by"] = vid

    return ps.append(batch, author="ingest:" + source, key=key, operator=True, guard=guard)


def _entries_page(ps: _ServerProject, after: int, limit: int) -> list[dict]:
    """P4 k2: export lines as log.jsonl has them, source bytes included ("" once redacted), so a host mirror can
    be rebuilt from the server alone."""
    out, size = [], 0
    for e in ps.backend.entries_after(after, limit):
        if e["kind"] == "source":
            data = ps.backend.source_get(e["id"]) or b""
            if out and size + len(data) > ENTRIES_PAGE_BYTES:
                break
            size += len(data)
            e["bytes"] = data.decode("utf-8")
        out.append(e)
    return out


def _project_route(conninfo, tenant, employee, method, project, action, query, body):
    ps = _open(conninfo, tenant, project)
    try:
        if action == "":
            if method != "GET":
                raise _err("method_not_allowed", "GET only")
            who = query.get("employee") or employee
            if who != employee:
                _readable(ps, employee)  # another member's grant is visible to a reader only
            out = {"project": project, "grants_enforced": ps.grants_enforced(), "employee": who,
                   "grant_mode": ps.grant_mode(who), "may_read": ps.may_read(who)}
            if ps.may_read(employee):  # the project's activity is a read: the same check as every other route
                out.update(head_seq=ps.head_seq(), last_at=ps.last_at())
            return out
        if action == "append":
            if method != "POST":
                raise _err("method_not_allowed", "POST only")
            body = body if isinstance(body, dict) else {}
            if body.get("ingest"):
                return _ingest(ps, employee, body,
                               vouch=lambda: active_vouch(conninfo, tenant, project, employee))
            return _append(ps, tenant, employee, body)
        if method != "GET":
            raise _err("method_not_allowed", "GET only")
        _readable(ps, employee)
        if action == "state":
            return ps.state(_int(query, "as_of"))
        if action == "entries":
            after = _int(query, "after", 0)
            limit = min(_int(query, "limit", ENTRIES_PAGE_MAX, lo=1), ENTRIES_PAGE_MAX)
            return {"entries": _entries_page(ps, after, limit), "head_seq": ps.head_seq()}
        if action == "get":
            ref = query.get("ref")
            if not ref:
                raise _err("bad_request", "ref is required")
            kw = {k: _int(query, k) for k in GET_KEYS if query.get(k) not in (None, "")}
            if query.get("part"):
                kw["part"] = query["part"]
            return ps.get(ref, **kw)
        if action == "search":
            kw = {k: query[k] for k in ("kind", "status") if query.get(k)}
            for k in ("limit", "as_of"):
                if query.get(k) not in (None, ""):
                    kw[k] = _int(query, k)
            return ps.search(query.get("query") or "", **kw)
        if action == "quote":
            if not query.get("id"):
                raise _err("bad_request", "id is required")
            return ps.quote_chunk(query["id"], _int(query, "cursor", 0))
        raise _err("unknown_route", "no route %s" % action)
    finally:
        ps.close()


def _company_append(cs: _ServerCompany, tenant: str, employee: str, body: dict) -> dict:
    if body.get("ingest"):
        raise _err("bad_request", "the company log takes no capture")
    if body.get("author") not in (None, employee):
        raise _err("author_mismatch", "the author is the token's employee (%s)" % employee)
    if body.get("operator"):
        raise _err("operator_only", "owner writes to the company log are the relay CLI's, never a token's")
    run = body.get("run")
    if not run or not isinstance(run, str) or not body.get("fenced"):
        raise _err("run_required", "a company log write is a session's: a fenced append naming its run")
    key = body.get("key")
    if key is not None and not isinstance(key, str):
        raise _err("bad_request", "key must be a string")
    expected = body.get("expected_seq")
    if expected is not None and (not isinstance(expected, int) or isinstance(expected, bool)):
        raise _err("bad_request", "expected_seq must be an integer")
    batch = _batch(body.get("batch"))
    return cs.append(batch, author=employee, run=run, key=key, expected_seq=expected,
                     guard=_fence_guard(tenant, employee, run), fence="runs_live")


# ---- storage P4b2: warrants on the company server (ruling b4; b5 replaced by ruling A, event-edb0b446) ---------------
# The server only re-checks a host's warrant (POST /v1/company/recheck). It never writes a grant, a revoke or a
# redaction for a token: relay_app has no write on grants and no UPDATE or DELETE anywhere (projectstore/postgres.py),
# so in company mode only the owner's relay CLI changes access. There are no grant/revoke/redact routes; the host
# refuses a session's delegated grant or redaction before anything is written (authority.company_owner_only).


def _server_fold(be) -> dict:
    """The company fold read on ``be``'s connection, inside its open transaction. No preset is in it: the server's
    log refuses an owner_setup preset root, even from the owner (b3)."""
    from .roster import company_fold
    rows = be._q("SELECT seq, id, batch, kind, author, run, at, body FROM entries WHERE tenant_id = %s AND "
                 "project = 'company' ORDER BY seq", (be.tenant,))
    return company_fold([{"seq": r[0], "id": r[1], "batch": r[2], "kind": r[3], "author": r[4], "run": r[5],
                          "at": r[6], "body": json.loads(r[7])} for r in rows])


def _company_head(be) -> int:
    row = be._one("SELECT head_seq FROM projects WHERE tenant_id = %s AND name = 'company' FOR SHARE", (be.tenant,))
    if row is None:
        raise _err("unknown_project", "no company log for this tenant")
    return int(row[0])


def _live_run(be, employee: str, run) -> None:
    if not isinstance(run, str) or not run:
        raise _err("bad_request", "warrant.run is required")
    status = be.fence_run_status(run)  # FOR SHARE: the run's end waits for this transaction
    owner = be._one("SELECT employee FROM runs_live WHERE tenant_id = %s AND run = %s", (be.tenant, run))
    if status != "running" or owner is None or owner[0] != employee:
        raise ProjectError("run_inactive", "run %s is not a live run of %s" % (run, employee), run=run)


def _recheck(cs: _ServerCompany, employee: str, body: dict) -> dict:
    """b4: POST /v1/company/recheck {run, chain, action}. In one transaction on the company log (its row locked FOR
    SHARE, so a company append waits): the run is the token's and live; every chain delegation is active in the
    server's fold; chain[0] is the token's, holds the action, and chain[1] is its parent (if it has one).
    Returns {ok: true, head_seq}."""
    run, chain, action = body.get("run"), body.get("chain"), body.get("action")
    if not isinstance(chain, list) or not 1 <= len(chain) <= 2 or not all(isinstance(c, str) and c for c in chain):
        raise _err("bad_request", "chain is a list of one or two delegation ids")
    if not isinstance(action, str) or not action:
        raise _err("bad_request", "action is required")
    be = cs.backend
    be.conn.execute("BEGIN")
    try:
        be._set_tenant()
        head = _company_head(be)
        _live_run(be, employee, run)
        fold = _server_fold(be)
        for c in chain:
            if c not in fold["delegations"]:
                raise ProjectError("delegation_retracted", "delegation %s is not active on the company server" % c,
                                   delegation=c)
        d = fold["delegations"][chain[0]]
        if d["grantee"] != employee or action not in d["actions"]:
            raise ProjectError("not_delegated", "delegation %s does not give %s to %s" % (chain[0], action, employee))
        parent = d.get("parent")
        if (parent is None) != (len(chain) == 1) or (parent is not None and chain[1] != parent):
            raise ProjectError("not_delegated", "the chain does not match delegation %s's parent" % chain[0])
        be.conn.execute("COMMIT")
    except BaseException:
        be.conn.execute("ROLLBACK")
        raise
    return {"ok": True, "head_seq": head}


def _company_route(conninfo, tenant, employee, method, action, query, body):
    try:
        cs = open_company(conninfo, tenant)
    except LookupError as e:
        raise _err("unknown_project", str(e).replace("unknown_project: ", "", 1))
    try:
        if action == "":
            if method != "GET":
                raise _err("method_not_allowed", "GET only")
            out = {"project": "company", "grants_enforced": True, "employee": employee,
                   "grant_mode": cs.grant_mode(employee), "may_read": cs.may_read(employee)}
            if out["may_read"]:  # P4c (low finding): the read rule is _ServerCompany.may_read, asked on every read
                out.update(head_seq=cs.head_seq(), last_at=cs.last_at())
            return out
        if action == "append":
            if method != "POST":
                raise _err("method_not_allowed", "POST only")
            return _company_append(cs, tenant, employee, body if isinstance(body, dict) else {})
        if action == "recheck":
            if method != "POST":
                raise _err("method_not_allowed", "POST only")
            return _recheck(cs, employee, body if isinstance(body, dict) else {})
        if method != "GET":
            raise _err("method_not_allowed", "GET only")
        _readable(cs, employee)
        if action == "state":
            return cs.state(_int(query, "as_of"))
        if action == "entries":
            after = _int(query, "after", 0)
            limit = min(_int(query, "limit", ENTRIES_PAGE_MAX, lo=1), ENTRIES_PAGE_MAX)
            return {"entries": cs.backend.entries_after(after, limit), "head_seq": cs.head_seq()}
        raise _err("unknown_route", "no route company/%s" % action)
    finally:
        cs.close()


def _runs_route(conninfo, tenant, employee, method, action, body):
    if method != "POST":
        raise _err("method_not_allowed", "POST only")
    body = body if isinstance(body, dict) else {}
    run = body.get("run")
    if not isinstance(run, str) or not run:
        raise _err("bad_request", "run is required")
    with pg.PostgresRunRegister(conninfo, tenant) as reg:
        if action == "start":
            return reg.start(employee, run, str(body.get("host") or "")[:200])
        if action == "renew":
            return reg.renew(employee, run)
        if action == "end":
            return reg.end(employee, run)
    raise _err("unknown_route", "no route runs/%s" % action)


def _list(conninfo, tenant, employee) -> dict:
    with pg.PostgresRunRegister(conninfo, tenant) as reg:
        rows = reg._q("SELECT name, head_seq, redact_gen FROM projects WHERE tenant_id = %s ORDER BY name",
                      (tenant,))
        co_last = reg._q("SELECT at FROM entries WHERE tenant_id = %s AND project = 'company' ORDER BY seq DESC "
                         "LIMIT 1", (tenant,)) if any(r[0] == "company" for r in rows) else []
    out, heads = [], {}
    for name, head, gen in rows:
        if name == "company":  # P4b1 (b1): every token of the tenant reads the company log; never a "project"
            heads["company"] = {"head_seq": int(head), "redact_gen": int(gen),
                                "last_at": co_last[0][0] if co_last else None}
            continue
        ps = _open(conninfo, tenant, name)
        try:
            if ps.may_read(employee):
                out.append(name)
                # k1: head and redact_gen from one row read; a redaction after it shows on the next poll.
                heads[name] = {"head_seq": int(head), "redact_gen": int(gen), "last_at": ps.last_at()}
        finally:
            ps.close()
    return {"projects": out, "heads": heads}


def dispatch(conninfo: str, tenant: str, employee: str, method: str, path: str, query: dict | None = None,
             body=None) -> tuple[int, dict]:
    """Serve one request for ``employee`` of ``tenant`` (both from the token). Never raises for a caller's
    mistake: every refusal is a (status, {"error": ...}) pair. A database that is down raises (the relay's 5xx)."""
    query = query or {}
    if not tenant or not employee:
        return 401, {"error": "unauthorized", "message": "no tenant or employee"}
    parts = path.strip("/").split("/")
    try:
        if parts[:2] == ["v1", "project"]:
            if len(parts) == 2:
                if method != "GET":
                    raise _err("method_not_allowed", "GET only")
                return 200, _list(conninfo, tenant, employee)
            if len(parts) in (3, 4):
                return 200, _project_route(conninfo, tenant, employee, method, parts[2],
                                           parts[3] if len(parts) == 4 else "", query, body)
        if parts[:2] == ["v1", "company"] and len(parts) in (2, 3):
            return 200, _company_route(conninfo, tenant, employee, method, parts[2] if len(parts) == 3 else "",
                                       query, body)
        if parts[:2] == ["v1", "runs"] and len(parts) == 3:
            return 200, _runs_route(conninfo, tenant, employee, method, parts[2], body)
        raise _err("unknown_route", "no route %s" % path)
    except _Reply as r:
        return r.status, {"error": r.code, "message": r.message, **r.detail}
    except pg.RunError as e:
        return STATUS.get(e.code, 400), {"error": e.code, "message": e.message}
    except ProjectError as e:
        text = str(e)
        if text.startswith(e.code + ": "):
            text = text[len(e.code) + 2:]
        return STATUS.get(e.code, 400), {"error": e.code, "message": text, **e.detail}
    except LookupError as e:
        return 404, {"error": "unknown_project", "message": str(e)}
