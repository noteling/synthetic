"""Corp deploy CD4: `synthetics --home H company join` puts a laptop's homes in company mode in one owner step
(plan-cd4 r0, Codex GO 12-12 with rulings f1-f5).

    synthetics --home H company join --server URL --tenant T (--token-file F | --token-dir D) [--all-homes] [--confirm]

Without ``--all-homes`` it joins H only; with it, every home on H's root (a real folder holding state.sqlite3; not
``company``, not a symlink): the set P4e's ``homes_not_ready`` checks. Each home's token is ``--token-file F`` (one
home only; with ``--all-homes`` it is a usage error, f3) or ``D/<employee-id>.token`` from ``--token-dir D``. D must be
a real 0700 directory owned by this user, and every token file a regular 0600 file owned by this user holding one
usable token (the rules of remoteproject.load_config). The token is never printed, logged or put in an error.

Per home: the server is https (http only to a loopback host); GET /v1/health (no token sent) answers ok and its pin
matches this engine (``pin_check``); one authenticated read, GET /v1/project, accepts the token (a 401 is
``token_refused``); GET /v1/company shows whether the company grant is there (shown, never a failure). A home that
already has a company.json naming the same server, tenant and token file is ``unchanged``; a different one is refused
(``company_json_exists``) with the exact path to remove (f2): nothing renames it.

Dry run by default (one line per home, exit 1 if any check fails, nothing written). ``--confirm`` writes company.json
(0600, temp file then rename, token_file absolute) in every home, or in none when any home fails (f1): the failure
lines name every home and what failed, so the owner fixes them in one pass. Join never grants, imports or pushes
(f5): it prints the owner's remaining steps (the push commands of unpushed local logs, IT's grant commands).

Network timeout (Codex 12-12): every call here waits at most NET_TIMEOUT_S, which is longer than the database connect
timeout the relay is told to use (RELAY_DB_CONNECT_TIMEOUT_S, docs/operating.md of the relay). A relay whose database
hangs therefore answers 503 store_unavailable before we give up; a server that never answers ends in
``server_timeout``, never a traceback.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import stat
from pathlib import Path
from urllib import parse as urlparse

from . import __version__, remoteproject
from .projects import ProjectError

NET_TIMEOUT_S = 30.0
RELAY_DB_CONNECT_TIMEOUT_S = 10
HEALTH_PATH = "/v1/health"
TOKEN_SUFFIX = ".token"


class JoinError(ProjectError):
    pass


# ---- homes and tokens ------------------------------------------------------------------------------------------
def homes_of(home, all_homes: bool) -> list[Path]:
    """H alone, or every home on H's root (the folders homes_not_ready checks; never a symlink)."""
    home = Path(home).expanduser()
    if not all_homes:
        return [home]
    out = []
    for d in sorted(home.parent.iterdir()):
        if d.name == "company" or d.is_symlink() or not d.is_dir():
            continue
        if (d / "state.sqlite3").is_file():
            out.append(d)
    return out


def _owned_private(path: Path, what: str, want_dir: bool) -> None:
    st = os.lstat(path)
    if want_dir and not stat.S_ISDIR(st.st_mode):
        raise JoinError("token_dir_unsafe", "%s is not a directory (a symlink is refused)" % what)
    if not want_dir and not stat.S_ISREG(st.st_mode):
        raise JoinError("token_file_unsafe", "%s is not a regular file (a symlink is refused)" % what)
    code = "token_dir_unsafe" if want_dir else "token_file_unsafe"
    if st.st_uid != os.getuid():
        raise JoinError(code, "%s is not owned by this user" % what)
    if st.st_mode & 0o077:
        raise JoinError(code, "%s is reachable by group or others (mode %o); chmod %s it" %
                        (what, stat.S_IMODE(st.st_mode), "700" if want_dir else "600"))


def check_token_dir(token_dir) -> Path:
    d = Path(token_dir).expanduser().absolute()
    if not os.path.lexists(d):
        raise JoinError("token_dir_unsafe", "token dir %s does not exist" % d)
    _owned_private(d, "token dir %s" % d, True)
    return d


def read_token(path: Path) -> str:
    """The token in ``path`` after the mode checks. The text of any error never holds the token."""
    if not os.path.lexists(path):
        raise JoinError("token_missing", "token file %s does not exist" % path)
    _owned_private(path, "token file %s" % path, False)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise JoinError("token_file_unsafe", "token file %s is not readable" % path)
    if not token or len(token) > remoteproject.TOKEN_MAX or any(c.isspace() for c in token):
        raise JoinError("token_unusable", "token file %s holds no usable token" % path)
    return token


