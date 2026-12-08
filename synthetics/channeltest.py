"""Distribution D2b: the channel contract self-test and the doctor adapter handshake (reviews/distribution
P0-r1-addendum.md "D2b (b)", Codex ruling B1 event-3f4b2803).

``selftest(key_file)`` proves that a channel key file and this install's `synthetics channel` surface work end to
end, without touching any real home or message:

  1. a scratch home is created in a fresh 0700 temporary directory and a scratch channel is registered there with
     the SAME key hash as ``key_file`` (only the hash; the key is never printed or copied);
  2. one scratch outbox message is queued to a scratch recipient;
  3. the CLI is run as an adapter runs it: ``channel version``, ``channel inbound`` (one line), ``channel pending``,
     ``channel claim`` and ``channel ack`` (delivered), each as a child process with no session environment;
  4. the scratch store must then show the inbound event and the message delivered;
  5. the temporary directory is removed.

It reports and never fixes. It checks the key file, the CLI and the interpreter an adapter will call; it cannot
check a third-party adapter's own code (its SSO, its owner filter), which stays that adapter's job (addendum §4).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .store import SESSION_ENV, Store, read_credential_file

SCRATCH_CHANNEL = "selftest"
SCRATCH_PREFIX = "selftest:"
SCRATCH_TO = "selftest-owner"
SCRATCH_INSTANCE = "selftest"
STEP_TIMEOUT = 30.0
ROOT = Path(__file__).resolve().parent.parent


def _child_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("SYNTHETICS_SESSION") and k != SESSION_ENV}
    env.pop("SYNTHETICS_HOME", None)
    return env


def _lines(text):
    out = []
    for line in (text or "").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append({"unparsed": line[:200]})
    return out


def registered_channel(home, digest):
    """The channel record in ``home`` whose key hash is ``digest``, read only (sqlro), or None."""
    from .sqlro import connect_ro
    db = Path(home) / "state.sqlite3"
    if not db.exists():
        return None
    conn = connect_ro(db)
    try:
        rows = conn.execute("SELECT data FROM channels").fetchall()
    except Exception:  # an old home without the table
        return None
    finally:
        conn.close()
    for (data,) in rows:
        record = json.loads(data)
        if record.get("key_sha256") == digest:
            return record
    return None


def selftest(key_file, python=None, runner=None, timeout=STEP_TIMEOUT, home=None):
    """{ok, key_file, steps: [{step, ok, detail}], failed?}. Never raises for a failed step.

    With ``home``, the key must also match a channel registered there (read only); the round trip itself always
    runs on the scratch home."""
    runner = runner or subprocess.run
    python = python or sys.executable
    steps = []
    result = {"ok": False, "key_file": str(key_file), "steps": steps}

    def step(name, ok, detail):
        steps.append({"step": name, "ok": bool(ok), "detail": detail})
        if not ok and "failed" not in result:
            result["failed"] = name
        return bool(ok)

    try:
        credential = read_credential_file(key_file)
        digest = Store.credential_hash(credential)
    except (OSError, ValueError) as error:
        step("key_file", False, str(error))
        return result
    step("key_file", True, "readable by the owner only, %d bytes" % len(credential))
    if home is not None:
        record = registered_channel(home, digest)
        if not step("registered", record is not None, "channel %s in %s, routes %s" % (
                record["id"], home, ",".join(record.get("routes") or []) or "none") if record else
                "the key matches no channel registered in %s" % home):
            return result
    scratch = Path(tempfile.mkdtemp(prefix="synthetics-selftest-"))
    try:
        home = scratch / "home"
        with Store(home) as store:
            store.initialize("selftest", "channel contract self-test (scratch home)")
            store.channel_register(SCRATCH_CHANNEL, digest, [SCRATCH_PREFIX], "selftest", routes=[SCRATCH_TO])
            sent = store.message_send(SCRATCH_TO, "synthetics channel selftest: scratch message", key="selftest")

        def call(command, *extra, stdin_text="", keyed=True):
            argv = [python, "-B", "-m", "synthetics", "--home", str(home), "channel", command]
            if keyed:
                argv += ["--key-file", str(Path(key_file).expanduser().absolute()), "--instance", SCRATCH_INSTANCE]
            argv += list(extra)
            try:
                done = runner(argv, input=stdin_text, capture_output=True, text=True, timeout=timeout,
                              env=_child_env(), cwd=str(ROOT))
            except (subprocess.TimeoutExpired, OSError) as error:
                return None, [], "%s: %s" % (type(error).__name__, error)
            return done.returncode, _lines(done.stdout), (done.stderr or "").strip()[-300:]

        rc, out, err = call("version", keyed=False)
        version = out[0] if out else {}
        if not step("version", rc == 0 and 1 in (version.get("supported") or []),
                    "contract v%s, features %s" % (version.get("v"), ",".join(version.get("features") or []))
                    if rc == 0 else "rc=%s %s" % (rc, err)):
            return result
        line = {"v": 1, "source": SCRATCH_PREFIX + "dm", "sender": SCRATCH_TO, "external_id": "selftest-inbound-1",
                "body": "synthetics channel selftest: scratch inbound"}
        rc, out, err = call("inbound", stdin_text=json.dumps(line) + "\n")
        accepted = rc == 0 and len(out) == 1 and out[0].get("result") == "accepted"
        if not step("inbound", accepted, "accepted as %s" % out[0].get("event_id") if accepted else
                    "rc=%s %s %s" % (rc, json.dumps(out)[:300], err)):
            return result
        rc, out, err = call("pending")
        listed = rc == 0 and [m.get("message_id") for m in out] == [sent["id"]]
        if not step("pending", listed, "lists the scratch message" if listed else
                    "rc=%s %s %s" % (rc, json.dumps(out)[:300], err)):
            return result
        rc, out, err = call("claim", "--message", sent["id"])
        claimed = rc == 0 and len(out) == 1 and out[0].get("state") == "claimed"
        if not step("claim", claimed, "claimed" if claimed else "rc=%s %s %s" % (rc, json.dumps(out)[:300], err)):
            return result
        ack = {"v": 1, "message_id": sent["id"], "outcome": "delivered", "receipt": "selftest"}
        rc, out, err = call("ack", stdin_text=json.dumps(ack) + "\n")
        acked = rc == 0 and len(out) == 1 and out[0].get("state") == "delivered"
        if not step("ack", acked, "delivered" if acked else "rc=%s %s %s" % (rc, json.dumps(out)[:300], err)):
            return result
        with Store(home) as store:
            events = [e for e in store._all("events") if (e.get("source") or "").startswith(SCRATCH_PREFIX)]
            delivery = {m["id"]: m.get("delivery") for m in store.outbox_list()}.get(sent["id"])
        step("recorded", len(events) == 1 and delivery == "delivered",
             "scratch store has %d inbound event(s); message %s" % (len(events), delivery))
        result["ok"] = all(s["ok"] for s in steps)
        return result
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def adapter_plists(agents_dir, home):
    """Adapter launch agents for ``home`` that name a key file: [(label, plist, key_file)]. Read only.

    An adapter installed by `setup --adapter` runs ``CMD [ARGS] --home H --key-file K``; Postern's config-file form
    and other shapes have no ``--key-file`` in argv and are skipped (the handshake is for bring-your-own adapters)."""
    from . import install, readiness
    found = []
    base = Path(agents_dir).expanduser()
    try:
        names = sorted(p.name for p in base.iterdir() if p.name.startswith(install.ADAPTER_PREFIX)
                       and p.name.endswith(".plist"))
    except OSError:
        return found
    home = str(Path(home).resolve())
    for name in names:
        label = name[:-len(".plist")]
        plist, _ = readiness.read_plist(base, label)
        argv = [str(a) for a in (plist or {}).get("ProgramArguments") or []]
        pairs = {argv[i]: argv[i + 1] for i in range(len(argv) - 1) if argv[i] in ("--home", "--key-file")}
        if "--key-file" not in pairs or "--home" not in pairs:
            continue
        try:
            mine = str(Path(pairs["--home"]).expanduser().resolve()) == home
        except OSError:
            mine = False
        if mine:
            found.append((label, plist, pairs["--key-file"]))
    return found


def run_cli(args):
    """`synthetics channel selftest --key-file K [--json]`: exit 0 when every step passed, 1 otherwise."""
    if os.environ.get(SESSION_ENV):
        print(json.dumps({"v": 1, "result": "rejected", "error": {
            "code": "in_session", "message": "channel selftest is an owner command and is refused inside an "
                                             "employee session (%s is set)." % SESSION_ENV}}))
        return 2
    if not args.key_file:
        print(json.dumps({"v": 1, "result": "rejected", "error": {"code": "auth_failed",
                                                                  "message": "--key-file is required"}}))
        return 2
    result = selftest(args.key_file)
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        for item in result["steps"]:
            print("%-9s %-4s %s" % (item["step"], "ok" if item["ok"] else "FAIL", item["detail"]))
        print("SELFTEST OK" if result["ok"] else "SELFTEST FAILED at %s" % result.get("failed"))
    return 0 if result["ok"] else 1
