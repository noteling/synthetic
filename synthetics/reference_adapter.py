#!/usr/bin/env python3
"""Reference channel adapter (Distribution D2b; docs/channel-contract.md v1). Copy it to start your own adapter.

It never imports Synthetics: it runs the `synthetics channel` CLI as a subprocess, as a third-party adapter must.
Inbound: each *.txt file in --inbox is one message from --owner (deciding who the owner is, here by file access, is
the adapter's job; Synthetics only sees the source and sender). Outbound: pending -> claim -> write --outbox/<id>.json
-> ack delivered. A crash between claim and ack leaves the message claimed; the next --instance turns it uncertain,
and the owner reconciles it (never a blind resend).
Install: synthetics setup --adapter NAME --adapter-cmd /abs/python3 -- /abs/reference_adapter.py --inbox D --outbox
D --owner ID --source NAME:file   (setup appends --home H --key-file K).
"""
import argparse, json, os, subprocess, sys, time, uuid


def call(cli, home, key, command, *extra, lines=()):
    argv = cli + ["--home", home, "channel", command] + (["--key-file", key] if key else []) + list(extra)
    text = "".join(json.dumps(line) + "\n" for line in lines)
    done = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=60)
    return done.returncode, [json.loads(x) for x in done.stdout.splitlines() if x.strip()]


def once(a, cli, instance):
    for name in sorted(os.listdir(a.inbox)):
        path = os.path.join(a.inbox, name)
        if not name.endswith(".txt") or not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as handle:
            body = handle.read().strip()
        line = {"v": 1, "source": a.source, "sender": a.owner, "external_id": "file:" + name, "body": body}
        rc, out = call(cli, a.home, a.key_file, "inbound", "--instance", instance, lines=[line])
        if rc == 0 and out and out[0].get("result") in ("accepted", "duplicate"):
            os.replace(path, path + ".done")
    rc, pending = call(cli, a.home, a.key_file, "pending", "--instance", instance)
    for message in pending if rc == 0 else []:
        rc, claimed = call(cli, a.home, a.key_file, "claim", "--instance", instance, "--message", message["message_id"])
        if rc != 0 or not claimed or claimed[0].get("state") != "claimed":
            continue
        out = os.path.join(a.outbox, message["message_id"] + ".json")
        tmp = out + ".tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW  # a planted symlink is refused, not followed
        with open(os.open(tmp, flags, 0o600), "w", encoding="utf-8") as handle:
            json.dump(claimed[0], handle, indent=2)
        os.replace(tmp, out)
        call(cli, a.home, a.key_file, "ack", "--instance", instance,
             lines=[{"v": 1, "message_id": message["message_id"], "outcome": "delivered", "receipt": out}])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for flag in ("--home", "--key-file", "--inbox", "--outbox", "--owner", "--source"):
        p.add_argument(flag, required=True)
    p.add_argument("--synthetics", default=sys.executable + " -m synthetics", help="command that runs the CLI")
    p.add_argument("--poll", type=float, default=2.0)
    p.add_argument("--once", action="store_true")
    a = p.parse_args(argv)
    cli = a.synthetics.split()
    rc, version = call(cli, a.home, None, "version")
    if rc != 0 or not version or 1 not in version[0].get("supported", []):
        sys.exit("synthetics channel version does not support contract v1: %r" % version)
    os.makedirs(a.inbox, mode=0o700, exist_ok=True)
    os.makedirs(a.outbox, mode=0o700, exist_ok=True)
    instance = "reference-" + uuid.uuid4().hex[:12]
    while True:
        once(a, cli, instance)
        if a.once:
            return 0
        time.sleep(a.poll)


if __name__ == "__main__":
    sys.exit(main())