# ---- the pin ---------------------------------------------------------------------------------------------------
# The pin's one rule (Codex GO h1, 12-12). The relay's /v1/health lists ``pin_files`` {name: sha256}: the files of
# relay/PROJECTS_PIN. A name is a path relative to ENGINE ROOT, the directory that holds the ``synthetics`` package
# (site-packages, a --target dir, or a checkout): "synthetics/projectlog.py" is engine_root()/synthetics/projectlog.py.
# pinned_differences is the only hash of pinned files: sha256 of the raw bytes, a missing or unreadable file counts as
# a difference (never a skip). The relay's PROJECTS_PIN check calls it too (CD4b), so both sides share one truth.
def pinned_differences(root, files: dict) -> list[str]:
    """Names in ``files`` whose file under ``root`` is missing or whose raw bytes do not hash as listed; sorted."""
    differ = []
    for name in sorted(files):
        try:
            data = Path(root).joinpath(*str(name).split("/")).read_bytes()
        except OSError:
            differ.append(name)
            continue
        if hashlib.sha256(data).hexdigest() != files[name]:
            differ.append(name)
    return differ


def _version_tuple(v):
    """(0, 2, 0) from "0.2.0"; None when it is not a string of dot-separated whole numbers."""
    if not isinstance(v, str):
        return None
    try:
        t = tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return None
    return t if t and all(x >= 0 for x in t) else None


def engine_root() -> Path:
    """ENGINE ROOT: the directory holding this engine's ``synthetics`` package (pin file names are relative to it)."""
    return Path(__file__).resolve().parent.parent


def engine_commit(root: Path | None = None) -> str | None:
    """This engine's git commit when it runs from a checkout (ENGINE ROOT has .git); None when installed."""
    root = root or engine_root()
    if not root.joinpath(".git").exists():
        return None
    import subprocess
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True,
                             timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    commit = out.stdout.strip()
    return commit if out.returncode == 0 and len(commit) == 40 else None


def upgrade_side(mine, theirs, pin) -> str:
    """Which side to upgrade when the pinned files differ, by version as numeric tuples; no direction when either
    side does not parse."""
    a, b = _version_tuple(mine), _version_tuple(theirs)
    if a is None or b is None:
        return "install both from the same release: the versions (%s here, %s on the server) do not compare" % (
            mine, theirs if theirs is not None else "none")
    if a < b:
        return "upgrade this laptop's engine to %s (the server's pin %s)" % (theirs, pin)
    if a > b:
        return "upgrade the relay: it pins engine %s (%s), this laptop runs %s" % (theirs, pin, mine)
    return "reinstall this laptop's engine from release %s (the server's pin %s)" % (theirs, pin)


def pin_check(health: dict, root: Path | None = None) -> None:
    """Raise JoinError unless this engine is the one the server pins: every file of the server's ``pin_files``
    hashes the same under ENGINE ROOT. A server that does not list them cannot be checked: ``pin_unverifiable``,
    which fails closed (there is no flag to skip it)."""
    files = health.get("pin_files")
    pin = health.get("pin") or "?"
    theirs = health.get("engine_version")
    if (not isinstance(files, dict) or not files
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())):
        raise JoinError("pin_unverifiable", "the server's /v1/health lists no pinned engine files (pin %s); this "
                        "engine (%s) cannot check it runs the same code. Upgrade the relay to a release that lists "
                        "them" % (pin, __version__))
    root = root or engine_root()
    differ = pinned_differences(root, files)
    if not differ:
        return
    commit = engine_commit(root)
    mine = __version__ + (" (commit %s)" % commit if commit else "")
    raise JoinError("pin_mismatch", "the server pins engine %s at %s; this laptop runs engine %s and %d pinned "
                    "file(s) differ (%s): %s" % (theirs if theirs is not None else "?", pin, mine, len(differ),
                                                 ", ".join(differ[:3]), upgrade_side(__version__, theirs, pin)))


# ---- network ---------------------------------------------------------------------------------------------------
def _transport_call(transport, method, url, headers, timeout):
    timeout = NET_TIMEOUT_S if timeout is None else timeout
    try:
        return (transport or remoteproject.urllib_transport)(method, url, headers, None, timeout)
    except remoteproject.TimedOut:
        raise JoinError("server_timeout", "%s did not answer within %ss" % (urlparse.urlsplit(url).hostname,
                                                                           timeout))
    except remoteproject.Unreachable as exc:
        raise JoinError("project_unreachable", "%s could not be reached (%s)" % (urlparse.urlsplit(url).hostname,
                                                                                  exc))


