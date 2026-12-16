"""M28 "Warrant": delegated authority instead of the blanket "operator" gate.

Actor: ``actor()`` reads SYNTHETICS_SESSION_RUN and SYNTHETICS_HOME (brain.py exports both to every session).
No run -> the owner (host account / desktop). Both set -> that home's identity, provided the run is
``running`` there. Anything else is refused (never a fallback to owner). The target home of a command is
resolved separately and compared by identity and path, never by a --by label.

Authority: ``delegation`` entries in the company log (roster.py). A ROOT cites authenticated human events
(validated here, at write) and can be written only by the owner actor (D1). A CHILD names ``parent`` = a
root, narrows it, and is written from a session holding ``delegation.grant`` under that root plus the
company write grant (fenced on its run). ``require()`` walks child -> parent at use. Access grants,
humans.json operator classification and --by labels are never read here (R1, R3).

Honest limit (design §0): the shell is not sandboxed. A session that strips its environment looks like the
owner. Warrant makes the supported path scoped and audited; it is not an OS boundary.
"""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

HOME_ENV = "SYNTHETICS_HOME"
SESSION_ENV = "SYNTHETICS_SESSION_RUN"

MODES = ("read", "post", "write")
COMPANY_MODES = ("read", "write")
INITIAL_MAX_USD = 150.0  # initial team policy (manager-set), not an owner ceiling (D13); see ceiling()
POLICY_USD = "policy"  # D18: limit.raise max_usd_per_day bounded only by the effective limit.ceiling
MAX_USD = INITIAL_MAX_USD  # kept for callers that predate P1c; use ceiling(state) for the effective value
DURATIONS = ("today", "persistent")
WORKER_OPS_SCOPE = ("install", "start", "stop", "restart", "remove", "kickstart", "*")  # D9a; kickstart = restart

# action -> {scope key: kind}. kinds: "list" (subset; "*" in a parent list covers anything), "homes"
# (canonical home identity IDs, or "employees" = every employee home under the same root), "mode" /
# "company_mode" (rank <=), "usd" (a number <= the limit.ceiling policy, or "policy", D18), "durations" (subset of DURATIONS), "labels" (launchd labels:
# exact, "*" (root only), or a prefix pattern ending in ".*" on a dot boundary, D19).
# D1 ceiling: no owner-only or credential item and nothing about private views is ever in this table.
CATALOGUE = {
    "project.grant": {"projects": "list", "max_mode": "mode"},
    "project.redact": {"projects": "list"},
    "company.grant": {"max_mode": "company_mode"},
    "runtime.request": {"homes": "homes"},
    "worker.manage": {"homes": "homes", "ops": "list"},                       # P1b
    "limit.resume": {"homes": "homes"},                                       # P1b
    "limit.raise": {"homes": "homes", "max_usd_per_day": "usd", "durations": "durations"},  # P1b
    "adapter.manage": {"labels": "labels"},                                   # P1b; D19 prefix patterns
    "kit.run": {"kits": "paths"},                                             # P1b
    "adapter.install": {"labels": "labels", "roots": "paths"},               # P1c-b; D19 prefix patterns
    "meeting.import": {"homes": "homes", "roots": "paths"},                  # #172; roots: exact folders (A2)
    "delegation.grant": {},
    "home.read": {"homes": "homes", "parts": "list"},                        # D2c-2; owner_setup root only (B5)
    "employee.hire": {},                                                      # D2c-3; owner_setup root only (B5)
    "employee.retire": {"homes": "homes"},                                    # D2c-3; owner_setup root only (B5)
}
GRANT = "delegation.grant"
# B3: the parts of another home a home.read may cover. Events (other people's messages), private views and the
# outbox are never readable: parse_scope refuses any other part.
HOME_READ_PARTS = ("memories", "self", "works")
# B5/C5: actions only an owner_setup root (the owner's preset at the terminal) may carry. A root citing human words
# can't carry them, a delegation child can't hold them (no super by copy), and covering() skips any other root.
OWNER_SETUP_ACTIONS = ("home.read", "employee.hire", "employee.retire")

# P1c: company-log ``policy`` names -> the action a session writer must hold (under an active root).
POLICIES = {"limit.ceiling": "limit.raise", "worker.defaults": "worker.manage", "adapter.reviews": "adapter.install",
            "host.rules": "runtime.request"}  # PUB-1 G3: host rules shown to every home's sessions
HOST_RULES_MAX = 8192
# P1c-b: policies where every active entry counts (a list of accepted items), not only the newest.
LIST_POLICIES = ("adapter.reviews",)
NOT_YET = "not yet implemented under delegation"

# Not in the catalogue, with the authority they actually lack (docs/authority.md, D2/D3).
OWNER_ONLY = {
    "usage --all-homes": "cross-employee usage is private to the owner",
    "project import": "recovery-only: rebuilds an empty store from an export",
    "company import": "recovery-only: rebuilds an empty company store from an export",
    "company redact": "the company log has no source bytes; retract instead",
    "company push": "it moves this host's company log to the company server and renames the local file (storage P4d)",
    "project push": "it moves this host's project log to the company server and renames the local file (storage P5a)",
    "project pull": "it loads a project log from a bundle into this host (storage P5b)",
    "company pull": "it loads the company log from a bundle into this host (storage P5b)",
    "project mirror-drain": "it removes other employees' mirror reader markers on this host (storage P4a)",
    "access grant": "not yet implemented under delegation (owned: Vesper backlog, scoped read-only access.grant)",
    "access revoke": "not yet implemented under delegation (owned: Vesper backlog, with access.grant)",
    "zoom-clear": "only the operator may release a Zoom dispatch guard",
    "work --override": "evidence integrity: it closes work without citable evidence",
    "history import": "fabricated provenance: it writes events with chosen senders into a home's record",
    "init": "defines who is human in a new home (humans.json)",
    "upgrade cost-defaults": "it seeds routines and requests worker restarts in every named home (0.2.1 cost defaults)",
    "routine seed": "provisioning (RTN, docs/routines.md); a session re-arms its own routine with routine_rearm",
    "routine cadence": "provisioning (RTN, docs/routines.md); a session re-arms its own routine with routine_rearm",
    "routine restore": "provisioning (RTN, docs/routines.md); a session clears its own quarantine with routine_rearm",
    "routine teardown": "provisioning (RTN, docs/routines.md); a session cannot close a routine",
    "limit raise": "a --date other than today: not yet implemented under delegation (D7). Above the effective "
                   "limit.ceiling or 0 without allow_disable is the team policy refusal exceeds_ceiling (D13, D18-r2)",
    "adapter install": "without adapter.install and a --review listed in `policy adapter.reviews`, or with an "
                       "executable other than /usr/bin/python3 or CLT python3, code outside the delegation's roots "
                       "or files that differ from the reviewed sums: third-party or unreviewed executables stay "
                       "with David (D13); replacing a non-com.synthetics.adapter.* label: not yet implemented "
                       "under delegation",
    "adapter stop": "cuts a channel; delegated adapter ops are start/restart/reinstall only",
    "adapter remove": "cuts a channel; delegated adapter ops are start/restart/reinstall only",
    "profile set": "profile.json is the owner's choice of this employee's role defaults (docs/profiles.md)",
    "profile clear": "profile.json is the owner's choice of this employee's role defaults (docs/profiles.md)",
    "byline set": "attribution.json is the owner's statement of how this employee is attributed (#15 Byline)",
    "byline clear": "attribution.json is the owner's statement of how this employee is attributed (#15 Byline)",
    "appearance set": "appearance.json is the owner's choice of this employee's public meeting appearance",
    "appearance reset": "appearance.json is the owner's choice of this employee's public meeting appearance",
    "countersign grants set": "countersign.json approves fixture clicks without asking: the owner's standing "
                              "consent (#181 s3)",
    "countersign grants clear": "countersign.json approves fixture clicks without asking: the owner's standing "
                                "consent (#181 s3)",
    "act-policy mode": "act-policy.json is the owner's choice of which acts need a question (act policy)",
    "act-policy stop": "act-policy.json is the owner's choice of which acts need a question (act policy)",
    "act-policy hosts": "act-policy.json is the owner's choice of which acts need a question (act policy)",
    "roster delegate (root)": "the owner's judgement that a human's words authorize this scope (D1)",
    "authority preset": "the owner's choice, at the terminal, to give this home's employee every delegable action "
                        "(D2c preset, `synthetics setup --preset super`)",
}
CREDENTIAL = ("channel provision", "channel register", "feed --credential-file", "ingest --credential-file",
              "postern run", "pennant run", "pennant on", "pennant status", "pennant sent", "channel contract",
              "auth backfill", "question-routed")


class AuthorityError(ValueError):
    def __init__(self, code: str, message: str, **detail):
        super().__init__("%s: %s" % (code, message))
        self.code = code
        self.detail = detail


# ---- actor -----------------------------------------------------------------------------------------------

def actor(env=None) -> dict:
    """{owner: True} or {owner: False, id, home, run, store_path}. Raises actor_unverified / run_inactive."""
    env = os.environ if env is None else env
    run, home = env.get(SESSION_ENV) or None, env.get(HOME_ENV) or None
    if not run:
        # Deviation from design §1 (handoff P1a-D1): SYNTHETICS_HOME alone is the CLI's ordinary --home default,
        # set by operators and test helpers, so it does not make a session. A session that unsets its run looks
        # like the owner either way (honest limit, §0).
        return {"owner": True, "id": "owner"}
    if not home:
        raise AuthorityError("actor_unverified", "%s is set but %s is not; a session needs both"
                             % (SESSION_ENV, HOME_ENV))
    path = Path(home).expanduser().resolve()
    db = path / "state.sqlite3"
    if not db.is_file():
        raise AuthorityError("actor_unverified", "%s=%s is not an employee home" % (HOME_ENV, path))
    from .sqlro import connect_ro
    conn = connect_ro(db)
    try:
        row = conn.execute("SELECT data FROM runs WHERE id=?", (run,)).fetchone()
        ident = conn.execute("SELECT data FROM identity LIMIT 1").fetchone()
    finally:
        conn.close()
    if row is None or json.loads(row[0]).get("status") != "running":
        raise AuthorityError("run_inactive", "run %s is not running in %s" % (run, path), run=run)
    if ident is None:
        raise AuthorityError("actor_unverified", "%s has no identity" % path)
    return {"owner": False, "id": json.loads(ident[0])["id"], "home": str(path), "run": run,
            "store_path": str(db)}


