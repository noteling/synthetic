"""Company mode for project memory (storage P3a, P0 r0 3.1/3.4): the engine side of the relay's /v1/project routes.

A home is in company mode when it has ``company.json`` (owner-only, 0600), opt in per home (ruling D6):

    {"server": "https://relay.example", "tenant": "acme", "token_file": "/abs/path/or/home-relative"}

The token file is owner-only too and holds the relay token of this home's employee; the token is read from it, never
from company.json, and never appears in an error, a log line, a run record or a memory (G3). The server is https;
plain http only to a loopback host (tests). Certificates are checked as urllib does by default.

``capture.open_project`` returns a ``RemoteProject`` in company mode and the local ``ProjectStore`` otherwise. A
RemoteProject has the public methods the engine's callers use, each one HTTPS call (projectservice.py is the server
side of the same contract). Access is decided by the server only (p6). Once company.json exists nothing falls back
to the local project files (G1): a server that is down or refuses gives ``project_unreachable`` or its own error
code, never a silent local write that would split the log in two. Operator actions (grant, revoke, redaction,
export, import) are the owner's CLI on the relay (D3) and are refused here.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import stat
from pathlib import Path
from urllib import parse as urlparse

from .projects import ProjectError

CONFIG_FILE = "company.json"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
TIMEOUT = 15.0  # seconds per call
TOKEN_MAX = 4096


class CompanyConfigError(ProjectError):
    def __init__(self, message: str, code: str = "company_config"):
        super().__init__(code, message)


class Unreachable(Exception):
    """The server could not be reached or answered 5xx. The text never carries the token."""


class TimedOut(Unreachable):
    """Corp deploy CD4: the server did not answer within the timeout (connect or read). Callers that only know
    Unreachable keep treating it as project_unreachable; `company join` and doctor name it server_timeout."""


def _private(path: Path, what: str) -> None:
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise CompanyConfigError("%s is not a regular file" % what)
    if st.st_mode & 0o077:
        raise CompanyConfigError("%s is readable by group or others (mode %o); chmod 600 it" %
                                 (what, stat.S_IMODE(st.st_mode)))


def check_server(server) -> str:
    if not isinstance(server, str) or not server:
        raise CompanyConfigError("company.json needs a server URL")
    parts = urlparse.urlsplit(server)
    if parts.scheme == "https" and parts.hostname:
        return server.rstrip("/")
    if parts.scheme == "http" and parts.hostname in LOCAL_HOSTS:
        return server.rstrip("/")
    raise CompanyConfigError("server must be an https URL (http only for localhost)")


class CompanyConfig:
    __slots__ = ("server", "tenant", "token_file", "_token")

    def __init__(self, server: str, tenant: str, token_file: Path, token: str):
        self.server, self.tenant, self.token_file, self._token = server, tenant, token_file, token

    def __repr__(self):  # never the token
        return "<CompanyConfig %s tenant=%s>" % (self.server, self.tenant)

    @property
    def host(self) -> str:
        return urlparse.urlsplit(self.server).hostname or "?"

    def auth_header(self) -> str:
        return "Bearer " + self._token


def config_path(home) -> Path:
    return Path(home) / CONFIG_FILE


def is_company(home) -> bool:
    """Company mode is chosen by the file being there, nothing else (a broken file is still company mode: G1)."""
    return os.path.lexists(config_path(home))


def load_config(home, *, check_migrated: bool = True) -> CompanyConfig | None:
    """The home's company config, or None in single-box mode. A file that is there but unsafe or malformed raises
    CompanyConfigError: it never means "single box". ``check_migrated=False`` is for `roster company push
    --confirm` only (storage P4d), the one step that runs while the local company log is still in place."""
    path = config_path(home)
    if not os.path.lexists(path):
        return None
    _private(path, CONFIG_FILE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CompanyConfigError("company.json is not readable JSON")
    if not isinstance(data, dict):
        raise CompanyConfigError("company.json must be an object")
    server = check_server(data.get("server"))
    tenant = data.get("tenant")
    if not isinstance(tenant, str) or not tenant:
        raise CompanyConfigError("company.json needs a tenant")
    raw = data.get("token_file")
    if not isinstance(raw, str) or not raw:
        raise CompanyConfigError("company.json needs a token_file")
    token_file = Path(raw) if os.path.isabs(raw) else Path(home) / raw
    if not token_file.exists():
        raise CompanyConfigError("token_file does not exist")
    _private(token_file, "token_file")
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise CompanyConfigError("token_file is not readable")
    if not token or len(token) > TOKEN_MAX or any(c.isspace() for c in token):
        raise CompanyConfigError("token_file holds no usable token")
    if check_migrated:
        _check_migrated(home)
    return CompanyConfig(server, tenant, token_file, token)


def _check_migrated(home) -> None:
    """Storage P4b1 (ruling b7): in company mode the company log lives on the server, and a home reads only its
    mirror. A host whose <root>/company/memory.sqlite3 holds entries is never put in company mode (its roster would
    silently be empty) until the owner carries the log there with `roster company push` (storage P4d), which
    renames the file aside. A missing file, or one with no entries (a fresh company setup), is fine.
    Storage P5a (b7 widened): the same holds for every <root>/projects/<p>/memory.sqlite3 (company mode reads project
    memory from the server only). The projects are named first: the company log goes last."""
    from .projectpush import push_commands, unpushed
    from .projects import ProjectError
    try:
        left = unpushed(Path(home).parent)
    except ProjectError as exc:
        raise CompanyConfigError(str(exc), "projects_unmigrated")
    if left:
        raise CompanyConfigError(
            "this host has project logs that are not on the company server; company mode would read them empty. "
            "Carry each there (storage P5a, the owner), then the company log: %s. Or remove company.json to stay "
            "single-box." % "; ".join("%s (%d %s): %s" % (n, c, "entry" if c == 1 else "entries", push_commands(n))
                                     for n, c in left), "projects_unmigrated")
    path = Path(home).parent / "company" / "memory.sqlite3"
    if not path.is_file():
        return
    from .sqlro import connect_ro
    try:
        conn = connect_ro(path)
        try:
            n = conn.execute("SELECT count(*) FROM entries").fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - unreadable is not "empty": refuse, never guess
        if "no such table" in str(exc):
            return
        raise CompanyConfigError("this host's company log %s could not be read (%s); company mode needs to know "
                                 "it is empty" % (path, type(exc).__name__), "company_unmigrated")
    if n:
        raise CompanyConfigError(
            "this host's company log %s has %d %s that are not on the company server; company mode would read an "
            "empty roster. Carry it there (storage P4d, the owner): `synthetics roster company push --out FILE`, "
            "then `relay company import TENANT FILE --by NAME`, then `synthetics roster company push --confirm "
            "FILE`. Or remove company.json to stay single-box." %
            (path, n, "entry" if n == 1 else "entries"), "company_unmigrated")


# ---- transport ------------------------------------------------------------------------------------------------
def urllib_transport(method: str, url: str, headers: dict, data: bytes | None, timeout: float):
    """One HTTP call: (status, body bytes). urlopen's default context checks certificates (G3)."""
    from urllib import error as urlerror, request as urlrequest  # Lazy: they load http.client and ssl.
    req = urlrequest.Request(url, data=data, method=method, headers=headers)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urlerror.HTTPError as exc:
        try:
            body = exc.read()
        except OSError:
            body = b""
        return exc.code, body
    except (urlerror.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, socket.timeout):  # TimeoutError on 3.10+, socket.timeout on 3.9
            raise TimedOut(type(reason).__name__)
        raise Unreachable(type(reason).__name__)


