"""The session run's lease on the company server (storage P3a, P0 r0 4, ruling D2).

In company mode (remoteproject: company.json in the home) a session registers its run with /v1/runs/start before
the brain starts, a daemon thread renews it every 40 s (the lease is 120 s, kept by the database's clock), and the
run is ended with /v1/runs/end in the same finally that ends the brain's run. The server's fence then refuses a
fenced append from a run that ended or stopped renewing (run_inactive).

Nothing here ever fails a session (G1): a start or renewal the server refuses or can't get leaves the session
running, and its fenced project calls then fail on the server (run_inactive) or on the way (project_unreachable).
An end that can't be delivered is kept in the home as one small keyed file (G4) and retried at the next session
start; ends are idempotent on the server, so a second retry of the same end is a no-op. Until it lands the lease
expires by itself.

Single box (no company.json): ``begin`` returns a lease that does nothing: no thread, no network call (G2).
"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
from pathlib import Path

from . import remoteproject

RENEW_SECONDS = 40.0
PENDING_DIR = "company-pending"
_RUN_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")


class _NoLease:
    active = False
    error = None

    def end(self) -> None:
        pass


NO_LEASE = _NoLease()


def _pending_dir(home) -> Path:
    return Path(home) / PENDING_DIR


def _pending_path(home, run_id: str) -> Path:
    return _pending_dir(home) / ("end-%s.json" % run_id)


def _write_pending(home, run_id: str) -> None:
    """Key = the run: writing the same end twice leaves one file."""
    d = _pending_dir(home)
    d.mkdir(mode=0o700, exist_ok=True)
    path = _pending_path(home, run_id)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"run": run_id}, fh)
    os.replace(tmp, path)


def pending_ends(home) -> list[str]:
    d = _pending_dir(home)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("end-*.json")):
        try:
            run = json.loads(p.read_text(encoding="utf-8")).get("run")
        except (OSError, ValueError):
            continue
        if isinstance(run, str) and _RUN_ID.fullmatch(run) and p.name == "end-%s.json" % run:
            out.append(run)
    return out


def _end(config, run_id: str, transport) -> bool:
    """True once the server has the end (or says there is nothing to end); False if it must be retried."""
    try:
        remoteproject.call(config, "POST", "/v1/runs/end", body={"run": run_id}, transport=transport)
        return True
    except remoteproject.ProjectError as exc:
        return exc.code not in ("project_unreachable",)  # a refusal won't change on retry: drop it
    except LookupError:
        return True


def retry_pending(home, config, transport=None) -> int:
    """Deliver ends kept from earlier sessions; returns how many landed."""
    landed = 0
    for run_id in pending_ends(home):
        if _end(config, run_id, transport):
            try:
                _pending_path(home, run_id).unlink()
            except FileNotFoundError:
                pass
            landed += 1
    return landed


class RunLease:
    def __init__(self, home, run_id: str, config, *, transport=None, renew_seconds: float = RENEW_SECONDS):
        self.home = Path(home)
        self.run_id = run_id
        self.config = config
        self.transport = transport
        self.renew_seconds = renew_seconds
        self.active = False  # the server holds a live lease for this run, as far as this side knows
        self.error = None  # the code of the last failure (never its text: G3)
        self._stop = threading.Event()
        self._thread = None
        self._ended = False

    def _post(self, action: str, body: dict) -> bool:
        try:
            remoteproject.call(self.config, "POST", "/v1/runs/" + action, body=body, transport=self.transport)
            return True
        except remoteproject.ProjectError as exc:
            self.error = exc.code
            return False
        except LookupError:
            self.error = "unknown_project"
            return False

    def start(self) -> "RunLease":
        try:
            retry_pending(self.home, self.config, self.transport)
        except OSError:
            pass
        try:
            host = socket.gethostname()[:200]
        except OSError:
            host = ""
        self.active = self._post("start", {"run": self.run_id, "host": host})
        self._thread = threading.Thread(target=self._renew_loop, name="run-lease-renew", daemon=True)
        self._thread.start()
        return self

    def _renew_loop(self) -> None:
        while not self._stop.wait(self.renew_seconds):
            ok = self._post("renew", {"run": self.run_id})
            if ok:
                self.active = True
            elif self.error == "project_unreachable":
                self.active = False  # keep trying: the server may come back inside the lease
            else:
                self.active = False  # run_inactive / run_conflict: the server ended this lease; stop renewing
                return

    def end(self) -> None:
        if self._ended:
            return
        self._ended = True
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if not _end(self.config, self.run_id, self.transport):
            try:
                _write_pending(self.home, self.run_id)
            except OSError:
                pass  # the lease still expires by itself within 120 s
        self.active = False


def begin(home, run_id: str, *, transport=None, renew_seconds: float = RENEW_SECONDS):
    """Start the run's lease in company mode; a no-op lease on a single box. Never raises."""
    if not remoteproject.is_company(home):
        return NO_LEASE
    try:
        config = remoteproject.load_config(home)
    except remoteproject.CompanyConfigError as exc:
        lease = _NoLease()
        lease.error = exc.code  # project calls fail the same way (company_config); the session still runs
        return lease
    if config is None:
        return NO_LEASE
    return RunLease(home, run_id, config, transport=transport, renew_seconds=renew_seconds).start()