def home_identity(home) -> str | None:
    db = Path(home).expanduser().resolve() / "state.sqlite3"
    if not db.is_file():
        return None
    from .sqlro import connect_ro
    conn = connect_ro(db)
    try:
        row = conn.execute("SELECT data FROM identity LIMIT 1").fetchone()
    finally:
        conn.close()
    return json.loads(row[0])["id"] if row else None


# ---- audit -----------------------------------------------------------------------------------------------

def audit(home, action: str, data: dict) -> None:
    """Best effort audit row in a home (the actor's, or the target's for owner/target-side rows)."""
    if not home:
        return
    from .store import Store
    try:
        with Store(Path(home)) as s:
            s.audit_note(action, data.get("delegation") or data.get("what") or data.get("action"), data)
    except Exception:
        pass


# ---- refusal helpers -------------------------------------------------------------------------------------

def owner_only(what: str, env=None) -> dict:
    """Allow only the owner actor; a session (or an unverifiable one) is refused and audited."""
    try:
        a = actor(env)
    except AuthorityError as error:
        raise AuthorityError("owner_only", "%s is owner-only (%s); the caller could not be verified as the "
                             "owner: %s" % (what, OWNER_ONLY.get(what, "credential boundary"), error), what=what)
    if a["owner"]:
        return a
    audit(a["home"], "authority.refused", {"what": what, "code": "owner_only", "run": a["run"], "actor": a["id"]})
    raise AuthorityError("owner_only", "%s is owner-only: %s" % (what, OWNER_ONLY.get(what, "credential boundary")),
                         what=what)


# P4b2 ruling A (Codex, event-edb0b446): in company mode the company database lets only the owner's login change
# grants or redact (relay_app can add to a log but never rewrite it or change who may read it), so a session's
# delegated grant, revoke or redaction is refused on the host before anything is written, naming the owner's command.
RELAY_OWNER = "python -m relay --pg-conninfo-file owner.conninfo "
COMPANY_OWNER_COMMANDS = {
    "project grant": "project grant {tenant} {project} {employee} {mode}",
    "project redact": "project redact {tenant} {project} {entry} --reason REASON",
    "company grant": "company grant {tenant} {employee} {mode}",
    "company revoke": "company revoke {tenant} {employee}",
}


def company_owner_only(a: dict, target_home, what: str, **fields) -> None:
    """Refuse (code company_owner_only, audited) a session's ``what`` when ``target_home`` is in company mode; the
    owner and single-box mode pass. The text says why and gives the owner's relay CLI command to run instead."""
    from . import remoteproject
    if a["owner"] or not remoteproject.is_company(target_home):
        return
    try:
        tenant = remoteproject.load_config(target_home).tenant
    except Exception:
        tenant = "TENANT"
    command = RELAY_OWNER + COMPANY_OWNER_COMMANDS[what].format(tenant=tenant, **fields)
    audit(a["home"], "authority.refused", {"what": what, "code": "company_owner_only", "actor": a["id"],
                                           "run": a["run"], "command": command})
    raise AuthorityError("company_owner_only", "%s: in company mode only the owner changes access. The company "
                         "database lets only the owner's login change grants or redact (the app login can add to a "
                         "log, never rewrite it or change who may read it), so a session cannot do this even with a "
                         "delegation. Ask the owner to run on the relay: %s" % (what, command), command=command)


def credential(what: str, env=None) -> None:
    """C1-C7: refused for any session actor, whatever delegations it holds."""
    try:
        a = actor(env)
    except AuthorityError as error:
        raise AuthorityError("credential_boundary", "%s is refused: %s" % (what, error), what=what)
    if not a["owner"]:
        audit(a["home"], "authority.refused", {"what": what, "code": "credential_boundary", "run": a["run"],
                                               "actor": a["id"]})
        raise AuthorityError("credential_boundary", "%s holds or mints channel credentials and is refused inside "
                             "an employee session (%s is set)" % (what, SESSION_ENV), what=what)


def check_by(a: dict, by: str | None, company: dict | None = None) -> str:
    """R4: for a session actor --by is a display label that must name the actor (or be omitted)."""
    if a["owner"]:
        return by or "operator"
    if by in (None, "", a["id"]):
        return a["id"]
    if company is not None:
        from . import roster
        if roster.resolve(company, by)["id"] == a["id"]:
            return a["id"]
    raise AuthorityError("by_mismatch", "--by %r does not name the session actor %s" % (by, a["id"]),
                         by=by, actor=a["id"])


def exceeds_ceiling(a: dict, usd: float, cap: dict) -> None:
    """D18-r2 (4): a session ``limit raise`` above the effective ``limit.ceiling``, or 0 while it does not set
    allow_disable, is refused under team policy (D13), not as owner-only. Audited in the actor home."""
    if usd == 0:
        why = "0 switches the daily guard off, and the limit.ceiling policy does not set allow_disable"
    else:
        why = "%s exceeds the effective limit.ceiling of %s per day" % (usd, cap["usd"])
    entry = cap.get("entry") or "initial team policy $%s (no policy entry)" % INITIAL_MAX_USD
    audit(a.get("home"), "authority.refused", {"what": "limit raise", "code": "exceeds_ceiling", "run": a.get("run"),
                                               "actor": a.get("id"), "usd": usd, "ceiling": cap["usd"],
                                               "allow_disable": cap["allow_disable"], "entry": cap.get("entry")})
    raise AuthorityError("exceeds_ceiling", "limit raise refused by team policy: %s (limit.ceiling: %s). The manager "
                         "can change it with `authority policy limit.ceiling`." % (why, entry),
                         ceiling=cap["usd"], allow_disable=cap["allow_disable"], entry=cap.get("entry"))


def finite_usd(text) -> float:
    """D18-r2: argparse ``type`` for USD amounts. Refuses NaN and +/-infinity (float() accepts "nan", "inf")."""
    v = float(text)
    if not math.isfinite(v):
        raise ValueError("not a finite number: %r" % (text,))
    return v


def _no_constant(token):
    raise AuthorityError("bad_json", "non-finite JSON number %s is not allowed (D18-r2)" % token)


def strict_json(text: str):
    """D18-r2: json.loads without the NaN / Infinity / -Infinity extensions Python accepts by default."""
    return json.loads(text, parse_constant=_no_constant)


def _finite_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


# ---- scope -----------------------------------------------------------------------------------------------

def parse_policy(body: dict) -> dict:
    """Validate (and normalize in place) a ``policy`` body. Raises AuthorityError(bad_policy)."""
    name = body.get("name")
    reason = body.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise AuthorityError("bad_policy", "a policy entry needs a reason")
    fields = {"limit.ceiling": {"max_usd_per_day", "allow_disable"},
              "worker.defaults": {"allowed_models", "allowed_claude"},
              "adapter.reviews": {"sums_path", "sums_sha256", "review_ref"},
              "host.rules": {"text"}}.get(name)
    if fields is None:
        raise AuthorityError("bad_policy", "unknown policy %r (known: %s)" % (name, ", ".join(sorted(POLICIES))))
    extra = set(body) - fields - {"name", "reason", "context_ref"}
    if extra or fields - set(body):
        raise AuthorityError("bad_policy", "policy %s takes %s (+ name, reason, context_ref?)" % (name, sorted(fields)))
    if name == "limit.ceiling":
        v = body["max_usd_per_day"]
        if v != "none" and (not _finite_number(v) or not v > 0):  # D18-r2: NaN/inf refused
            raise AuthorityError("bad_policy", "limit.ceiling max_usd_per_day must be a finite number > 0 or \"none\"")
        if not isinstance(body["allow_disable"], bool):
            raise AuthorityError("bad_policy", "limit.ceiling allow_disable must be true or false")
    elif name == "host.rules":
        t = body["text"]
        if not isinstance(t, str) or not t.strip():
            raise AuthorityError("bad_policy", "host.rules text must be non-empty")
        if len(t.encode("utf-8")) > HOST_RULES_MAX:
            raise AuthorityError("bad_policy", "host.rules text is limited to %d bytes" % HOST_RULES_MAX)
    elif name == "adapter.reviews":
        sp, sha, ref = body["sums_path"], body["sums_sha256"], body["review_ref"]
        if not isinstance(sp, str) or not os.path.isabs(sp):
            raise AuthorityError("bad_policy", "adapter.reviews sums_path must be an absolute path")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise AuthorityError("bad_policy", "adapter.reviews sums_sha256 must be 64 lowercase hex digits")
        if not isinstance(ref, str) or not ref.strip():
            raise AuthorityError("bad_policy", "adapter.reviews review_ref must name the review record")
        body["sums_path"] = os.path.normpath(sp)
    else:
        for k in ("allowed_models", "allowed_claude"):
            v = body[k]
            if isinstance(v, str):
                v = [v]
            if not isinstance(v, list) or not v or not all(isinstance(x, str) and x.strip() for x in v):
                raise AuthorityError("bad_policy", "worker.defaults %s must be a non-empty list" % k)
            if k == "allowed_claude" and not all(os.path.isabs(x) for x in v):
                raise AuthorityError("bad_policy", "worker.defaults allowed_claude entries must be absolute paths")
            body[k] = sorted(set(v))
    return body


def ceiling(state: dict | None) -> dict:
    """P1c: the effective limit.raise ceiling = the newest active ``policy limit.ceiling``, else the initial
    $150 team policy. {usd: float | None (no ceiling), allow_disable, entry}."""
    pol = (state or {}).get("policies", {}).get("limit.ceiling")
    if not pol:
        return {"usd": INITIAL_MAX_USD, "allow_disable": False, "entry": None}
    v = pol["max_usd_per_day"]
    return {"usd": None if v == "none" else float(v), "allow_disable": bool(pol["allow_disable"]), "entry": pol["id"]}


