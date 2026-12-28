"""Operator-only credential management. No command accepts a value in argv or returns one."""
import getpass
import sys
import warnings

from . import secretstore as store


def add_parser(sub):
    group = sub.add_parser("secret", help="manage host credentials and access (owner only, docs/secrets.md)")
    commands = group.add_subparsers(dest="secret_command", required=True)
    for name, help_text in (("create", "create a named credential with no grants"),
                            ("rotate", "replace a value and retain grants")):
        p = commands.add_parser(name, help=help_text, allow_abbrev=False)
        p.add_argument("name")
        p.add_argument("--stdin", action="store_true", help="read a single UTF-8 line from a pipe or file")
    commands.add_parser("list", help="show references, versions, grants and role memberships")
    commands.add_parser("access", help="show effective grants for --home")
    audit = commands.add_parser("audit", help="page through credential activity, newest first (100 per page)")
    audit.add_argument("--before", type=int, metavar="SEQ", help="show entries older than this sequence number")
    audit.add_argument("--changes-only", action="store_true", help="omit successful and denied resolutions")
    p = commands.add_parser("grant", help="authorize one purpose for --home or a role", allow_abbrev=False)
    p.add_argument("name")
    p.add_argument("--role", help="grant to this access role instead of the selected employee")
    purpose = p.add_mutually_exclusive_group(required=True)
    purpose.add_argument("--brain-config", metavar="FILE", help="pin a gateway configuration using this name")
    purpose.add_argument("--telegram", action="store_true", help="single-employee Telegram bot")
    commands.add_parser("add-member", help="add --home to an owner-managed access role").add_argument("role")
    commands.add_parser("revoke", help="remove a grant or membership by ID").add_argument("id")
    commands.add_parser("remove", help="delete an ungranted credential").add_argument("name")


def _read_value(stdin):
    try:
        if stdin:
            if sys.stdin.isatty():
                raise store.SecretError("Omit --stdin for a hidden interactive prompt.")
            raw = sys.stdin.buffer.read(store.MAX_BYTES + 3)
            return raw.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8")
        # A redirected stdin or a terminal that cannot disable echo must not expose the value.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass("Credential value (hidden): ")
    except (getpass.GetPassWarning, UnicodeError, OSError, EOFError):
        raise store.SecretError("Cannot read a hidden credential. Use --stdin with one UTF-8 line.") from None


def handle(args, home):
    command = args.secret_command
    if command in ("create", "rotate"):
        return store.put(store.checked_name(args.name), _read_value(args.stdin), rotate=command == "rotate")
    if command == "list":
        return store.inventory()
    if command == "access":
        return store.access(home)
    if command == "audit":
        return store.history(before=args.before, changes_only=args.changes_only)
    if command == "grant":
        scope = store.TELEGRAM
        if args.brain_config is not None:
            from .brainconfig import load
            config = load(args.brain_config)
            if config.connection.get("auth") != {"type": "bearer-secret", "name": args.name}:
                raise store.SecretError("Select a gateway config referencing this credential by name.")
            scope = store.gateway_scope(config.fingerprint)
        return store.grant(args.name, scope, home=home if args.role is None else None, role=args.role)
    if command == "add-member":
        return store.add_member(args.role, home)
    if command == "revoke":
        return store.revoke(args.id)
    if command == "remove":
        return store.remove(args.name)
    raise ValueError("Unknown secret command.")