def _json(raw):
    try:
        v = json.loads((raw or b"null").decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return v if isinstance(v, dict) else None


def check_health(server: str, transport=None, timeout: float | None = None) -> dict:
    """GET /v1/health without a token. Returns its body when ok and the pin matches; else JoinError."""
    status, raw = _transport_call(transport, "GET", server + HEALTH_PATH, {"Accept": "application/json"}, timeout)
    body = _json(raw)
    if body is None or "ok" not in body:
        raise JoinError("health_missing", "%s has no /v1/health (answered %d): the relay is older than corp deploy "
                        "CD2" % (urlparse.urlsplit(server).hostname, status))
    if status != 200 or body.get("ok") is not True:
        raise JoinError("server_not_ready", "%s /v1/health answered %d: %s" %
                        (urlparse.urlsplit(server).hostname, status, body.get("error") or "not ok"))
    pin_check(body)
    return body


def check_token(config, transport=None, timeout: float | None = None) -> dict:
    """GET /v1/project with the token, then GET /v1/company (the grant is shown, never a failure)."""
    status, raw = _transport_call(transport, "GET", config.server + "/v1/project",
                                  {"Authorization": config.auth_header(), "Accept": "application/json"}, timeout)
    body = _json(raw)
    if status == 401:
        raise JoinError("token_refused", "the server refused this home's token (HTTP 401)")
    if status >= 500 or status == 429:
        raise JoinError("project_unreachable", "the server answered %d" % status)
    if not 200 <= status < 300 or body is None:
        code = str((body or {}).get("error") or "project_unreachable")
        raise JoinError(code, "the server answered %d to the token check" % status)
    grant = None
    try:
        company = remoteproject.call(config, "GET", "/v1/company", transport=transport,
                                     timeout=NET_TIMEOUT_S if timeout is None else timeout)
        grant = company.get("grant_mode")
    except LookupError:
        grant = "no_company_log"
    except ProjectError as exc:
        grant = "unknown (%s)" % exc.code
    return {"projects": list((body or {}).get("projects") or []), "company_grant": grant}


# ---- join ------------------------------------------------------------------------------------------------------
def _wanted(server, tenant, token_path: Path) -> dict:
    return {"server": server, "tenant": tenant, "token_file": str(token_path)}


def _existing(home: Path, wanted: dict) -> str | None:
    """None (no file), "unchanged" (same server, tenant, token file), else raise company_json_exists."""
    path = remoteproject.config_path(home)
    if not os.path.lexists(path):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict):
        raw = data.get("token_file")
        tf = str(raw if not isinstance(raw, str) or os.path.isabs(raw) else home / raw)
        try:
            same = (remoteproject.check_server(data.get("server")) == wanted["server"]
                    and data.get("tenant") == wanted["tenant"] and tf == wanted["token_file"])
        except remoteproject.CompanyConfigError:
            same = False
        if same:
            return "unchanged"
    raise JoinError("company_json_exists", "%s already exists and names another server, tenant or token file; "
                    "nothing replaces it. Remove it on purpose (rm %s), then run join again" % (path, path))


def _write_private(path: Path, data: dict) -> None:
    tmp = path.with_name(".%s.join-%d" % (path.name, os.getpid()))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _remaining_steps(home: Path, tenant: str, rows: list[dict]) -> list[str]:
    """f5: what the owner (and IT) still runs; join runs none of it."""
    steps = []
    try:
        remoteproject._check_migrated(home)
    except remoteproject.CompanyConfigError as exc:
        steps.append("%s: %s" % (exc.code, str(exc).split(": ", 1)[-1]))
    for r in rows:
        if r.get("ok") and r.get("company_grant") in (None, "no_company_log"):
            steps.append("IT, on the relay: `relay company grant %s %s` (no company grant for %s yet)"
                         % (tenant, r["employee"], r["employee"]))
    return steps