def worker_defaults(state: dict | None) -> dict | None:
    """P1c (c): the company ``policy worker.defaults`` {allowed_models, allowed_claude, entry}, or None."""
    pol = (state or {}).get("policies", {}).get("worker.defaults")
    if not pol:
        return None
    return {"models": list(pol["allowed_models"]), "claude": list(pol["allowed_claude"]), "entry": pol["id"]}


def adapter_reviews(state: dict | None) -> list[dict]:
    """P1c-b: every active ``policy adapter.reviews`` entry {sums_path, sums_sha256, review_ref, id}; each entry
    accepts one frozen review's SHA256SUMS file (list semantics: retracting an entry removes only that one)."""
    return [dict(v) for v in sorted(((state or {}).get("policy_lists", {}).get("adapter.reviews") or {}).values(),
                                    key=lambda v: v["seq"])]


def owner_allow_lists(root, state: dict | None) -> list[dict]:
    """D15: the allow-lists that owner-installed member workers publish. A member = a registered, non-retired
    employee home directly under the company ``root`` (D8b); its runtime.state.json ``policy`` gives
    {allowed_models, allowed_claude}. A home whose own launch_ops ledger records a delegated worker ``install``
    is not owner-installed and never counts (otherwise a delegated install from worker.defaults would publish
    the defaults and vouch for itself). Read-only; nothing in another home is written."""
    from . import runtime
    from .sqlro import connect_ro
    import sqlite3
    out = []
    people = (state or {}).get("people", {})
    try:
        homes = sorted(p for p in Path(root).expanduser().resolve().iterdir() if p.is_dir())
    except OSError:
        return out
    for home in homes:
        if home.name == "company" or not (home / "state.sqlite3").is_file():
            continue
        try:
            tid = home_identity(home)
        except Exception:
            continue
        person = people.get(tid) if tid else None
        if not person or person.get("kind") != "employee" or person.get("retired"):
            continue
        pol = (runtime.read_state(home) or {}).get("policy") or {}
        models, claudes = pol.get("allowed_models"), pol.get("allowed_claude")
        if not models or not claudes:
            continue
        try:
            conn = connect_ro(home / "state.sqlite3")
            try:
                rows = conn.execute("SELECT data FROM launch_ops").fetchall()
            except sqlite3.OperationalError:
                rows = []  # a home on a pre-D14 schema has no ledger, hence no delegated install
            finally:
                conn.close()
        except sqlite3.Error:
            continue
        if any((json.loads(r[0]) or {}).get("kind") == "worker" and json.loads(r[0]).get("op") == "install"
               for r in rows):
            continue
        out.append({"home": str(home), "id": tid, "models": list(models),
                    "claude": [os.path.realpath(c) for c in claudes]})
    return out


def check_worker_defaults(root, state: dict | None, models, claudes) -> None:
    """D15: every model and every allowed_claude realpath must appear in the published lists of one
    owner-installed member worker. Raises AuthorityError(bad_policy) otherwise (checked at write and at use)."""
    lists = owner_allow_lists(root, state)
    want_c = {os.path.realpath(c) for c in claudes}
    want_m = set(models)
    for item in lists:
        if want_c <= set(item["claude"]) and want_m <= set(item["models"]):
            return
    raise AuthorityError("bad_policy", "worker.defaults %s / %s is not within the allow-lists any owner-installed "
                         "member worker publishes (runtime.state.json); an unreviewed executable or model stays "
                         "with the owner (D13, D15)" % (sorted(want_m), sorted(want_c)),
                         published=[{"id": i["id"], "models": i["models"], "claude": i["claude"]} for i in lists])


def clamped(state: dict | None) -> list[dict]:
    """Active limit.raise delegations whose max_usd_per_day exceeds the effective ceiling (clamped at use)."""
    cap = ceiling(state)["usd"]
    if cap is None:
        return []
    return [{"delegation": d["id"], "grantee": d["grantee"], "max_usd_per_day": d["scope"]["limit.raise"]["max_usd_per_day"],
             "ceiling": cap}
            for d in sorted((state or {}).get("delegations", {}).values(), key=lambda d: d["seq"])
            if "limit.raise" in d["actions"] and d["scope"]["limit.raise"]["max_usd_per_day"] != POLICY_USD
            and d["scope"]["limit.raise"]["max_usd_per_day"] > cap]


def scope_usd(v, state: dict | None) -> float | None:
    """D18: the daily amount a limit.raise ``max_usd_per_day`` allows now. ``"policy"`` → the effective
    ``limit.ceiling`` (None = no bound when the ceiling is "none"); a number → min(number, ceiling)."""
    cap = ceiling(state)["usd"]
    if v == POLICY_USD:
        return cap
    return float(v) if cap is None else min(float(v), cap)


def limit_bound(state: dict | None, d: dict) -> float | None:
    """D18: the resolved bound of delegation ``d`` for limit.raise; a child is also held to its parent's
    resolved bound (defence in depth beside the write-time exceeds_parent check). None = no daily bound."""
    bounds = [scope_usd(d["scope"]["limit.raise"]["max_usd_per_day"], state)]
    parent = (state or {}).get("delegations", {}).get(d.get("parent")) if d.get("parent") else None
    if parent and "limit.raise" in parent.get("actions", []):
        bounds.append(scope_usd(parent["scope"]["limit.raise"]["max_usd_per_day"], state))
    bounds = [b for b in bounds if b is not None]
    return min(bounds) if bounds else None


def parse_scope(actions, scope, max_usd=MAX_USD) -> dict:
    if not isinstance(actions, list) or not actions or len(set(actions)) != len(actions):
        raise AuthorityError("bad_scope", "actions must be a non-empty list without duplicates")
    for a in actions:
        if a not in CATALOGUE:
            raise AuthorityError("bad_scope", "unknown action %r (catalogue: %s)" % (a, ", ".join(CATALOGUE)))
    scope = scope or {}
    if not isinstance(scope, dict) or set(scope) - set(actions):
        raise AuthorityError("bad_scope", "scope keys must be a subset of actions")
    out = {}
    for a in actions:
        spec, given = CATALOGUE[a], scope.get(a) or {}
        if not isinstance(given, dict) or set(given) - set(spec):
            raise AuthorityError("bad_scope", "%s scope takes %s" % (a, sorted(spec) or "nothing"))
        missing = set(spec) - set(given)
        if missing:
            raise AuthorityError("bad_scope", "%s scope needs %s" % (a, sorted(missing)))
        for k, kind in spec.items():
            v = given[k]
            if kind == "paths":
                if isinstance(v, str):
                    v = [v]
                if not isinstance(v, list) or not v or not all(
                        isinstance(x, str) and (x == "*" or os.path.isabs(x)) for x in v):
                    raise AuthorityError("bad_scope", "%s.%s must be a non-empty list of absolute paths" % (a, k))
                v = sorted({x if x == "*" else os.path.normpath(x) for x in v})
            elif kind in ("list", "homes", "durations", "labels"):
                if isinstance(v, str):
                    v = [v]
                if not isinstance(v, list) or not v or not all(isinstance(x, str) and x for x in v):
                    raise AuthorityError("bad_scope", "%s.%s must be a non-empty list of names" % (a, k))
                if kind == "labels":
                    bad = [x for x in v if x != "*" and "*" in (x[:-2] if x.endswith(".*") else x)
                           or x.endswith(".*") and len(x) < 3]
                    if bad:
                        raise AuthorityError("bad_scope", "%s.%s entries are exact labels, \"*\", or a prefix "
                                             "pattern ending in \".*\" (D19); not %s" % (a, k, bad))
                if kind == "durations" and set(v) - set(DURATIONS):
                    raise AuthorityError("bad_scope", "%s.%s ⊆ %s" % (a, k, DURATIONS))
                if (a, k) == ("worker.manage", "ops") and set(v) - set(WORKER_OPS_SCOPE):
                    raise AuthorityError("bad_scope", "worker.manage.ops ⊆ %s (D9a: `worker` subcommand names)"
                                         % (WORKER_OPS_SCOPE,))
                if (a, k) == ("home.read", "parts") and set(v) - set(HOME_READ_PARTS):
                    raise AuthorityError("bad_scope", "home.read.parts ⊆ %s (B3: events, private views and the "
                                         "outbox are never readable)" % (HOME_READ_PARTS,))
                v = sorted(set(v))
            elif kind == "mode" and v not in MODES or kind == "company_mode" and v not in COMPANY_MODES:
                raise AuthorityError("bad_scope", "%s.%s must be one of %s" % (a, k, MODES if kind == "mode" else COMPANY_MODES))
            elif kind == "usd":
                if v == POLICY_USD:  # D18: bounded only by the effective limit.ceiling, resolved at use
                    pass
                elif not _finite_number(v) or not 0 < v or (  # D18-r2: NaN/inf refused
                        max_usd is not None and v > max_usd):
                    raise AuthorityError("bad_scope", "%s.%s must be \"policy\" or a finite number in (0, %s] "
                                         "(limit.ceiling)"
                                         % (a, k, "no ceiling" if max_usd is None else max_usd))
            out.setdefault(a, {})[k] = v
        out.setdefault(a, {})
    return out


