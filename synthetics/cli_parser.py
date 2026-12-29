"""Argument definitions for the operator CLI."""

import argparse
import os
from pathlib import Path

from . import __version__
from . import channel as channel_contract
from .store import DEFAULT_CHANNEL_DIR


def _finite_usd(text):
    """D18-r2: `limit raise` USD, owner and session, today and --persistent: NaN and +/-inf are refused at parse
    time, before any authorization or state change."""
    from . import authority
    try:
        return authority.finite_usd(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error))


def parser():
    p = argparse.ArgumentParser(description="A continuing digital employee: identity, memory, and work.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--home", default=os.environ.get("SYNTHETICS_HOME", str(Path.home() / ".synthetics" / "default")),
                   help="employee home (default: SYNTHETICS_HOME or ~/.synthetics/default)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("open-chatgpt", help="macOS: request ChatGPT without passing employee environment "
                   "(fully quit any contaminated instance first)")
    steward = sub.add_parser("steward", help="inspect a proposal without approving or running it")
    actions = steward.add_subparsers(dest="steward_command", required=True)
    actions.add_parser("inspect").add_argument("artifact")
    for name in ("init", "reset"):
        actions.add_parser("dry-" + name).add_argument("scope", nargs="+")
    submit = actions.add_parser("dry-submit", allow_abbrev=False)
    submit.add_argument("artifact")
    submit.add_argument("digest")
    submit.add_argument("--all-contributors-listed", action="store_true")
    for name in ("show", "approve", "verify", "revoke"):
        review = actions.add_parser("dry-" + name, allow_abbrev=False)
        review.add_argument("id")
        if name != "show":
            review.add_argument("review_digest")
        if name == "approve":
            review.add_argument("--reviewed-provenance-and-effects", action="store_true")
    from .telegram_cli import add_commands
    from .install import add_commands as add_install_commands
    add_commands(sub)
    add_install_commands(sub)
    from .secret_cli import add_parser as add_secret_parser
    add_secret_parser(sub)
    from .doctor import add_command as add_doctor_command
    add_doctor_command(sub)
    from .postern import add_parser as add_postern_parser
    add_postern_parser(sub)
    from .pennant import add_parser as add_pennant_parser
    add_pennant_parser(sub)
    from .lantern import add_parser as add_lantern_parser
    add_lantern_parser(sub)
    from .jobs import add_parser as add_jobs_parser
    add_jobs_parser(sub)
    from .machine import add_arguments as add_machine_arguments
    add_machine_arguments(sub.add_parser("machine", help="book this computer for work that must run alone"))
    from .companyjoin import add_parser as add_company_parser
    add_company_parser(sub)
    from .upgradecheck import add_parser as add_upgrade_parser
    add_upgrade_parser(sub)
    init = sub.add_parser("init", help="provision one employee and private workspace")
    init.add_argument("--name", required=True)
    init.add_argument("--role", required=True)
    from .file_needs import NEEDS
    init.add_argument("--needs", choices=NEEDS, action="append", default=[],
                      help="declare non-file needs (repeatable); configured Claude requires explicit full")
    init.add_argument("--purpose", default="")
    init.add_argument("--by", help="initial colleague's stable ID (default: --human, else humans.json default_human)")
    init.add_argument("--colleague-name", help="initial colleague's display name (default: their ID)")
    init.add_argument("--human", help="write humans.json naming this human (sender and default_human) for a fresh home")
    init.add_argument("--human-channel", action="append", default=[], dest="human_channels", metavar="PREFIX",
                      help="source prefix of a channel that carries this human's words (repeatable; needs --human)")
    init.add_argument("--profile", help="role profile for this home (writes profile.json; docs/profiles.md); "
                      "default: none")
    init.add_argument("--routines", choices=("default", "none"), default="default",
                      help="default seeds the dream and compact routines (0.2.1 cost defaults); none seeds nothing")

    feed = sub.add_parser("feed", help="deliver a message or other event")
    feed.add_argument("body")
    feed.add_argument("--from", dest="sender", required=True)
    feed.add_argument("--kind", default="message")
    feed.add_argument("--thread")
    feed.add_argument("--reply-to", help="question ID to answer")
    feed.add_argument("--in-reply-to", help="message ID being discussed; does not answer a question")
    feed.add_argument("--source", default="manual")
    feed.add_argument("--external-id", help="source ID, deduplicated on redelivery")
    feed.add_argument("--occurred-at", help="original event time, including UTC offset")
    feed.add_argument("--credential-file", help="channel key file (operator/adapter only); stamps event auth")
    feed.add_argument("--recipient-work-id", help="the receiving employee's work this message concerns (work-<32 hex>)")
    feed.add_argument("--project", help="tag the message for one project; captured when the channel is unbound "
                      "(a binding decides on bound channels)")
    feed.add_argument("--project-by", choices=["feeder", "sender"], default="feeder",
                      help="who set the tag: the feeder (operator/adapter, default) or the peer sender, whose "
                      "write grant on the project is then required")
    ingest = sub.add_parser("ingest", help="read event objects as JSON lines from stdin")
    ingest.add_argument("--credential-file", help="channel key file (operator/adapter only); stamps event auth")
    channel = sub.add_parser("channel", help="authenticated channels: operator provisioning (M22) and the adapter "
                             "contract v1 (M25, docs/channel-contract.md)")
    channel_sub = channel.add_subparsers(dest="channel_command", required=True)
    provision = channel_sub.add_parser("provision", help="generate a channel key file (0600) and register its hash "
                                       "in each --home; never prints the key")
    provision.add_argument("name")
    provision.add_argument("--source-prefix", action="append", required=True, dest="source_prefixes")
    provision.add_argument("--home", action="append", required=True, dest="homes")
    provision.add_argument("--key-dir", default=DEFAULT_CHANNEL_DIR)
    provision.add_argument("--by", default="operator")
    provision.add_argument("--route", action="append", dest="routes", metavar="ADDR",
                           help="recipient address this channel delivers (repeatable); omitted keeps existing routes")
    channel_register = channel_sub.add_parser("register", help="register an existing key file's hash in this home")
    channel_register.add_argument("name")
    channel_register.add_argument("--source-prefix", action="append", required=True, dest="source_prefixes")
    channel_register.add_argument("--key-file", required=True)
    channel_register.add_argument("--by", default="operator")
    channel_register.add_argument("--route", action="append", dest="routes", metavar="ADDR",
                                  help="recipient address this channel delivers (repeatable); omitted keeps routes")
    channel_sub.add_parser("list", help="registered channels (hashes and prefixes only)")
    channel_contract.add_parsers(channel_sub)
    from . import setup as setup_command
    setup_command.add_parser(sub)
    sub.add_parser("status", help="current work, pending questions, and platform limitations")
    sub.add_parser("stop", help="stop the active local worker without discarding work")
    sub.add_parser("outbox", help="read outgoing messages and questions (local delivery)")
    web_parser = sub.add_parser("web", help="Lookout: read-only team page on 127.0.0.1 from shared records (docs/lookout.md)")
    web_parser.add_argument("--root", help="homes root (default: the directory holding --home)")
    web_parser.add_argument("--port", type=int, default=8765)
    web_parser.add_argument("--bind", default="127.0.0.1", help="only 127.0.0.1 is accepted")
    web_parser.add_argument("--desk-port", type=int, help="port of a running answer desk (docs/answer-desk.md); "
                            "adds an \"Answer here\" link to each Needs-you line")
    web_parser.add_argument("--inside", action="store_true",
                            help="also serve the Inside view (what each employee has learned) at a token URL; "
                                 "it reads each home's memories read-only (docs/lookout.md \"Inside\")")
    web_parser.add_argument("--inside-url-file",
                            help="with --inside: where to write the Inside URL, mode 0600 (default ROOT/lookout-inside-url)")
    desk_parser = sub.add_parser("answer-desk", help="#25: local page where the human answers tracked questions "
                                 "(docs/answer-desk.md); the human's own operation, refused in sessions")
    desk_sub = desk_parser.add_subparsers(dest="desk_command", required=True)
    for name, text in (("pair", "print a one-time code (5 min, 5 tries) to pair a browser"),
                       ("serve", "serve the desk on 127.0.0.1"),
                       ("logout-all", "forget every paired browser and any pending code")):
        cmd = desk_sub.add_parser(name, help=text)
        cmd.add_argument("--root", help="homes root (default: the directory holding --home)")
        if name == "pair":
            cmd.add_argument("--human", help="exact default_human to pair (required for mixed homes)")
        if name == "serve":
            cmd.add_argument("--key-file", required=True, help="the lookout-desk channel key (0600)")
            cmd.add_argument("--port", type=int, default=8766)
    # Built here: importing desk_setup would slow every channel call down.
    app_parser = sub.add_parser("desk", help="set up the Desk app for your employees on this Mac "
                                "(docs/desk-setup.md); the owner's own command, refused in sessions")
    app_sub = app_parser.add_subparsers(dest="desk_setup_command", required=True, metavar="{setup,remove}")
    for name, text in (("setup", "set up Desk, update it, or add new employees; safe to run again"),
                       ("remove", "stop the Desk service and delete the files setup added"),
                       ("connect", None),  # run by the app's Connect button
                       ("plan", None), ("apply", None),  # run by the app's own setup screen
                       ("serve", None)):  # run by the launch agent
        cmd = app_sub.add_parser(name, **({"help": text} if text else {}))
        cmd.add_argument("--root", required=name in ("connect", "plan", "apply", "serve"),
                         help="the folder that holds your employees' folders (default: found for you)")
        if name in ("setup", "plan", "apply", "remove"):  # a trial keeps everything in its own folder
            cmd.add_argument("--launch-agents", metavar="FOLDER", help=argparse.SUPPRESS)
            cmd.add_argument("--app-folder", metavar="FOLDER", help=argparse.SUPPRESS)
        if name == "apply":
            cmd.add_argument("--plan", metavar="ID", required=True, help=argparse.SUPPRESS)
        if name in ("setup", "plan", "apply"):
            cmd.add_argument("--human", metavar="ID", help="which owner you are, when the employees have several")
            cmd.add_argument("--port", type=int, help="default: 8766")
            cmd.add_argument("--approvals", choices=("on", "off"),
                             help="approve employees' requests in the app (default: on, or what you chose last)")
    from . import floor as floor_cli
    floor_cli.add_parsers(sub)  # MTG F1
    from . import needs
    needs.add_parsers(sub)
    docket_parser = sub.add_parser("docket", help="read-only: this home's open questions to a person, oldest first")
    docket_parser.add_argument("--person", help="person ID, name or alias (default: humans.json default_human)")
    docket_parser.add_argument("--format", choices=["text", "json"], default="text")
    sub.add_parser("system-prompt", help="read-only: print the system prompt a new session of this home gets "
                   "(shipped prompt + role profile if profile.json is set + host rules + Byline block if "
                   "attribution.json is set)")
    sub.add_parser("inbox", help="read events awaiting attention")
    prof = sub.add_parser("profile", help="role defaults: the owner-chosen shipped profile (profile.json) a session "
                          "of this home starts with (docs/profiles.md)")
    profs = prof.add_subparsers(dest="profile_command", required=True)
    profs.add_parser("show", help="read-only: the home's profile (name, version, sha256) and the shipped profiles")
    pset = profs.add_parser("set", help="owner-only: write <home>/profile.json naming a shipped profile")
    pset.add_argument("name")
    profs.add_parser("clear", help="owner-only: remove <home>/profile.json (no role defaults)")
    app = sub.add_parser("appearance", help="public meeting avatar appearance (docs/appearance.md)")
    apps = app.add_subparsers(dest="appearance_command", required=True)
    apps.add_parser("show", help="read-only: show the effective appearance and any invalid-file warning")
    aset = apps.add_parser("set", help="owner-only: save the public avatar style, portrait preset or accent")
    aset.add_argument("--style", choices=("human", "robot"), help="illustrated human or legacy robot")
    aset.add_argument("--preset", choices=("portrait-01", "portrait-02", "portrait-03"),
                      help="illustrated human preset (selects human style when --style is omitted)")
    aset.add_argument("--accent", help="six-digit #RRGGBB color (quote the # in a shell)")
    apps.add_parser("reset", help="owner-only: remove the override and restore the permanent identity's default")
    byl = sub.add_parser("byline", help="#15 Byline: owner-set attribution (attribution.json) on outbound artifacts "
                         "(docs/byline.md)")
    byls = byl.add_subparsers(dest="byline_command", required=True)
    byls.add_parser("show", help="read-only: the home's attribution config and whether it is valid")
    bset = byls.add_parser("set", help="owner-only: validate and write <home>/attribution.json")
    bset.add_argument("--file", required=True, help="JSON file with {v, line?, trailer?, scopes: {repos, channels}}")
    byls.add_parser("clear", help="owner-only: remove <home>/attribution.json (back to no attribution)")
    btr = byls.add_parser("trailer", help="read-only: print the commit trailer for a handoff (empty if unconfigured)")
    btr.add_argument("--repo", help="print it only if a remote of this repo is in scope")
    bhook = byls.add_parser("hook", help="prepare-commit-msg hook for a repo the employee commits in itself")
    bhooks = bhook.add_subparsers(dest="hook_command", required=True)
    bhi = bhooks.add_parser("install", help="owner, or a session for a repo inside its own home")
    bhi.add_argument("--repo", required=True)
    csg = sub.add_parser("countersign", help="#181 Countersign: owner-written standing grants (countersign.json) "
                         "that approve test clicks (loopback fixture, the-internet.herokuapp.com) without a question "
                         "(docs/countersign.md)")
    csgs = csg.add_subparsers(dest="countersign_command", required=True)
    cgr = csgs.add_parser("grants", help="standing grants")
    cgrs = cgr.add_subparsers(dest="grants_command", required=True)
    cgrs.add_parser("show", help="read-only: whether countersign.json is valid, each grant and its uses so far")
    cgset = cgrs.add_parser("set", help="owner-only: validate and write <home>/countersign.json (0600)")
    cgset.add_argument("--file", required=True, help='JSON file {"grants": [{id, kind, host, names, until, '
                       'max_uses}]}; host loopback or the-internet.herokuapp.com, until at most 7 days ahead')
    cgrs.add_parser("clear", help="owner-only: remove <home>/countersign.json (every click asks again)")
    apol = sub.add_parser("act-policy", help="act policy: clicks and app acts need no question by default; pay is "
                          "refused, sign-in/password asks (act-policy.json, docs/act-policy.md)")
    apols = apol.add_subparsers(dest="act_policy_command", required=True)
    apols.add_parser("show", help="read-only: the effective policy and whether act-policy.json is valid")
    apm = apols.add_parser("mode", help="owner-only: auto (no question unless a stop matches) or ask (every act asks)")
    apm.add_argument("mode", choices=("auto", "ask"))
    aps = apols.add_parser("stop", help="owner-only: set one stop to refuse, ask or off")
    aps.add_argument("name", choices=("pay", "credentials", "send", "destructive"))
    aps.add_argument("action", choices=("refuse", "ask", "off"))
    aph = apols.add_parser("hosts", help="owner-only: sites where every click is refused")
    aph.add_argument("hosts_command", choices=("add", "remove"))
    aph.add_argument("host", help="an exact host, e.g. intranet.example.com")
    send = sub.add_parser("send", help="queue an outgoing message for a configured delivery adapter")
    send.add_argument("to")
    send.add_argument("body")
    send.add_argument("--key", required=True, help="stable key for retry reconciliation")
    send.add_argument("--thread")
    send.add_argument("--in-reply-to")
    send.add_argument("--work-id", help="your own work this message belongs to")
    send.add_argument("--also-work", action="append", dest="work_ids", metavar="WORK",
                      help="with --question: another of your works this question also blocks (repeatable)")
    send.add_argument("--recipient-work-id", help="the recipient's work this message concerns (work-<32 hex>)")
    send.add_argument("--question", action="store_true", help="record a question awaiting an answer")
    send.add_argument("--project", help="tag for one project you hold a write grant on; your body is captured there")
    send.add_argument("--level", choices=("urgent", "normal", "background"),
                      help="message level (#170; default normal): background does not wake the recipient")
    routed = sub.add_parser("question-routed",
                            help="adapter/operator: record the identity a question was routed to (not available to models)")
    routed.add_argument("id", help="question ID in this employee's store")
    routed.add_argument("--to-id", required=True, help="authenticated recipient identity")
    routed.add_argument("--by", required=True, help="adapter or operator recording the route")
    thread = sub.add_parser("thread", help="read both sides of a durable conversation")
    thread.add_argument("id")
    thread.add_argument("--limit", type=int, default=50)
    thread.add_argument("--before", type=int, help="cursor returned by an earlier page")
    handoff = sub.add_parser("handoff-codex", help="import an explicit saved chat as historical context, without replaying messages")
    handoff.add_argument("id", help="exact Codex conversation ID")
    handoff.add_argument("--snapshot", required=True, help="private JSON snapshot path (parent must exist)")
    handoff.add_argument("--thread", help="local conversation ID (default: codex:<id>)")
    handoff.add_argument("--human", help="local human colleague ID (default: humans.json default_human)")
    handoff.add_argument("--codex", default="codex", help="Codex executable")
    history = sub.add_parser("history", help="search received events, including already handled messages")
    history.add_argument("query", nargs="?", default="")
    history.add_argument("--thread")
    history.add_argument("--limit", type=int, default=50)
    event = sub.add_parser("event", help="read the original source of a remembered event")
    event.add_argument("id")
    usage = sub.add_parser("usage", help="per-UTC-day session cost (unknown costs counted separately)")
    usage.add_argument("--all-homes", action="store_true", help="owner: compare employees on this root (7 UTC days vs previous 7)")
    usage.add_argument("--weekly", action="store_true", help="owner: local weekly estimate for this home")
    usage.add_argument("--preview", type=Path, help="with --weekly: try a policy file without installing")
    usage.add_argument("--install-weekly", type=Path, help="owner: install a weekly estimate policy")
    usage.add_argument("--enable-notices", action="store_true", help="with --install-weekly: warn the owner")
    usage.add_argument("--enable-pacing", action="store_true", help="with --enable-notices: pace optional work")
    usage.add_argument("--clear-weekly", action="store_true", help="owner: remove the weekly policy")
    usage.add_argument("--days", type=int, default=7)
    limit = sub.add_parser("limit", help="operator override for the worker's daily soft limit")
    limit_sub = limit.add_subparsers(dest="limit_command", required=True)
    limit_raise = limit_sub.add_parser("raise", help="set today's (or --date's) UTC soft limit; 0 disables it for that day")
    limit_raise.add_argument("usd", type=_finite_usd)
    limit_raise.add_argument("--date", help="UTC day YYYY-MM-DD (default today)")
    limit_raise.add_argument("--by", help="display label (owner default operator; a session must name itself)")
    limit_raise.add_argument("--persistent", action="store_true",
                             help="change the worker's persistent daily_limit (a runtime request applied at idle) "
                                  "instead of today's override")
    limit_raise.add_argument("--reason", help="reason recorded with a --persistent request")
    limit_raise.add_argument("--key", help="idempotency key for a --persistent request")
    limit_resume = limit_sub.add_parser("resume", help="clear a recent-failures pause after inspecting the runs; also tries a provider (quota) pause now")
    limit_resume.add_argument("--by", help="display label (owner default operator; a session must name itself)")
    sub.add_parser("backfill-cost", help="recover cost of failed runs from retained Claude output (idempotent)")
    runs = sub.add_parser("runs", help="read recent work-session outcomes")
    runs.add_argument("--limit", type=int, default=10)
    clear = sub.add_parser("zoom-clear", help="operator only: release a settled Zoom dispatch guard")
    clear.add_argument("attempt")
    audit = sub.add_parser("audit", help="inspect recorded changes")
    audit.add_argument("--limit", type=int, default=30)

    entity = sub.add_parser("entity", help="introduce or update a colleague, project, or concept")
    entity.add_argument("id")
    entity.add_argument("--name", required=True)
    entity.add_argument("--kind", choices=["person", "project", "concept", "organization", "system"], required=True)
    entity.add_argument("--description", default="")
    access = sub.add_parser("access", help="provision or inspect intended filesystem access")
    access_sub = access.add_subparsers(dest="access_command", required=True)
    access_sub.add_parser("list")
    grant = access_sub.add_parser("grant")
    grant.add_argument("path")
    grant.add_argument("--mode", choices=["read", "write"], required=True)
    grant.add_argument("--purpose", required=True)
    grant.add_argument("--by", help="default: humans.json default_human")
    revoke = access_sub.add_parser("revoke")
    revoke.add_argument("id")
    revoke.add_argument("--by", help="default: humans.json default_human")
    entities = sub.add_parser("entities", help="find known people and other entities")
    entities.add_argument("query", nargs="?", default="")
    remember = sub.add_parser("remember", help="record a fact, belief, preference, or procedure")
    remember.add_argument("subject")
    remember.add_argument("predicate")
    remember.add_argument("value")
    remember.add_argument("--kind", choices=["fact", "belief", "preference", "procedure"], default="fact")
    remember.add_argument("--source", required=True)
    remember.add_argument("--replaces")
    recall = sub.add_parser("recall", help="search memory across projects")
    recall.add_argument("query", nargs="?", default="")
    recall.add_argument("--subject")
    recall.add_argument("--history", action="store_true")
    recall.add_argument("--match", choices=("any", "all"), default="any")

    work = sub.add_parser("work", help="assign or inspect ongoing work")
    ws = work.add_subparsers(dest="work_command", required=True)
    add = ws.add_parser("add")
    add.add_argument("title")
    add.add_argument("--description", default="")
    add.add_argument("--priority", type=int, default=0)
    add.add_argument("--key")
    ws.add_parser("list")
    get = ws.add_parser("get")
    get.add_argument("id")
    update = ws.add_parser("update")
    update.add_argument("id")
    update.add_argument("--status", choices=["ready", "waiting", "done", "cancelled"])
    update.add_argument("--note")
    update.add_argument("--waiting-for")
    update.add_argument("--wake-at")
    update.add_argument("--priority", type=int)
    update.add_argument("--evidence", action="append", nargs=2, metavar=("LEVEL", "REF"),
                        help="completion evidence (repeatable): level attempted|observed|verified and an event, run, "
                             "question, message, memory or work ID, a file path, or a receipt:/https: reference")
    update.add_argument("--cancel-reason", help="required with --status cancelled")
    update.add_argument("--override", metavar="REASON",
                        help="operator only: close without citable evidence; recorded as level operator-override")
    rt = sub.add_parser("runtime", help="inspect or request changes to persisted worker settings (M19)")
    rts = rt.add_subparsers(dest="runtime_command", required=True)
    rts.add_parser("show")
    rreq = rts.add_parser("request", help="operator or manager only: queue a restart of this home's worker")
    rreq.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                      help="claude, model, budget, timeout, poll, retry, daily_limit, limit_notify (none clears), "
                           "limit_allow (comma-separated), stuck_flag_hours (operator/delegated only, #157), "
                           "context_budget (JSON {mode, R, total, caps}; operator/delegated only, #164)")
    rreq.add_argument("--reason", required=True)
    rreq.add_argument("--by", required=True, help="who is asking; recorded and notified of the outcome")
    rreq.add_argument("--key")
    wake = sub.add_parser("wake", help="request attention without creating an assignment")
    wake.add_argument("reason")
    remind = sub.add_parser("remind", help="schedule a future event (time needs UTC offset)")
    remind.add_argument("at")
    remind.add_argument("reason")
    remind.add_argument("--work-id")
    remind.add_argument("--key", required=True)

    from .rostercli import add_parser as add_roster_parser
    add_roster_parser(sub)
    from .authority import add_parser as add_authority_parser
    add_authority_parser(sub)
    rtn = sub.add_parser("routine", help="RTN routines (docs/routines.md): seed, cadence, restore and teardown are "
                         "owner-only; list reads this home")
    rts_ = rtn.add_subparsers(dest="routine_command", required=True)
    rseed = rts_.add_parser("seed", help="idempotent: create missing routine works, never touch existing ones")
    rseed.add_argument("--kinds", required=True, help="comma-separated: hourly-check, team-review, dream")
    rseed.add_argument("--every", action="append", default=[], metavar="KIND=MIN",
                       help="cadence in minutes (default 60, minimum 5)")
    rseed.add_argument("--dream-at", help="dream time HH:MM UTC (default 01:30)")
    rseed.add_argument("--first", action="append", default=[], metavar="KIND=WHEN",
                       help="first wake for a newly created kind only: ISO-8601Z or +MIN, from now+1 min to now+every")
    rcad = rts_.add_parser("cadence", help="change one routine's every_minutes (from the next re-arm)")
    rcad.add_argument("kind")
    rcad.add_argument("minutes", type=int)
    ridle = rts_.add_parser("idle-skip", help="owner switch: let an hourly review skip a due time when nothing "
                            "changed since its last review (a full review still runs every --full-every due times)")
    ridle.add_argument("kind", help="hourly-check or team-review")
    ridle.add_argument("state", choices=("on", "off"))
    ridle.add_argument("--full-every", type=int, default=None, help="run a full review at least every N due times "
                       "(default 4; 1 = never skip)")
    rres = rts_.add_parser("restore", help="clear a quarantine (failures stay) or reopen a closed routine")
    rres.add_argument("kind")
    rtd = rts_.add_parser("teardown", help="cancel routines before `worker remove` (no routine_closed flag after)")
    rtd.add_argument("kinds", nargs="*")
    rtd.add_argument("--all", action="store_true")
    rtd.add_argument("--reason", default="routine teardown")
    rts_.add_parser("list", help="routines, their flags and the manager route")
    rver = rts_.add_parser("verify", help="Ledgerline (i17 E3): check a dream run's covered_through against its "
                           "since= pages and event_get chunks; read-only")
    rver.add_argument("run")
    rver.add_argument("--spill-bytes", type=int, default=None,
                      help="predicted client display threshold in bytes (default 32000, F2 max_bytes)")
    rprune = sub.add_parser("prune-runs", help="E4 (docs/ledgerline.md): delete old runs/ files (never pinned, "
                                               "running or the newest 50); a session: its own home only, audited")
    rprune.add_argument("--dry-run", action="store_true", help="list what would go; delete and audit nothing")
    rprune.add_argument("--keep-days", type=float, default=None, help="owner only; default runtime.json runs_keep_days or 30")
    rprune.add_argument("--max-mb", type=float, default=None, help="owner only; default runtime.json runs_max_mb or 200")
    exp = sub.add_parser("export", help="Ledgerline (i17 E2): read-only JSON-lines export, allow-listed, no bodies")
    exps = exp.add_subparsers(dest="export_command", required=True)
    expr = exps.add_parser("runs", help="runs, their MCP receipts (E1 facts) and, with --audit, audit rows")
    which = expr.add_mutually_exclusive_group()
    which.add_argument("--run")
    which.add_argument("--since", help="runs started at or after this ISO timestamp")
    expr.add_argument("--audit", action="store_true", help="also export audit rows (allow-listed fields + data_sha256)")
    expr.add_argument("--out", help="write to this file (0600) instead of stdout")
    homep = sub.add_parser("home", help="Satchel (docs/satchel.md): extract this home into one archive with secrets "
                                        "masked, or verify an archive; operator only")
    homes_ = homep.add_subparsers(dest="home_command", required=True)
    hext = homes_.add_parser("extract", help="write satchel-<id>-<stamp>.tar into --out (read-only on the home)")
    hext.add_argument("--out", required=True, help="existing directory for the finished archive")
    hext.add_argument("--timeout", type=float, default=None, help="snapshot timeout in seconds (default 600)")
    hext.add_argument("--move", action="store_true",
                      help="deliberate migration: refuse while the worker/adapters run, then seal this home")
    hver = homes_.add_parser("verify", help="check an archive: sums, database, row counts, run chains, masks")
    hver.add_argument("archive")
    hrec = homes_.add_parser("recreate", help="recreate the archived employee into the empty home --home; never "
                                              "starts, installs or re-grants anything (see REPROVISION.md)")
    hrec.add_argument("archive")
    hrec.add_argument("--into", required=True, help="the new, empty home directory (not --home, so a forgotten "
                                                    "flag cannot fall back to the default home)")
    hrec.add_argument("--map", action="append", default=[], metavar="OLD=NEW",
                      help="rewrite a path prefix in the re-provision commands (repeatable)")
    hrec_kind = hrec.add_mutually_exclusive_group(required=True)
    hrec_kind.add_argument("--from-move", action="store_true", help="the archive came from `home extract --move`")
    hrec_kind.add_argument("--source-lost", action="store_true",
                           help="restore a backup archive because the source home is lost (needs --attest)")
    hrec.add_argument("--attest", help="why the source is lost; written to the new home's audit log")
    homes_.add_parser("held", help="list outbox messages held after a backup restore")
    hrel = homes_.add_parser("release", help="release a held message so adapters may deliver it")
    hrel.add_argument("id")
    hrel.add_argument("--by", help="default: humans.json default_human")
    hdrop = homes_.add_parser("drop", help="never send this message (held, or not held and delivered nowhere; #140): recorded failed")
    hdrop.add_argument("id")
    hdrop.add_argument("--reason", required=True)
    hdrop.add_argument("--by", help="default: humans.json default_human")
    hcap = homes_.add_parser("release-captures", help="release project captures held after a backup restore")
    hcap.add_argument("--by", help="default: humans.json default_human")
    proj = sub.add_parser("project", help="project memory (M21): bindings, capture, grants, redaction, export")
    ps = proj.add_subparsers(dest="project_command", required=True)
    pbind = ps.add_parser("bind", help="capture a thread/source into project P from now on (allowed in a session; "
                                       "audited; no back-dating)")
    pbind.add_argument("project")
    pbind.add_argument("--thread")
    pbind.add_argument("--source-prefix", dest="source_prefixes", action="append", default=[],
                       help="repeatable; an event matches if its source starts with any prefix")
    pbind.add_argument("--by", required=True)
    pbind.add_argument("--reason", required=True)
    punbind = ps.add_parser("unbind", help="end a binding (prospective; audited)")
    punbind.add_argument("binding")
    punbind.add_argument("--by", required=True)
    punbind.add_argument("--reason", required=True)
    pbindings = ps.add_parser("bindings", help="list this home's bindings")
    pbindings.add_argument("--all", action="store_true", help="include ended bindings")
    pdrain = ps.add_parser("capture-drain", help="retry pending captures from this home's outbox")
    pdrain.add_argument("--limit", type=int, default=50)
    ps.add_parser("mirror-drain", help="owner only, company mode: drain the host mirror now, then drop the reader "
                                       "markers of retired or removed employees (storage P4a)")
    from .projects import GRANT_MODES
    pgrant = ps.add_parser("grant", help="owner, or a session holding project.grant (docs/authority.md): grant an employee " + ", ".join(GRANT_MODES)
                           + " on project P")
    pgrant.add_argument("project")
    pgrant.add_argument("employee")
    pgrant.add_argument("--mode", choices=list(GRANT_MODES), required=True)
    pgrant.add_argument("--by", required=True)
    pgrants = ps.add_parser("grants", help="list a project's grants")
    pgrants.add_argument("project")
    predact = ps.add_parser("redact", help="owner, or a session holding project.redact: remove a source entry's bytes or a Board post's text "
                             "(hash tombstone kept; copies already fed into homes are not removed)")
    predact.add_argument("project")
    predact.add_argument("entry")
    predact.add_argument("--reason", required=True)
    predact.add_argument("--by", required=True)
    pexport = ps.add_parser("export", help="bring log.jsonl up to date (--rebuild rewrites it)")
    pexport.add_argument("project")
    pexport.add_argument("--rebuild", action="store_true")
    pview = ps.add_parser("view", help="print the generated read-only Markdown view (needs read access in a "
                                       "session); --write regenerates <project dir>/view.md")
    pview.add_argument("project")
    pview.add_argument("--as-of", dest="as_of", type=int, help="render the log as of seq N")
    pview.add_argument("--out", help="write the view to this file instead of stdout")
    pview.add_argument("--write", action="store_true", help="regenerate view.md at head")
    ppush = ps.add_parser("push", help="owner only (storage P5a): carry this host's project log to the company "
                                       "server. --out FILE writes the bundle; the owner then runs `relay project "
                                       "import TENANT P FILE --by NAME`; --confirm FILE checks the server and renames "
                                       "the local log aside. The company log (roster company push) goes last")
    ppush.add_argument("project", nargs="?")
    ppush.add_argument("--out", metavar="FILE", help="step 1: write the bundle (0600, new file, outside any git tree)")
    ppush.add_argument("--confirm", metavar="FILE", help="step 3, in company mode: check heads and fold, rename the "
                                                         "local log to memory.sqlite3.pushed-<head>-<utc>")
    ppush.add_argument("--all", action="store_true", help="step 1 for every project with entries: --out names a new "
                                                          "directory, one P.bundle per project")
    ppull = ps.add_parser("pull", help="owner only (storage P5b): load project P from a bundle (the relay's `project "
                                       "export TENANT P --out FILE`) into an empty local log; every home on the root "
                                       "must be out of company mode")
    ppull.add_argument("project")
    ppull.add_argument("--from", dest="from_file", metavar="FILE", required=True)
    pimport = ps.add_parser("import", help="operator only: load a log.jsonl into an empty project store")
    pimport.add_argument("project")
    pimport.add_argument("jsonl")

    for name, help_text in [("run", "work for a bounded number of sessions"),
                            ("serve", "stay available; act on events, work, and follow-ups")]:
        runner = sub.add_parser(name, help=help_text)
        runner.add_argument("--brain-config", metavar="CONFIG_JSON",
                            help="owner-provisioned executor and model connection JSON; pins selection for this worker")
        runner.add_argument("--brain", choices=["claude", "codex"], default="claude", help="reasoning executor")
        runner.add_argument("--claude", default="claude", help="Claude executable")
        runner.add_argument("--codex", default="codex", help="Codex executable")
        runner.add_argument("--model", help="executor model (default: Claude Opus, or Codex CLI default)")
        runner.add_argument("--timeout", type=float, default=300,
                            help="idle seconds (default 300); streaming hard cap 4x, non-stream fixed limit")
        runner.add_argument("--budget", type=float, default=100.0,
                            help="Claude API-equivalent USD session cap, not a subscription charge; "
                                 "Codex has no dollar-cap capability")
        if name == "run":
            runner.add_argument("--turns", type=int, default=1)
        else:
            runner.add_argument("--poll", type=float, default=3)
            runner.add_argument("--retry", type=float, default=60)
            runner.add_argument("--daily-limit", type=float, default=75.0,
                                help="soft USD limit per UTC day checked before each session; 0 disables")
            runner.add_argument("--limit-notify", help="recipient of one pause notice per day")
            runner.add_argument("--limit-allow", action="append", default=[],
                                help="sender whose authenticated Telegram messages are admitted during a daily-limit pause")
            runner.add_argument("--runtime-config", metavar="HOME/runtime.json",
                                help="M19: read persisted settings from HOME/runtime.json (then runtime.last-good.json); "
                                     "the other options become the baseline")
            runner.add_argument("--allow-model", action="append", default=[],
                                help="model a runtime request may select (repeatable; default: the baseline --model)")
            runner.add_argument("--allow-claude", action="append", default=[],
                                help="claude executable a runtime request may select, compared by realpath "
                                     "(repeatable; default: the baseline --claude)")
            runner.add_argument("--allow-codex", action="append", default=[],
                                help="owner-provisioned Codex executable paths runtime requests may select "
                                     "(default for a Codex worker: its --codex executable)")
            runner.add_argument("--restart-mode", choices=["kickstart", "exit"], default="kickstart",
                                help="how a runtime request restarts the job: launchctl kickstart -k, or exit 75 "
                                     "for KeepAlive{SuccessfulExit:false} to relaunch")
    return p