def join(home, *, server: str, tenant: str, token_file=None, token_dir=None, all_homes: bool = False,
         confirm: bool = False, transport=None, timeout: float | None = None) -> dict:
    if os.environ.get("SYNTHETICS_SESSION_RUN"):
        raise JoinError("owner_only", "company join is the owner's step and is refused inside an employee session")
    if (token_file is None) == (token_dir is None):
        raise JoinError("usage_error", "give exactly one of --token-file and --token-dir")
    if token_file is not None and all_homes:
        raise JoinError("usage_error", "--token-file names one home's token; with --all-homes use --token-dir D "
                        "holding <employee-id>.token for each home")
    if not isinstance(tenant, str) or not tenant:
        raise JoinError("usage_error", "--tenant is required")
    try:
        server = remoteproject.check_server(server)
    except remoteproject.CompanyConfigError as exc:
        raise JoinError("server_not_https", str(exc).split(": ", 1)[-1])
    home = Path(home).expanduser().absolute()
    if not (home / "state.sqlite3").is_file():
        raise JoinError("home_missing", "%s is not a home (no state.sqlite3)" % home)
    tdir = check_token_dir(token_dir) if token_dir is not None else None
    homes = homes_of(home, all_homes)
    health_error = None
    try:
        check_health(server, transport, timeout)
    except JoinError as exc:
        health_error = exc
    rows = []
    for h in homes:
        from . import authority
        emp = authority.home_identity(h) or h.name
        row = {"home": str(h), "employee": emp, "ok": False}
        rows.append(row)
        errors = []
        token = wanted = state = None
        tpath = Path(token_file).expanduser().absolute() if token_file is not None else tdir / (emp + TOKEN_SUFFIX)
        try:
            token = read_token(tpath)
        except JoinError as exc:
            errors.append(exc)
        wanted = _wanted(server, tenant, tpath)
        try:
            state = _existing(h, wanted)
        except JoinError as exc:
            errors.append(exc)
        if health_error is not None:
            errors.append(health_error)
        elif token is not None:
            try:
                row.update(check_token(remoteproject.CompanyConfig(server, tenant, tpath, token), transport, timeout))
            except JoinError as exc:
                errors.append(exc)
        if errors:  # every problem of this home on its one line, so the owner fixes them in one pass
            row["error"] = errors[0].code
            row["errors"] = [e.code for e in errors]
            row["detail"] = "; ".join("%s: %s" % (e.code, str(e).split(": ", 1)[-1]) for e in errors)
            continue
        row["company_json"] = state or ("write" if confirm else "would write")
        row["_wanted"] = wanted
        row["ok"] = True
    failed = [r for r in rows if not r["ok"]]
    report = {"server": server, "tenant": tenant, "confirm": bool(confirm), "homes": rows, "written": []}
    if failed:
        report["ok"] = False
        report["failed"] = ["%s (%s): %s" % (r["employee"], r["home"], r["detail"]) for r in failed]
        if confirm:
            report["note"] = "nothing was written: every home must pass (all or none)"
    else:
        report["ok"] = True
        if confirm:
            done = []
            try:
                for r in rows:
                    if r["company_json"] == "write":
                        _write_private(remoteproject.config_path(Path(r["home"])), r["_wanted"])
                        done.append(r["home"])
            except BaseException:
                for d in done:  # all or none, also when a write fails part way
                    try:
                        os.unlink(remoteproject.config_path(Path(d)))
                    except FileNotFoundError:
                        pass
                raise
            report["written"] = done
    for r in rows:
        r.pop("_wanted", None)
    report["next_steps"] = _remaining_steps(home, tenant, rows)
    return report


def render(report: dict) -> str:
    lines = []
    for r in report["homes"]:
        if r["ok"]:
            lines.append("ok    %s (%s): company.json %s; company grant: %s" % (
                r["employee"], r["home"], r["company_json"], r.get("company_grant") or "none"))
        else:
            lines.append("FAIL  %s (%s): %s" % (r["employee"], r["home"], r["detail"]))
    if report.get("note"):
        lines.append(report["note"])
    elif not report["confirm"] and report["ok"]:
        lines.append("dry run: nothing written; run again with --confirm")
    for s in report.get("next_steps") or []:
        lines.append("next: " + s)
    return "\n".join(lines) + "\n"


def cli(args, home) -> int:
    try:
        report = join(home, server=args.server, tenant=args.tenant, token_file=args.token_file,
                      token_dir=args.token_dir, all_homes=args.all_homes, confirm=args.confirm)
    except JoinError as exc:
        import sys
        print("synthetics: %s" % exc, file=sys.stderr)
        return 2 if exc.code == "usage_error" else 1
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render(report), end="")
    return 0 if report["ok"] else 1


def add_parser(sub) -> None:
    p = sub.add_parser("company", help="corp deploy CD4: put this laptop's homes in company mode (owner only)")
    cs = p.add_subparsers(dest="company_command", required=True)
    j = cs.add_parser("join", help="check the server, health, pin and token per home; dry run unless --confirm "
                                   "(then company.json 0600 in every home or none)")
    j.add_argument("--server", required=True, help="the relay, https://...")
    j.add_argument("--tenant", required=True)
    g = j.add_mutually_exclusive_group(required=True)
    g.add_argument("--token-file", help="this home's token file (0600); not with --all-homes")
    g.add_argument("--token-dir", help="a 0700 folder holding <employee-id>.token for each home")
    j.add_argument("--all-homes", action="store_true", help="every home on this home's root")
    j.add_argument("--confirm", action="store_true", help="write company.json (all homes or none)")
    j.add_argument("--json", action="store_true")