def _within(kind, child, parent) -> bool:
    # D6c: semantic attenuation. "*" is never allowed in a child; "employees" covers a named member but a named
    # member never covers "employees" (plain set inclusion gives both once "*" is excluded).
    if kind == "paths":  # a child path must equal or sit under some parent path
        if "*" in child:
            return False
        return "*" in parent or all(path_under(c, parent) for c in child)
    if kind == "labels":
        # D19: each child entry must be covered by the parent: an exact label by label_matches, a prefix
        # pattern only by "*", the same pattern or a parent pattern whose prefix it extends. Never "*".
        if "*" in child:
            return False
        return all(pattern_within(c, parent) for c in child)
    if kind in ("list", "homes", "durations"):
        if "*" in child:
            return False
        if kind == "homes" and "employees" in parent:
            return True
        return "*" in parent or set(child) <= set(parent)
    if kind == "mode":
        return MODES.index(child) <= MODES.index(parent)
    if kind == "company_mode":
        return COMPANY_MODES.index(child) <= COMPANY_MODES.index(parent)
    if kind == "usd":
        # D18 (Q1): a "policy" child under a numeric parent is refused (a raised ceiling would let it pass
        # its parent); any number or "policy" fits under a "policy" parent (the ceiling binds both at use).
        if parent == POLICY_USD:
            return True
        if child == POLICY_USD:
            return False
        return child <= parent
    return False


def label_matches(label, entries) -> bool:
    """D19: True when the launchd ``label`` is covered by a labels scope: "*", the exact label, or a prefix
    pattern "a.b.*" on a dot boundary ("com.synthetics.adapter.*" covers com.synthetics.adapter.X, never
    com.synthetics.adapterX nor com.synthetics.adapter. itself)."""
    if not isinstance(label, str) or not label:
        return False
    for e in entries or []:
        if e == "*" or e == label:
            return True
        if isinstance(e, str) and e.endswith(".*") and len(e) > 2:
            prefix = e[:-1]  # keeps the trailing dot
            if label.startswith(prefix) and len(label) > len(prefix):
                return True
    return False


def pattern_within(entry, parent) -> bool:
    """D19 attenuation for one child labels entry: an exact label is within when the parent covers it; a
    pattern "p.*" only when the parent holds "*", the same pattern, or a pattern "q.*" with p. starting q."""
    if entry == "*":
        return False
    if not entry.endswith(".*"):
        return label_matches(entry, parent)
    prefix = entry[:-1]
    return any(e == "*" or e == entry or (e.endswith(".*") and len(e) > 2 and prefix.startswith(e[:-1]))
               for e in parent or [])


def path_under(path, roots) -> bool:
    """True when ``path`` (resolved) equals or sits under one of ``roots`` (resolved); "*" covers anything."""
    if "*" in roots:
        return True
    try:
        p = Path(path).resolve()
        return any(p == Path(r).resolve() or Path(r).resolve() in p.parents for r in roots)
    except (OSError, RuntimeError):
        return False


def child_within(child_actions, child_scope, parent) -> str | None:
    """None when the child narrows the parent, else the reason (D1 exceeds_parent)."""
    if GRANT in child_actions:
        return "a child cannot hold %s (depth 1)" % GRANT
    only = sorted(set(child_actions) & set(OWNER_SETUP_ACTIONS))
    if only:
        return "a child cannot hold %s (C5: only the owner's preset carries it)" % ", ".join(only)
    extra = set(child_actions) - set(parent["actions"])
    if extra:
        return "actions not in parent: %s" % sorted(extra)
    for a in child_actions:
        for k, kind in CATALOGUE[a].items():
            if not _within(kind, child_scope[a][k], parent["scope"][a][k]):
                return "%s.%s %r exceeds parent %r" % (a, k, child_scope[a][k], parent["scope"][a][k])
    return None


# ---- root source validation (owner path) -----------------------------------------------------------------

def verify_sources(store, sources: list[dict]) -> list[dict]:
    """Each {event, excerpt} must be a message in ``store`` (the home holding David's words) with non-null
    auth, role human under that home's humans.json (secretary/operator/board refused), and contain the
    excerpt byte-for-byte. Returns [{event, excerpt, auth, home}] with auth copied from the event."""
    from . import capture
    if not sources:
        raise AuthorityError("no_source", "a root delegation cites at least one human event")
    cfg = capture.humans(store)
    out = []
    for s in sources:
        eid, excerpt = s.get("event"), s.get("excerpt")
        try:
            event = store.event_get(eid)
        except Exception:
            raise AuthorityError("unknown_source", "%s is not an event in %s" % (eid, store.home))
        eid = event["id"]
        if event.get("kind") != "message" or not event.get("auth"):
            raise AuthorityError("not_human_source", "%s is not an authenticated message (kind %s, auth %s)"
                                 % (eid, event.get("kind"), event.get("auth")))
        role = capture.role_of(event, "in", cfg)
        if role != "human":
            raise AuthorityError("not_human_source", "%s has role %s, not human" % (eid, role))
        if not isinstance(excerpt, str) or not excerpt.strip() or excerpt.encode() not in (event.get("body") or "").encode():
            raise AuthorityError("excerpt_mismatch", "the excerpt is not an exact substring of %s" % eid)
        out.append({"event": eid, "excerpt": excerpt, "auth": event["auth"], "sender": event.get("sender"),
                    "home": str(store.home)})
    return out


# ---- D2c-1 preset: an owner_setup root (P0-r1 addendum; Codex rulings B2, C7, C8, event-3f4b2803) ---------------
#
# `synthetics setup --preset super` (owner, at the terminal, after a yes/no prompt that defaults to no) writes ONE
# root delegation whose single source is {kind: owner_setup, ...} instead of a human message event. It carries the
# argv, host user, home, owner and the sha256 of that home's humans.json. Such a root is written only by the owner
# actor (no session environment) and is in effect only while the host has a single owner (B2: re-checked at every
# use): humans.json unchanged since the owner confirmed it and naming one human, and no other human in the company
# roster, retired or not, touched after the root. An inert preset stays in the log; the owner re-confirms with
# `synthetics setup --preset super` (which retracts it and writes a new root) or removes it with
# `synthetics setup --revoke-preset`.

OWNER_SETUP = "owner_setup"
OWNER_SETUP_KEYS = frozenset({"kind", "auth", "argv", "user", "home", "owner", "humans_sha256", "at"})
PRESET_CONFIRM = "synthetics setup --preset super"
PRESET_REVOKE = "synthetics setup --revoke-preset"
# delegation.grant needs the company write grant (a session writes children into the company log). The preset adds
# it when missing, marked so revoke takes back only what the preset added: "setup-preset" (no grant before) or
# "setup-preset:read" (a read grant before, restored on revoke). A write grant the owner gave is never touched.
PRESET_GRANT_BY = "setup-preset"
# Every catalogue action, over every employee home of the company (test: the keys equal CATALOGUE).
PRESET_SUPER = {
    "project.grant": {"projects": ["*"], "max_mode": "write"},
    "project.redact": {"projects": ["*"]},
    "company.grant": {"max_mode": "write"},
    "runtime.request": {"homes": ["employees"]},
    "worker.manage": {"homes": ["employees"], "ops": ["*"]},
    "limit.resume": {"homes": ["employees"]},
    "limit.raise": {"homes": ["employees"], "max_usd_per_day": POLICY_USD, "durations": list(DURATIONS)},
    "adapter.manage": {"labels": ["com.synthetics.adapter.*"]},
    "kit.run": {"kits": ["*"]},
    "adapter.install": {"labels": ["com.synthetics.adapter.*"], "roots": ["*"]},
    "meeting.import": {"homes": ["employees"], "roots": ["*"]},
    "delegation.grant": {},
    "home.read": {"homes": ["employees"], "parts": list(HOME_READ_PARTS)},
    "employee.hire": {},
    "employee.retire": {"homes": ["employees"]},
}


def preset_warning(name: str, identity_id: str) -> str:
    """C8: what the owner reads before answering; the answer defaults to no."""
    return (
        "Preset 'super' gives %s (%s) every action the owner can delegate, over every employee home of this "
        "company: install, start, stop, restart and remove workers; change runtime settings, resume and raise daily "
        "limits; restart reviewed adapters and install reviewed Synthetics adapters; grant project and company "
        "access; run kits; import meetings; pass narrower delegations on to other employees; and read other "
        "employees' memory: their memories, self notes and work list (never their private views of colleagues, the "
        "messages people sent them, or their outbox); hire new employees (a new home under this company, with "
        "your humans.json copied in and no delegations; you run one printed setup command to start each hire) and "
        "retire employees (their worker is removed and their profile retired; their files are never deleted; never "
        "itself and never a human).\n"
        "Channel keys and humans.json stay yours. Every use is audited; `synthetics doctor` lists the last 50.\n"
        "The shell is not sandboxed: a session that strips its environment looks like you. The preset makes the "
        "supported path scoped and audited; it is not an operating-system boundary.\n"
        "It works only while this computer has one owner, and stops if humans.json changes or another human is "
        "added.\n"
        "Revoke it at any time with: %s\n" % (name, identity_id, PRESET_REVOKE))


def humans_now(home) -> tuple:
    """(sha256 hex | None, parsed humans.json | None, error | None) for ``home``; never raises."""
    from . import capture
    try:
        path = capture.humans_path(Path(home))
        data = path.read_bytes()
    except (OSError, TypeError, ValueError) as error:
        return None, None, "humans.json unreadable (%s)" % error
    import hashlib
    try:
        cfg = capture.parse_humans(json.loads(data.decode("utf-8")), path)
    except (ValueError, UnicodeDecodeError) as error:
        return hashlib.sha256(data).hexdigest(), None, "humans.json invalid (%s)" % error
    return hashlib.sha256(data).hexdigest(), cfg, None


def is_owner_setup(d: dict | None) -> bool:
    return bool(d) and any(isinstance(s, dict) and s.get("kind") == OWNER_SETUP for s in d.get("sources") or [])