def call(config: CompanyConfig, method: str, path: str, *, query: dict | None = None, body=None,
         transport=None, timeout: float = TIMEOUT) -> dict:
    """Call one route. Returns the JSON object of a 2xx answer; raises ProjectError (the server's code, or
    project_unreachable for a network failure or 5xx) or LookupError(unknown_project)."""
    url = config.server + path
    if query:
        url += "?" + urlparse.urlencode({k: v for k, v in query.items() if v is not None})
    headers = {"Authorization": config.auth_header(), "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body, sort_keys=True).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        status, raw = (transport or urllib_transport)(method, url, headers, data, timeout)
    except Unreachable as exc:
        raise ProjectError("project_unreachable", "the project server %s could not be reached (%s); nothing "
                           "was written locally" % (config.host, exc))
    try:
        payload = json.loads((raw or b"null").decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        payload = None
    if 200 <= status < 300 and isinstance(payload, dict):
        return payload
    if status >= 500 or status == 429 or not isinstance(payload, dict) or "error" not in payload:
        raise ProjectError("project_unreachable", "the project server %s answered %d; nothing was written "
                           "locally" % (config.host, status))
    detail = {k: v for k, v in payload.items() if k not in ("error", "message")}
    code = str(payload["error"])
    if code == "unknown_project":
        raise LookupError("unknown_project: %s" % payload.get("message", ""))
    if code == "unauthorized" or status == 401:
        raise ProjectError("project_unauthorized", "the project server refused this home's token")
    raise ProjectError(code, str(payload.get("message", "")), **detail)


def _wire_item(item: dict) -> dict:
    x = {"kind": item.get("kind"), "body": item.get("body", {})}
    if "bytes" in item:
        b = item["bytes"]
        if isinstance(b, str):
            x["bytes"] = b
        else:
            x["bytes_b64"] = base64.b64encode(bytes(b)).decode("ascii")
    return x


def project_list(config: CompanyConfig, transport=None, timeout: float = TIMEOUT) -> dict:
    """The list route (P4 k1): {"projects": [readable names], "heads": {name: {head_seq, redact_gen, last_at}}}."""
    out = call(config, "GET", "/v1/project", transport=transport, timeout=timeout)
    heads = out.get("heads")
    return {"projects": list(out.get("projects") or []), "heads": heads if isinstance(heads, dict) else {}}


def project_names(config: CompanyConfig, transport=None) -> list[str]:
    """Projects this employee may read, as the server says."""
    return project_list(config, transport)["projects"]


class RemoteProject:
    """One project of the company server, with the read and append methods of ProjectStore the engine uses."""

    def __init__(self, config: CompanyConfig, project: str, *, me: str, transport=None, timeout: float = TIMEOUT):
        self.config = config
        self.project = project
        self.me = me
        self._transport = transport
        self._timeout = timeout

    def __repr__(self):
        return "<RemoteProject %s/%s>" % (self.config.host, self.project)

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _call(self, method: str, action: str = "", query: dict | None = None, body=None) -> dict:
        path = "/v1/project/" + urlparse.quote(self.project, safe="") + ("/" + action if action else "")
        return call(self.config, method, path, query=query, body=body, transport=self._transport,
                    timeout=self._timeout)

    # ---- reads ------------------------------------------------------------------------------------------------
    def meta(self, employee: str | None = None) -> dict:
        return self._call("GET", "", {"employee": employee} if employee and employee != self.me else None)

    def _activity(self) -> dict:
        meta = self.meta()
        if "head_seq" not in meta:  # the server shows a project's activity to readers only
            raise ProjectError("no_grant", "%s has no read grant on project %s" % (self.me, self.project))
        return meta

    def head_seq(self) -> int:
        return int(self._activity()["head_seq"])

    def last_at(self) -> str | None:
        return self._activity().get("last_at")

    def grants_enforced(self, db=None) -> bool:
        return bool(self.meta().get("grants_enforced"))

    def grant_mode(self, employee: str) -> str | None:
        return self.meta(employee).get("grant_mode")

    def may_read(self, employee: str) -> bool:
        try:
            return bool(self.meta(employee).get("may_read"))
        except ProjectError as exc:
            if exc.code == "no_grant":  # asking about another member without a read grant ourselves
                return False
            raise

    def state(self, as_of: int | None = None) -> dict:
        return self._call("GET", "state", {"as_of": as_of})

    def entries(self, as_of: int | None = None) -> list[dict]:
        return self.entries_after(0, as_of=as_of)

    def entries_after(self, after: int, as_of: int | None = None, *, with_bytes: bool = False) -> list[dict]:
        """Entries with seq > ``after`` (P4: the board scan and the mirror read only what is new), as
        ProjectStore.entries gives them. ``with_bytes``: a source line keeps its bytes, as in log.jsonl (mirror)."""
        out: list[dict] = []
        while True:
            page = self._call("GET", "entries", {"after": after})
            rows = page.get("entries") or []
            for e in rows:
                if as_of is not None and e["seq"] > as_of:
                    return out
                if not with_bytes:
                    e.pop("bytes", None)
                out.append(e)
            if not rows:
                return out
            after = rows[-1]["seq"]
            if after >= int(page.get("head_seq") or 0):
                return out

    def get(self, ref: str, *, history: int = 5, cursor: int = 0, part: str | None = None,
            as_of: int | None = None) -> dict:
        return self._call("GET", "get", {"ref": ref, "history": history, "cursor": cursor, "part": part,
                                         "as_of": as_of})

    def search(self, query: str, *, kind: str | None = None, status: str | None = None, limit: int = 10,
               as_of: int | None = None) -> dict:
        return self._call("GET", "search", {"query": query, "kind": kind, "status": status, "limit": limit,
                                            "as_of": as_of})

    def quote_chunk(self, entry_id: str, cursor: int = 0) -> dict:
        return self._call("GET", "quote", {"id": entry_id, "cursor": cursor})

    # ---- append -----------------------------------------------------------------------------------------------
    def append(self, batch: list[dict], *, author: str, run: str | None = None, key: str | None = None,
               operator: bool = False, expected_seq: int | None = None, guard=None, fence=None,
               warrant: dict | None = None) -> dict:
        """``fence`` (the caller's Store path on one box) only says "fenced" here: the server checks ``run`` in its
        run register (p2). The author is the token's employee; the server refuses any other."""
        if author != self.me:
            raise ProjectError("author_mismatch", "in company mode the author is this home's employee (%s)" % self.me)
        if guard is not None or warrant is not None:
            raise ProjectError("company_unsupported", "warrants and guards are not available in company mode yet")
        if operator:
            raise ProjectError("operator_only", "operator appends are the owner's CLI on the relay in company mode")
        if not batch:
            raise ProjectError("empty_batch", "batch has no entries")
        body = {"batch": [_wire_item(i) for i in batch], "run": run, "key": key, "expected_seq": expected_seq,
                "fenced": fence is not None}
        return self._call("POST", "append", body=body)

    def ingest(self, batch: list[dict], *, key: str | None = None) -> dict:
        """The capture drain's append (P4 k3): source items from this home; the server sets the ingest author."""
        if not batch:
            raise ProjectError("empty_batch", "batch has no entries")
        return self._call("POST", "append", body={"batch": [_wire_item(i) for i in batch], "key": key,
                                                  "ingest": True})

    # ---- operator actions: the owner's CLI on the relay (D3) ------------------------------------------------
    def _operator(self, *args, **kwargs):
        raise ProjectError("operator_only", "company mode: the owner runs this on the relay, not on a home")

    # P4b2 ruling A (event-edb0b446): grant, revoke and redact stay the owner's relay CLI (D3), for a session too:
    # the host refuses a delegated one before this (authority.company_owner_only); no warrant reaches a server route.
    grant = revoke = redact = export = rebuild_export = view = write_view = grants = _operator

    @property
    def db(self):
        raise ProjectError("company_unsupported", "a remote project has no local database")


class RemoteCompany(RemoteProject):
    """Storage P4b1 (ruling b1): the company log on the company server, /v1/company. Every token of the tenant reads
    it; a write is a session's (the token's employee, a run held in runs_live, the company write grant: checked by
    the server). Owner writes are the relay CLI's (`company append`, `company append-root`). P4b2: warrants on
    local writes are re-checked here (recheck); grants stay the owner's (ruling A). Hosts read it through the
    drain's mirror (roster.company_state_for_home), and the drain renders it."""

    def __init__(self, config: CompanyConfig, *, me: str, transport=None, timeout: float = TIMEOUT):
        super().__init__(config, "company", me=me, transport=transport, timeout=timeout)

    def __repr__(self):
        return "<RemoteCompany %s>" % self.config.host

    def _call(self, method: str, action: str = "", query: dict | None = None, body=None) -> dict:
        return call(self.config, method, "/v1/company" + ("/" + action if action else ""), query=query, body=body,
                    transport=self._transport, timeout=self._timeout)

    def resolve(self, name: str) -> dict:
        from .roster import resolve
        return resolve(self.state(), name)

    def append(self, batch: list[dict], *, author: str, run: str | None = None, key: str | None = None,
               operator: bool = False, expected_seq: int | None = None, guard=None, fence=None,
               warrant: dict | None = None) -> dict:
        if operator:
            raise ProjectError("operator_only", "in company mode the owner writes the company log with the relay "
                               "CLI (`company append` / `company append-root`), not from a host")
        if guard is not None or warrant is not None:
            raise ProjectError("company_unsupported", "a company log append takes no warrant in company mode: a "
                               "session's append is fenced on the server's run register, and only the owner changes "
                               "grants, with the relay CLI")
        if author != self.me:
            raise ProjectError("author_mismatch", "in company mode the author is this home's employee (%s)" % self.me)
        if not run or fence is None:
            raise ProjectError("run_required", "a company log write is a session's: it names its run, fenced on the "
                               "server's run register")
        return super().append(batch, author=author, run=run, key=key, expected_seq=expected_seq, fence=fence)

    def render(self):
        return None  # the drain renders <root>/company/people from the mirror

    def recheck(self, run: str, chain: list, action: str) -> dict:
        """P4b2 (b4): the server re-checks a warrant (run in runs_live, the chain active in its fold and the
        token's, the action in it). {ok: true, head_seq} or a ProjectError with the refusal's code."""
        return self._call("POST", "recheck", body={"run": run, "chain": list(chain), "action": action})
