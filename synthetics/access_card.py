"""Describe a Doctor selection. No permission decisions, probing or credential resolution."""
from __future__ import annotations

import json


def describe(home, executor, grants, channels, humans):
    """Local operator data: paths and addresses must not be exposed to portal viewers."""
    executor = executor or {}
    sandbox = executor.get("shell_sandbox")
    mode, shell, network = "Unknown", "No reliable executor selection.", "Unknown."
    if sandbox == "host-account":
        mode = "Full access"
        shell = "Host account; no Synthetics shell isolation. Folder limits are instructions."
        network = "Host network; no Synthetics shell restriction."
    elif sandbox == "boxed-shell":
        mode = "Boxed shell (Claude only)"
        if executor.get("shell_default"):
            mode += " — file-only default"
        shell = ("macOS boxed_shell: workspace and checked grants, no native file tools. "
                 "Use clean directories; existing hard links share data. Not available on Codex.")
        network = "Network denied in boxed_shell only."
    elif sandbox == "workspace-write":
        mode = "Restricted shell only"
        shell = ("Codex workspace-write requests write access to workspace and write grants. "
                 "Read limits are instructions, not host-file isolation.")
        network = "Codex shell networking enabled."
    folders = {"read": [], "write": []}
    if grants is None:
        folders = None
    else:
        for row in grants:
            if row.get("revoked_at") is None:
                folders[row["mode"]].append(row["path"])
        for paths in folders.values():
            paths.sort()
    roles = None if humans is None else {
        key: humans[key] for key in ("senders", "channel_prefixes", "secretary_prefixes", "operators")
    }
    return dict(mode=mode, source=executor.get("source"), shell=shell, network=network,
                workspace=str(home / "workspace"), folders=folders, roles=roles, channels=channels,
                sensitive="Assume Keychain reachable; for a hard guarantee use a separate account or VM. "
                          "No assured denial of mail, browser profiles or password stores.",
                host="MCP, adapters and model connections are outside shell restrictions. Treat launchctl, "
                     "git push, job start, open -n and screen.lock as host operations, not granted by this card.",
                inbound="Role matches are not an allowlist. Channel source prefixes describe authenticated "
                        "input; routes are outbound. Check adapter rules for who can actually send.")


def render(card):
    source = {"saved": "saved settings, not live verification", "worker": "worker publication",
              "argument": "preview only"}.get(card["source"], "unknown settings")
    lines = ["Access: %s (%s)" % (card["mode"], source),
             "  Shell: " + card["shell"], "  Network: " + card["network"],
             "  Workspace (write): " + json.dumps(card["workspace"])]
    if "box_refusal" in card:
        lines.append("  " + card["box_refusal"])
    if card["folders"] is None:
        lines.append("  Folder grants: unknown")
    else:
        for mode, paths in card["folders"].items():
            lines.append("  Declared %s: %s" % (mode, json.dumps(paths) if paths else "none"))
    lines.extend(["  " + card["sensitive"], "  " + card["host"], "  " + card["inbound"]])
    roles = card["roles"]
    if roles is None:
        lines.append("  Sender roles: unknown")
    else:
        for label, key in (("Human senders", "senders"), ("Human prefixes", "channel_prefixes"),
                           ("Secretary prefixes", "secretary_prefixes"), ("Operators", "operators")):
            lines.append("  %s: %s" % (label, json.dumps(roles[key], sort_keys=True)))
    lines.append("  Registered channels: " + json.dumps(card["channels"], sort_keys=True))
    return lines