def preset_inert(state: dict, src: dict, root_seq: int) -> str | None:
    """B2: None while the preset (source ``src`` of a root at ``root_seq``) may be used, else why not."""
    if (state or {}).get("mirror") is not None:  # P4b1 (H3): a company-mode fold, read from the host mirror
        return "company mode: a company has no single owner host, so an owner_setup preset is never in effect"
    sha, cfg, error = humans_now(src.get("home") or "")
    if error:
        return "%s of %s" % (error, src.get("home"))
    humans = set(cfg.get("senders") or []) | ({cfg["default_human"]} if cfg.get("default_human") else set())
    if len(humans) > 1:
        return "multi_owner: humans.json names %d humans (%s)" % (len(humans), ", ".join(sorted(humans)))
    owner = src.get("owner")
    if humans and humans != {owner}:
        return "multi_owner: humans.json names %s, not the preset's owner %s" % (sorted(humans)[0], owner)
    if sha != src.get("humans_sha256"):
        return "humans.json of %s changed since the owner confirmed the preset" % src.get("home")
    for p in sorted((state or {}).get("people", {}).values(), key=lambda p: p["id"]):
        if p.get("kind") != "human" or p["id"] == owner:
            continue
        if not p.get("retired"):
            return "multi_owner: the company roster has another human, %s" % p["id"]
        if any((h.get("seq") or 0) > root_seq for h in p.get("history") or []):
            return "multi_owner: human %s was added or changed after the preset" % p["id"]
    return None


def owner_setup_source(home, argv, env=None) -> dict:
    """C7: the source of a preset root, built only for the owner actor (no session environment)."""
    a = actor(env)  # raises for a broken session environment
    if not a["owner"]:
        audit(a["home"], "authority.refused", {"what": "authority preset", "code": "owner_only", "run": a["run"],
                                               "actor": a["id"]})
        raise AuthorityError("owner_only", "an owner_setup source is built only with no session environment")
    import getpass
    from datetime import datetime, timezone
    from . import capture
    home = Path(home).expanduser().resolve()
    sha, cfg, error = humans_now(home)
    if error:
        raise AuthorityError("no_owner", "%s of %s; run `synthetics setup` first" % (error, home))
    return {"kind": OWNER_SETUP, "auth": OWNER_SETUP, "argv": [str(x) for x in argv], "user": getpass.getuser(),
            "home": str(home), "owner": capture.default_human(home), "humans_sha256": sha,
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}


def check_owner_setup_root(state: dict, body: dict, env=None) -> None:
    """C7 + B2 at write: an owner_setup root is written by the owner actor only, has exactly one well-formed
    source for the grantee's own home, grants exactly PRESET_SUPER, and the host has a single owner now.
    A session attempt (even one that reaches the operator write path) is refused and audited."""
    try:
        a = actor(env)
    except AuthorityError as error:
        raise AuthorityError("owner_setup_forged", "an owner_setup root needs the owner actor: %s" % error)
    if not a["owner"]:
        audit(a["home"], "authority.refused", {"what": "owner_setup root", "code": "owner_setup_forged",
                                               "run": a["run"], "actor": a["id"]})
        raise AuthorityError("owner_setup_forged", "an owner_setup root is written only by the owner at the "
                             "terminal (%s), never from an employee session" % PRESET_CONFIRM)
    srcs = body.get("sources")
    if not isinstance(srcs, list) or len(srcs) != 1 or not isinstance(srcs[0], dict):
        raise AuthorityError("owner_setup_forged", "an owner_setup root has exactly one source")
    src = srcs[0]
    if set(src) != OWNER_SETUP_KEYS or src.get("kind") != OWNER_SETUP or src.get("auth") != OWNER_SETUP:
        raise AuthorityError("owner_setup_forged", "an owner_setup source has exactly the keys %s"
                             % sorted(OWNER_SETUP_KEYS))
    if not isinstance(src["argv"], list) or not all(isinstance(x, str) for x in src["argv"]) \
            or not all(isinstance(src[k], str) and src[k] for k in ("user", "home", "owner", "at", "humans_sha256")):
        raise AuthorityError("owner_setup_forged", "an owner_setup source has a malformed field")
    if not os.path.isabs(src["home"]) or home_identity(src["home"]) != body.get("grantee"):
        raise AuthorityError("owner_setup_forged", "the preset goes to the employee of its own home %s"
                             % src["home"])
    if body.get("context_refs"):
        raise AuthorityError("owner_setup_forged", "an owner_setup root has no context_refs")
    if sorted(body.get("actions") or []) != sorted(PRESET_SUPER) or body.get("scope") != parse_scope(
            sorted(PRESET_SUPER), PRESET_SUPER, max_usd=None):
        raise AuthorityError("owner_setup_forged", "an owner_setup root grants exactly the 'super' preset")
    why = preset_inert(state, src, (state or {}).get("through", 0))
    if why:
        raise AuthorityError("multi_owner" if why.startswith("multi_owner") else "owner_setup_forged",
                             "the preset is refused: %s" % why.replace("multi_owner: ", "", 1))


def presets(state: dict, grantee: str | None = None) -> list[dict]:
    """Active owner_setup roots (optionally for one grantee), each with its children and inert reason."""
    dels = (state or {}).get("delegations", {})
    out = []
    for d in sorted(dels.values(), key=lambda d: d["seq"]):
        if d.get("parent") or not is_owner_setup(d) or grantee and d["grantee"] != grantee:
            continue
        out.append({"id": d["id"], "grantee": d["grantee"], "at": d["at"], "seq": d["seq"],
                    "owner": d["sources"][0].get("owner"), "home": d["sources"][0].get("home"),
                    "actions": list(d["actions"]),
                    "children": [c["id"] for c in sorted(dels.values(), key=lambda c: c["seq"])
                                 if c.get("parent") == d["id"]],
                    "inert": preset_inert(state, d["sources"][0], d["seq"])})
    return out


def preset_uses(home, ids, limit=50) -> list[dict]:
    """The newest ``limit`` audit rows in ``home`` made under the given preset root/children (used or refused)."""
    from .sqlro import connect_ro
    import sqlite3
    ids = set(ids)
    db = Path(home) / "state.sqlite3"
    if not ids or not db.is_file():
        return []
    try:
        conn = connect_ro(db)
        try:
            rows = conn.execute("SELECT at, action, data FROM audit WHERE action IN "
                                "('authority.used','authority.refused') ORDER BY seq DESC LIMIT 5000").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    out = []
    for at, action, data in rows:
        d = json.loads(data or "{}")
        if d.get("delegation") in ids or d.get("preset") in ids:
            out.append({"at": at, "audit": action, "action": d.get("action"), "what": d.get("what"),
                        "run": d.get("run"), "delegation": d.get("delegation") or d.get("preset"),
                        "code": d.get("code")})
            if len(out) >= limit:
                break
    return out


# ---- require ---------------------------------------------------------------------------------------------

def covering(state: dict, actor_id: str, action: str, check) -> dict | None:
    """First active delegation (root or child of an active root) for actor_id whose scope passes check."""
    dels = state.get("delegations", {})
    for d in sorted(dels.values(), key=lambda d: d["seq"]):
        if d["grantee"] != actor_id or action not in d["actions"]:
            continue
        root = d if not d.get("parent") else dels.get(d["parent"])
        if root is None or root.get("parent"):
            continue  # retracted (or invalid) ancestor invalidates the child
        if not root.get("sources") or not all(s.get("auth") for s in root["sources"]):
            continue
        if is_owner_setup(root) and preset_inert(state, root["sources"][0], root["seq"]) is not None:
            continue  # B2: a preset (and every child under it) is in effect only on a single-owner host
        if action in OWNER_SETUP_ACTIONS and (d.get("parent") or not is_owner_setup(root)):
            continue  # B5/C5: only the owner's preset root itself carries these
        sc = d["scope"].get(action, {})
        if action == "limit.raise" and "max_usd_per_day" in sc:
            # D18: check sees the resolved bound (None = no daily bound), never the raw "policy" string.
            sc = dict(sc, max_usd_per_day=limit_bound(state, d))
        if check(sc):
            return d
    return None


def require(action: str, *, home=None, target_home=None, check=lambda s: True, what: str = "",
            env=None, extra: dict | None = None) -> dict:
    """Authorize ``action``. Returns {actor, delegation}. Owner -> allowed (audited in target home if any).
    A session needs a covering delegation; every allow/refusal is audited in the actor home (and in the target
    home when the action writes it). ``check(scope_for_action)`` tests the target and params."""
    from . import roster
    a = actor(env)
    row = {"action": action, "what": what or action, **(extra or {})}
    if a["owner"]:
        audit(target_home, "authority.owner", row)
        return {"actor": a, "delegation": None, "warrant": None}
    row.update(actor=a["id"], run=a["run"])
    state = roster.company_state_for_home(home or a["home"])
    mirror = state.get("mirror")
    note = ""
    if mirror is not None:  # P4b1 (b2): the decision was read from the host mirror; say how fresh it was
        row["company_mirror"] = {"synced_at": mirror["synced_at"], "stale": mirror["stale"]}
        note = " (company roster read from the host mirror, synced %s%s)" % (
            mirror["synced_at"] or "never", ", stale" if mirror["stale"] else "")
    d = covering(state, a["id"], action, check)
    if d is None:
        inert = [p for p in presets(state, a["id"]) if p["inert"] and action in p["actions"]]
        if inert:  # B2: the refusal names the reason and the owner's commands
            audit(a["home"], "authority.refused", dict(row, code="preset_inert", preset=inert[0]["id"],
                                                       reason=inert[0]["inert"]))
            raise AuthorityError("preset_inert", "%s's preset %s is not in effect: %s. The owner re-confirms it "
                                 "with `%s` or removes it with `%s`%s" % (a["id"], inert[0]["id"], inert[0]["inert"],
                                                                           PRESET_CONFIRM, PRESET_REVOKE, note),
                                 action=action, actor=a["id"], preset=inert[0]["id"])
        audit(a["home"], "authority.refused", dict(row, code="not_delegated"))
        raise AuthorityError("not_delegated", "%s holds no delegation covering %s %s%s" % (a["id"], action, what,
                                                                                           note),
                             action=action, actor=a["id"])
    row["delegation"] = d["id"]
    audit(a["home"], "authority.used", row)
    from . import roster as _r
    chain = [d["id"]] + ([d["parent"]] if d.get("parent") else [])
    remote = mirror is not None  # P4b2 (b4): company mode re-checks the chain on the company server, not a file
    warrant = {"actor": a["id"], "run": a["run"], "home": a["home"], "store_path": a["store_path"],
               "company_path": None if remote else str(_r.company_path(_r.root_of_home(home or a["home"]))),
               "delegation": d["id"], "chain": chain, "action": action, "what": what or action}
    if remote:
        warrant["company"] = "remote"
    return {"actor": a, "delegation": d["id"], "warrant": warrant}


