"""Exclusive publication and readback for owner-run delegated hires."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from . import authority, hire, install, runtime, service
from .hire_profiles import _check
from .hire_setup import _save
from .store import Store


def _report(home, argv):
    return json.loads(subprocess.check_output(
        install.module_prefix(home) + ["doctor", "--json"] + argv,
        cwd=install.ROOT, timeout=60, stderr=subprocess.DEVNULL))


def doctor(pending, *, candidate):
    expected = pending.expected
    args = (["--brain-config", expected["brain_config"], "--relay-routes", str(pending.candidate)]
            if candidate else ["--relay-routes", str(pending.routes)])
    report = _report(Path(pending.plan["home"]), args)
    executor = report["executor"]
    digest = expected["brain_config_sha256"]
    _check(executor["config_sha256"] == digest and executor["adapter"] == "codex-cli"
           and executor["protocol"] == "chatgpt-login" and executor["shell_sandbox"] == "host-account"
           and not any(f["level"] == "error" or "route" in f["code"] for f in report["findings"])
           and (candidate or report["active_runtime"]["brain_config_sha256"] == digest), "doctor")


def _cleanup(ctl, label, path, owned):
    owned()
    job = ctl.job(label)
    if job[0] != "absent":
        _check(job[0] in ("running", "stopped") and ctl.pid(path) == job[1], "cleanup")
        owned()
        ctl.bootout(label)
        for _ in range(40):
            if ctl.job(label)[0] == "absent":
                break
            time.sleep(.25)
    _check(ctl.job(label)[0] == "absent", "cleanup")
    owned()
    path.unlink()


def _running(ctl, label, home, expected):
    for _ in range(30):
        state = runtime.read_state(home)
        if state and ctl.job(label) == ("running", state["pid"]):
            _check(state["effective"] == expected and state["source"] == "file"
                   and state["label"] == label and not state["problems"] and not state["probation"]
                   and state["policy"]["allowed_claude"] == [], "runtime")
            return state["pid"]
        time.sleep(1)
    raise hire.HireError("hire_worker", "start not confirmed")


def launch(pending, ctl, relay_check, stage):
    _check(authority.SESSION_ENV not in os.environ and authority.HOME_ENV not in os.environ, "session")
    stage("worker")
    plan, expected = pending.plan, pending.expected
    home = Path(plan["home"])
    label = install.worker_label({"id": plan["employee"]})
    pending.verify()
    record = hire.read_record(home)
    humans = authority.humans_now(home)[0]
    argv = install.worker_argv(home, None, None, expected["budget"], expected["timeout"],
                               expected["poll"], expected["daily_limit"], expected["limit_notify"],
                               runtime_config=True, brain_config=expected["brain_config"])
    path, logs, definition = service.prepare_launch_agent(
        label, argv, install.ROOT, home / "services", pending.agents,
        keep_alive="on-failure", environment=install.service_environment())
    with tempfile.TemporaryDirectory(dir=pending.agents.parent) as tmp:
        source = Path(tmp) / path.name
        _save(source, definition)

        def owned():
            _check(not path.is_symlink() and path.samefile(source)
                   and path.read_bytes() == definition, "ownership")

        relay_check()
        pending.verify()
        _check(ctl.job(label)[0] == "absent", "worker")
        logs.mkdir(mode=0o700)
        os.link(source, path)
        try:
            owned()
            ctl.bootstrap(path)
            stage("verify")
            pid = _running(ctl, label, home, expected)
            doctor(pending, candidate=False)
            files, channels = pending.staged
            for name, raw in files.items():
                _check(not (home / name).is_symlink() and (home / name).read_bytes() == raw, "verify")
            with Store(home) as store:
                _check(store.channel_list() == channels, "verify")
            pending.verify_routes()
            relay_check()
            owned()
            _check(ctl.pid(path) == pid and ctl.job(label) == ("running", pid)
                   and authority.humans_now(home)[0] == humans and hire.read_record(home) == record,
                   "verify")
            return True
        except BaseException:
            try:
                _cleanup(ctl, label, path, owned)
            except Exception as exc:
                raise hire.HireError("hire_cleanup", "cleanup uncertain") from exc
            raise