def member_home(target_home, actor_home) -> bool:
    """D6b: a member home sits directly under the actor's own company root, checked after resolve() (so a symlink
    pointing outside the root, another company's home or a stray temp home is not a member)."""
    try:
        root = Path(actor_home).expanduser().resolve().parent
        target = Path(target_home).expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    if not (target.parent == root and (target / "state.sqlite3").is_file() and target.name != "company"):
        return False
    # D8b: the home's identity must be a registered, non-retired person of kind employee in the actor's
    # company state. A fresh same-root home, an unknown ID or a retired person is not a member.
    from . import roster
    tid = home_identity(target)
    person = roster.company_state_for_home(actor_home).get("people", {}).get(tid) if tid else None
    return bool(person) and person.get("kind") == "employee" and not person.get("retired")


def homes_cover(scope_homes, target_home, actor_home=None) -> bool:
    """Scope ``homes`` covers ``target_home``: always contained in the actor's company root (D6b); then "*",
    "employees" (any member) or the member's identity ID."""
    if actor_home is not None and not member_home(target_home, actor_home):
        return False
    if actor_home is None and "*" not in scope_homes:
        return False  # a session check always names its actor home; without it nothing is a member
    if "*" in scope_homes:
        return True
    tid = home_identity(target_home)
    return bool(tid) and (tid in scope_homes or "employees" in scope_homes)


# ---- D4: transactional re-check and target receipts --------------------------------------------------------

def _actor_schema(db, warrant) -> str:
    """"main" when the connection's main DB is the actor's own Store (self-target), else "w_actor"."""
    for _, name, path in db.execute("PRAGMA database_list").fetchall():
        if name == "main" and path and same_home(Path(path).parent, Path(warrant["store_path"]).parent) \
                and Path(path).name == Path(warrant["store_path"]).name:
            return "main"
    return "w_actor"


def attach(db, warrant, *, company_is_main=False) -> None:
    """ATTACH the actor's Store (and the company log unless it is the target DB) before BEGIN IMMEDIATE, so the
    re-check and the target write share one transaction (r6 5.1 fence pattern)."""
    if warrant is None:
        return
    if _actor_schema(db, warrant) != "main":  # P1b self-target (D7): the actor's Store is the target DB itself
        db.execute("ATTACH DATABASE ? AS w_actor", (warrant["store_path"],))
    if not company_is_main and not _remote(warrant):  # P4b2: a remote warrant's company log is on the server
        db.execute("ATTACH DATABASE ? AS w_co", (warrant["company_path"],))


def detach(db, warrant, *, company_is_main=False) -> None:
    if warrant is None:
        return
    if "w_actor" in {r[1] for r in db.execute("PRAGMA database_list")}:
        db.execute("DETACH DATABASE w_actor")
    if not company_is_main and not _remote(warrant):
        db.execute("DETACH DATABASE w_co")


def recheck(db, warrant, *, company_is_main=False) -> None:
    """Inside the target write transaction: the actor's run is still running and no delegation in the chain has
    been retracted. Raises AuthorityError (the caller rolls back; ``fenced()`` audits the refusal)."""
    if warrant is None:
        return
    schema = "w_actor" if "w_actor" in {r[1] for r in db.execute("PRAGMA database_list")} else _actor_schema(db, warrant)
    row = db.execute("SELECT data FROM %s.runs WHERE id=?" % schema, (warrant["run"],)).fetchone()
    if row is None or json.loads(row[0]).get("status") != "running":
        raise AuthorityError("run_inactive", "run %s finished before the write" % warrant["run"], run=warrant["run"])
    if _remote(warrant):
        return _server_recheck(warrant)
    co = "main" if company_is_main else "w_co"
    # Issue #2: one rule with covering(): a chain delegation is in effect iff the company fold keeps it active
    # (a retract that is itself retracted no longer counts; a child whose root is gone is gone).
    from .roster import company_fold
    rows = db.execute("SELECT seq,id,batch,kind,author,run,at,body FROM %s.entries ORDER BY seq" % co).fetchall()
    folded = company_fold([{"seq": r[0], "id": r[1], "batch": r[2], "kind": r[3], "author": r[4], "run": r[5],
                            "at": r[6], "body": json.loads(r[7])} for r in rows])
    active = folded["delegations"]
    for target in warrant["chain"]:
        if target not in active:
            raise AuthorityError("delegation_retracted", "delegation %s was retracted before the write" % target,
                                 delegation=target)
        if is_owner_setup(active[target]):  # B2: a preset is re-checked at the write too
            why = preset_inert(folded, active[target]["sources"][0], active[target]["seq"])
            if why:
                raise AuthorityError("preset_inert", "preset %s stopped before the write: %s" % (target, why),
                                     preset=target)


def _remote(warrant) -> bool:
    return warrant.get("company") == "remote"


# P4b2: the codes a server re-check refuses with; each is a D4 refusal at stage write, as on one box.
RECHECK_CODES = ("run_inactive", "delegation_retracted", "preset_inert", "not_delegated")


def _server_recheck(warrant) -> None:
    """P4b2 (ruling b4): inside the local write transaction, the company server re-checks the chain from its own
    fold and the run in its run register (POST /v1/company/recheck). An unreachable server refuses: the host mirror
    is never the authority for a write. The server's company head seq is kept on the warrant (company_seq), for the
    audit row and the receipt. The window, stated in the README: a retract that commits on the server after it
    answered and before the local COMMIT is not seen; compare its seq with company_seq to find it."""
    from . import roster
    from .projects import ProjectError
    try:
        with roster.open_company(warrant["home"]) as cs:
            out = cs.recheck(warrant["run"], list(warrant["chain"]), warrant["action"])
    except ProjectError as e:
        text = str(e)
        if text.startswith(e.code + ": "):
            text = text[len(e.code) + 2:]
        if e.code in RECHECK_CODES:
            raise AuthorityError(e.code, "the company server refused the write: %s" % text, run=warrant["run"],
                                 delegation=warrant["delegation"])
        if e.code == "project_unreachable":
            raise AuthorityError("project_unreachable", "the company server could not re-check delegation %s before "
                                 "the write (%s); nothing was written" % (warrant["delegation"], text),
                                 delegation=warrant["delegation"])
        raise AuthorityError(e.code, text)
    if not isinstance(out, dict) or out.get("ok") is not True:
        raise AuthorityError("project_unreachable", "the company server gave no re-check answer; nothing was written")
    warrant["company_seq"] = int(out.get("head_seq") or 0)


def receipt(warrant, key=None) -> dict:
    """The target-side receipt, keyed for reconciliation: actor, run, delegation, action, idempotency key (and in
    company mode the server's company head seq at the re-check, P4b2)."""
    out = {"actor": warrant["actor"], "run": warrant["run"], "delegation": warrant["delegation"],
           "chain": list(warrant["chain"]), "action": warrant["action"], "key": key}
    if "company_seq" in warrant:
        out["company_seq"] = warrant["company_seq"]
    return out


def fenced(warrant, fn):
    """Run the target write ``fn()``; a D4 refusal from inside its transaction is audited in the actor home after
    the rollback (never while the target transaction still holds the attached actor DB)."""
    try:
        out = fn()
    except AuthorityError as error:
        if warrant is not None and error.code in RECHECK_CODES + ("project_unreachable",):
            row = {"action": warrant["action"], "what": warrant["what"], "actor": warrant["actor"],
                   "run": warrant["run"], "delegation": warrant["delegation"], "code": error.code, "stage": "write"}
            if "company_seq" in warrant:
                row["company_seq"] = warrant["company_seq"]
            audit(warrant["home"], "authority.refused", row)
        raise
    if warrant is not None and _remote(warrant) and "company_seq" in warrant:
        # P4b2 (b4 addition): the server's company head seq at the re-check, so a retract that landed in the
        # window (seq > company_seq, committed before this write) can be found later.
        audit(warrant["home"], "authority.fenced", {"action": warrant["action"], "what": warrant["what"],
                                                    "actor": warrant["actor"], "run": warrant["run"],
                                                    "delegation": warrant["delegation"],
                                                    "company_seq": warrant["company_seq"]})
    return out


def fenced_file(warrant, fn):
    """D4 for file effects (usage_limit.json): hold a write lock on the actor's Store and the company log
    (BEGIN IMMEDIATE over both ATTACHed), re-check run + chain, run ``fn()`` and commit. The actor's run cannot
    finish, and no delegation can be retracted, between the re-check and the file write."""
    if warrant is None:
        return fn()
    import sqlite3

    def body():
        db = sqlite3.connect(":memory:", isolation_level=None, timeout=30)
        try:
            attach(db, warrant)
            db.execute("BEGIN IMMEDIATE")
            try:
                recheck(db, warrant)
                result = fn()
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
            return result
        finally:
            db.close()
    return fenced(warrant, body)


def same_home(a, b) -> bool:
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except (OSError, RuntimeError):
        return False


def self_raises(home, limit=200) -> list[dict]:
    """D7: every limit.raise a session made on its own home (audited in that home), newest first."""
    from .store import Store
    try:
        with Store(home) as s:
            rows = s.audit_list(limit)
    except Exception:
        return []
    out = []
    for r in rows:
        data = r.get("data") or {}
        if r.get("action") == "authority.used" and data.get("action") == "limit.raise" and data.get("self_raise"):
            out.append({"at": r.get("at") or r.get("created_at"), "run": data.get("run"),
                        "usd": data.get("usd"), "duration": data.get("duration"),
                        "delegation": data.get("delegation")})
    return out


# ---- CLI: `synthetics authority …` -----------------------------------------------------------------------

def add_parser(sub):
    p = sub.add_parser("authority", help="M28 delegated authority: delegate, retract, policy, show, check, ops, settle")
    s = p.add_subparsers(dest="authority_command", required=True)
    d = s.add_parser("delegate", help="record a delegation: a root (owner only, cites human events in --home) or "
                                      "a child (--parent; from a session holding delegation.grant)")
    d.add_argument("--grantee", required=True)
    d.add_argument("--action", action="append", required=True, dest="actions")
    d.add_argument("--scope", default="{}", help="JSON {action: {key: value}}; see docs/authority.md")
    d.add_argument("--source", action="append", default=[], dest="sources", help="root: event ID in --home")
    d.add_argument("--excerpt", action="append", default=[], dest="excerpts",
                   help="root: exact text of the matching --source event (same order)")
    d.add_argument("--context-ref", action="append", default=[], dest="context_refs",
                   help="root: related event IDs kept as context only; never checked as a source (D5)")
    d.add_argument("--parent", help="child: the root delegation it narrows")
    d.add_argument("--note")
    d.add_argument("--by", help="owner: display label (author operator:<by>); session: must name the actor")
    d.add_argument("--key")
    d.add_argument("--dry-run", action="store_true", help="validate and print the entry without writing")
    d.add_argument("--export", metavar="FILE", help="owner, root only (storage P4b1): verify the sources here and "
                   "write the root with verified_on to FILE for the relay CLI's `company append-root`; nothing is "
                   "appended")
    r = s.add_parser("retract", help="retract a delegation (owner: any; session: a child it wrote)")
    r.add_argument("id")
    r.add_argument("--reason", required=True)
    r.add_argument("--by")
    po = s.add_parser("policy", help="P1c: write a company-log team policy entry (limit.ceiling, worker.defaults, "
                                     "adapter.reviews); "
                                     "a session needs the matching action and the company write grant")
    po.add_argument("name", choices=sorted(POLICIES))
    po.add_argument("--body", required=True, help='JSON, e.g. {"max_usd_per_day": 200, "allow_disable": false}')
    po.add_argument("--reason", required=True)
    po.add_argument("--context-ref")
    po.add_argument("--by")
    po.add_argument("--key")
    sh = s.add_parser("show", help="active delegations")
    sh.add_argument("--grantee")
    o = s.add_parser("ops", help="D14: delegated launchd ops in this home's ledger (default: pending only)")
    o.add_argument("--all", action="store_true")
    st = s.add_parser("settle", help="D14: settle a pending launchd op from evidence (plist, launchd state, new PID); "
                                     "executes nothing; a session needs the op's action over its target")
    st.add_argument("op_id")
    pr = s.add_parser("preset", help="D2c: the owner's 'super' preset for this home's employee (normally run by "
                                     "`synthetics setup --preset super` / `--revoke-preset`)")
    pr.add_argument("preset_command", choices=["super", "revoke", "show"])
    pr.add_argument("--yes", action="store_true", help="super: the owner has read the warning and grants it")
    c = s.add_parser("check", help="exit 0 if the caller may perform ACTION here (audited), else refuse")
    c.add_argument("action", choices=sorted(CATALOGUE))
    c.add_argument("--project")
    c.add_argument("--mode")
    c.add_argument("--target-home")
    c.add_argument("--item", help="list-scoped item to check (kit path, label, op)")


def _company_for(store):
    """The company log for a write: local on a single box, the company server in company mode (P4b1)."""
    from . import roster
    return roster.open_company(store.home)


def _company_mode(store) -> bool:
    from . import remoteproject
    return remoteproject.is_company(store.home)


def export_root(store, args) -> dict:
    """P4b1 (H1): `authority delegate ... --export FILE`. The owner verifies a root's sources against this home's
    events and humans.json, and writes the root body with ``verified_on`` (this host and home) to FILE (0600). Nothing
    is appended: the owner appends FILE on the company server with the relay CLI (`company append-root`), which
    records verified_on as the owner's assertion and does not re-verify it."""
    import socket
    from . import roster
    a = actor()
    if not a["owner"]:
        audit(a["home"], "authority.refused", {"what": "authority delegate --export", "actor": a["id"],
                                               "run": a["run"], "code": "root_requires_owner"})
        raise AuthorityError("root_requires_owner", "a root delegation is the owner's, exported or not (D1)")
    if args.parent:
        raise AuthorityError("bad_entry", "--export writes a root; a child has a --parent and no sources")
    if len(args.sources) != len(args.excerpts) or not args.sources:
        raise AuthorityError("bad_entry", "give one --excerpt per --source, in the same order")
    scope = strict_json(args.scope)
    only = sorted(set(args.actions) & set(OWNER_SETUP_ACTIONS))
    if only:
        raise AuthorityError("owner_setup_only", "%s is granted only by the owner's preset, never by a root citing "
                             "human words" % ", ".join(only))
    parse_scope(args.actions, scope)
    try:
        state = roster.company_state_for_home(store.home)
        grantee = roster.resolve(state, args.grantee)["id"] or args.grantee
    except Exception:  # noqa: BLE001 - the server resolves the grantee when the root is appended
        grantee = args.grantee
    body = {"grantee": grantee, "actions": list(args.actions), "scope": scope,
            "sources": verify_sources(store, [{"event": e, "excerpt": x} for e, x in zip(args.sources, args.excerpts)])}
    if args.context_refs:
        body["context_refs"] = list(args.context_refs)
    if args.note:
        body["note"] = args.note
    body["verified_on"] = "%s:%s" % (socket.gethostname(), Path(store.home).resolve())
    out = Path(args.export).expanduser()
    fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(body, indent=2, sort_keys=True) + "\n")
    os.chmod(out, 0o600)
    audit(str(store.home), "authority.export_root", {"what": "export root", "grantee": grantee,
                                                     "actions": body["actions"], "file": str(out),
                                                     "verified_on": body["verified_on"]})
    return {"exported": str(out), "grantee": grantee, "sources": len(body["sources"]),
            "verified_on": body["verified_on"]}


def home_of(root, identity_id) -> Path | None:
    """The employee home directly under the company ``root`` whose identity is ``identity_id``, or None."""
    if not identity_id:
        return None
    try:
        children = sorted(Path(root).iterdir())
    except OSError:
        return None
    for child in children:
        if child.name == "company" or child.is_symlink() or not (child / "state.sqlite3").is_file():
            continue
        try:
            if home_identity(child) == identity_id:
                return child
        except Exception:  # noqa: BLE001 - an unreadable home is not this employee's
            continue
    return None


def preset_report(home, state=None) -> dict:
    """Read-only: this home's employee's presets (active or inert, with children) and the last 50 uses made under
    them: the holder's own (audited in its home) and its children's (audited in each child's home; Codex ruling 4
    on D2c-1), newest first. ``outdated`` names a preset that predates the current PRESET_SUPER (re-confirm adds
    the new actions)."""
    from . import roster
    state = roster.company_state_for_home(home) if state is None else state
    mine = presets(state, home_identity(home))
    for p in mine:
        p["outdated"] = sorted(p["actions"]) != sorted(PRESET_SUPER)
    ids = [i for p in mine for i in [p["id"]] + p["children"]]
    uses = [dict(u, home=home_identity(home)) for u in preset_uses(home, ids)]
    dels = state.get("delegations", {})
    root = roster.root_of_home(home)
    by_grantee = {}
    for p in mine:
        for child in p["children"]:
            g = (dels.get(child) or {}).get("grantee")
            if g:
                by_grantee.setdefault(g, []).append(child)
    for grantee, children in sorted(by_grantee.items()):
        child_home = home_of(root, grantee)
        if child_home is not None and not same_home(child_home, home):
            uses += [dict(u, home=grantee) for u in preset_uses(child_home, children)]
    uses.sort(key=lambda u: u.get("at") or "", reverse=True)
    return {"presets": mine, "uses": uses[:50], "revoke": PRESET_REVOKE}


def preset_command(store, args):
    """`authority preset super|revoke|show`. super and revoke are owner-only (audited refusal in a session)."""
    from . import roster
    home = Path(store.home).resolve()
    if args.preset_command == "show":
        return preset_report(home)
    owner_only("authority preset")
    if _company_mode(store):  # P4b1 (H3)
        raise AuthorityError("company_unsupported", "the owner_setup preset is for a single-owner host; in company "
                             "mode the owner writes roots with `authority delegate --export` and the relay CLI")
    grantee = home_identity(home)
    if grantee is None:
        raise AuthorityError("no_employee", "%s has no employee; run `synthetics setup` first" % home)
    with _company_for(store) as cs:
        state = cs.state()
        mine = presets(state, grantee)
        held = next((g for g in cs.grants() if g["employee"] == grantee), None)
        if args.preset_command == "revoke":
            gone = []
            for p in mine:
                cs.append([{"kind": "retract", "body": {"target": p["id"], "reason": "owner: %s" % PRESET_REVOKE}}],
                          author="operator:setup", operator=True)
                gone.append(p["id"])
                for child in p["children"]:
                    gone.append(child)  # a child whose root is retracted is no longer active (D1)
            company_grant = held["mode"] if held else None
            if held and held["by"] == PRESET_GRANT_BY:
                cs.revoke(grantee, by="setup --revoke-preset")
                company_grant = None
            elif held and held["by"] == PRESET_GRANT_BY + ":read":
                cs.grant(grantee, "read", by="setup --revoke-preset")
                company_grant = "read"
            cs.render()
            # Codex low item on D2c-1: revoke is audited in the holder's home, as the grant is.
            audit(str(home), "authority.preset", {"what": "preset revoke", "revoked": [p["id"] for p in mine],
                                                  "no_longer_active": gone, "grantee": grantee,
                                                  "company_grant": company_grant})
            return {"revoked": [p["id"] for p in mine], "no_longer_active": gone, "grantee": grantee,
                    "company_grant": company_grant}
        if not args.yes:
            identity = store.identity() if hasattr(store, "identity") else {}
            raise AuthorityError("not_confirmed", "%s\nPass --yes only after reading this; `%s` asks for you "
                                 "(default no)." % (preset_warning((identity or {}).get("name") or grantee, grantee),
                                                    PRESET_CONFIRM))
        live = [p for p in mine if not p["inert"] and sorted(p["actions"]) == sorted(PRESET_SUPER)]

        def company_write():  # only after the preset root is in effect, never for a refused preset
            if not held or held["mode"] != "write":
                cs.grant(grantee, "write", by=PRESET_GRANT_BY + (":" + held["mode"] if held else ""))

        if live:
            company_write()
            return {"state": "already", "preset": live[0]["id"], "grantee": grantee}
        # Re-confirmation: an inert or outdated preset is replaced in the same batch (all or nothing: a refused
        # new preset leaves the log as it was), never left beside the new one.
        retracted = [p["id"] for p in mine]
        import sys as _sys
        body = {"grantee": grantee, "actions": sorted(PRESET_SUPER), "scope": PRESET_SUPER,
                "sources": [owner_setup_source(home, _sys.argv)],
                "note": "D2c preset 'super', confirmed by the owner at the terminal"}
        batch = [{"kind": "retract", "body": {"target": r, "reason": "owner re-confirmed the preset"}}
                 for r in retracted] + [{"kind": "delegation", "body": body}]
        out = cs.append(batch, author="operator:setup", operator=True)
        company_write()
        cs.render()
    pid = out["ids"][-1]
    audit(str(home), "authority.preset", {"what": "preset super", "preset": pid, "grantee": grantee,
                                          "retracted": retracted})
    return {"state": "done", "preset": pid, "grantee": grantee, "retracted": retracted}


def command(store, args):
    from . import roster
    cmd = args.authority_command
    if cmd == "show":
        st = roster.company_state_for_home(store.home)
        out = []
        for d in sorted(st.get("delegations", {}).values(), key=lambda d: d["seq"]):
            if args.grantee and roster.resolve(st, args.grantee)["id"] != d["grantee"]:
                continue
            out.append(d)
        return out
    if cmd == "ops":
        return store.launch_ops(pending_only=not args.all)
    if cmd == "preset":
        return preset_command(store, args)
    if cmd == "settle":
        from . import install
        try:
            record = store.launch_op(args.op_id)
        except ValueError:
            raise AuthorityError("unknown_op", "no launchd op %s in this home" % args.op_id)
        if record.get("status") != "pending":
            raise AuthorityError("already_settled", "%s is already settled (%s)" % (args.op_id, record.get("outcome")))
        a = actor()
        warrant = None
        if not a["owner"]:  # the same authority that could have run the op may settle it
            kind = record.get("kind")
            # D17a: settle under the action the row records (validated), not a hard-coded one
            action = (record.get("action") or "adapter.manage") if kind == "adapter" else "worker.manage"
            if action not in CATALOGUE or (kind == "adapter") != action.startswith("adapter."):
                raise AuthorityError("bad_record", "%s records unknown action %r" % (args.op_id, action))
            item = record.get("label") if kind == "adapter" else record.get("op")
            if kind == "adapter" and not same_home(store.home, a["home"]):
                # adapter ops are ledgered in the acting session's own home; a session settles only its own
                audit(a["home"], "authority.refused", {"action": action, "what": "settle %s" % args.op_id,
                                                       "actor": a["id"], "run": a["run"], "code": "not_own_ledger"})
                raise AuthorityError("not_own_ledger", "a session settles adapter ops only in its own home",
                                     action=action)

            def covers(scope):
                if action == "adapter.install":
                    # D17a: same coverage as the install: label listed, cwd and every ledgered file under roots
                    roots = scope.get("roots") or []
                    return install.label_covered(item, scope.get("labels")) and bool(record.get("cwd")) \
                        and path_under(record["cwd"], roots) \
                        and all(path_under(f, roots) for f in record.get("files") or [])
                # D16a: a worker op is settled only by a delegation whose homes cover the op's target home
                if kind != "adapter" and not homes_cover(scope.get("homes", []), str(store.home), a["home"]):
                    return False
                if "labels" in scope and not label_matches(item, scope["labels"]):  # D19 patterns
                    return False
                if "ops" in scope and not ("*" in scope["ops"] or item in scope["ops"]
                                           or (item == "restart" and "kickstart" in scope["ops"])):
                    return False
                return True
            res = require(action, home=a["home"], target_home=None if kind == "adapter" else str(store.home),
                          check=covers, what="settle %s" % args.op_id)
            warrant = res["warrant"]
        judged = install.op_evidence(record)
        # D16a: the settle write re-checks run + delegation chain in its own transaction (refusal → row pending)
        settled = fenced(warrant, lambda: store.launch_op_settle(
            args.op_id, judged["outcome"], warrant=warrant, evidence=judged["evidence"], reconciled=True,
            reconciled_by=a.get("id") or "owner", reconciled_run=a.get("run")))
        audit(str(store.home) if a["owner"] else a["home"], "authority.settle",
              {"what": "settle", "op": args.op_id, "outcome": judged["outcome"], "actor": a.get("id") or "owner",
               "run": a.get("run")})
        return settled
    if cmd == "check":
        def ok(scope):
            if args.project and args.project not in scope.get("projects", [args.project]) and "*" not in scope.get("projects", []):
                return False
            if args.mode and "max_mode" in scope:
                modes = MODES if args.action != "company.grant" else COMPANY_MODES
                if args.mode not in modes or modes.index(args.mode) > modes.index(scope["max_mode"]):
                    return False
            if args.target_home and "homes" in scope and not homes_cover(scope["homes"], args.target_home,
                                                                         actor().get("home")):
                return False
            if args.item:
                if "kits" in scope and not path_under(args.item, scope["kits"]):
                    return False
                if "labels" in scope and not label_matches(args.item, scope["labels"]):  # D19 patterns
                    return False
                if "ops" in scope and not ("*" in scope["ops"] or args.item in scope["ops"]):
                    return False
            return True
        if args.action == "kit.run":
            # T10: a kit guard names the kit file it is; the file must exist (no check of a path not yet written).
            if not args.item or not Path(args.item).is_file():
                a = actor()
                if not a["owner"]:
                    audit(a["home"], "authority.refused", {"action": "kit.run", "what": "check %s" % args.item,
                                                           "actor": a["id"], "run": a["run"], "code": "bad_item"})
                raise AuthorityError("bad_item", "kit.run check needs --item <existing kit file>", action="kit.run")
        res = require(args.action, home=store.home, target_home=args.target_home, check=ok,
                      what="check " + " ".join(str(v) for v in (args.project, args.mode, args.target_home, args.item) if v))
        return {"allowed": True, "actor": res["actor"]["id"], "delegation": res["delegation"]}
    if cmd == "delegate" and getattr(args, "export", None):
        return export_root(store, args)
    a = actor()
    if a["owner"] and _company_mode(store):  # P4b1: the owner writes the company log with the relay CLI
        raise AuthorityError("operator_only", "in company mode the owner writes the company log with the relay CLI "
                             "(`company append`; a root: `authority delegate ... --export FILE`, then `company "
                             "append-root FILE`)")
    with _company_for(store) as cs:
        state = cs.state()
        by = check_by(a, getattr(args, "by", None), state)
        if cmd == "policy":
            body = dict(strict_json(args.body), name=args.name, reason=args.reason)
            if args.context_ref:
                body["context_ref"] = args.context_ref
            parse_policy(body)
            if not a["owner"]:  # P1c: audited use of the action that owns this policy (fence: cs.append below)
                # PUB-1 G3: host rules reach every home's sessions, so the writer's runtime.request must cover all
                # member homes ("employees" or "*"), not only named ones.
                every = (lambda sc: bool({"employees", "*"} & set(sc.get("homes") or []))) \
                    if args.name == "host.rules" else (lambda sc: True)
                require(POLICIES[args.name], home=store.home, what="policy %s" % args.name, check=every)
            batch = [{"kind": "policy", "body": body}]
        elif cmd == "retract":
            batch = [{"kind": "retract", "body": {"target": args.id, "reason": args.reason}}]
        else:
            scope = strict_json(args.scope)
            body = {"grantee": args.grantee, "actions": args.actions, "scope": scope}
            if args.note:
                body["note"] = args.note
            if args.parent:
                if args.sources or args.excerpts or args.context_refs:
                    raise AuthorityError("bad_entry", "a child cites its parent, not --source events")
                body["parent"] = args.parent
            else:
                if not a["owner"]:
                    audit(a["home"], "authority.refused", {"what": "roster delegate (root)", "actor": a["id"],
                                                           "run": a["run"], "code": "root_requires_owner"})
                    raise AuthorityError("root_requires_owner", "a root delegation is written by the owner only "
                                         "(D1); record a child with --parent under a root you hold")
                if len(args.sources) != len(args.excerpts):
                    raise AuthorityError("bad_entry", "give one --excerpt per --source, in the same order")
                body["sources"] = verify_sources(store, [{"event": e, "excerpt": x}
                                                         for e, x in zip(args.sources, args.excerpts)])
                if args.context_refs:  # D5: context only; never satisfies the human + non-null-auth check
                    body["context_refs"] = list(args.context_refs)
            batch = [{"kind": "delegation", "body": body}]
        if getattr(args, "dry_run", False) and _company_mode(store):
            raise AuthorityError("company_unsupported", "--dry-run validates against a local company log; in "
                                 "company mode the server validates the write")
        if getattr(args, "dry_run", False):
            # Validate against a throwaway copy of the fold: same checks as append, nothing written.
            cs._validate(cs.entries(), batch, author=("operator:" + by) if a["owner"] else a["id"],
                         operator=a["owner"])
            return {"dry_run": True, "entry": batch[0]}
        if a["owner"]:
            out = cs.append(batch, author="operator:" + by, operator=True, key=getattr(args, "key", None))
        else:
            out = cs.append(batch, author=a["id"], run=a["run"], fence=a["store_path"], key=getattr(args, "key", None))
            audit(a["home"], "authority.policy" if cmd == "policy" else "authority.delegation." + cmd,
                  {"what": cmd, "actor": a["id"], "run": a["run"], "entry": out["ids"][0],
                   **({"name": args.name} if cmd == "policy" else {})})
        cs.render()
        return out
