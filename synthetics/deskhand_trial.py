"""Owner-coordinated Deskhand worker self-test only. No general browser action API."""
import fcntl
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from . import deskhand as d

PAGE = b"""<!doctype html><title>Deskhand</title>
<button onclick="this.remove();document.querySelector('input').hidden=false">Reveal sample</button>
<input hidden type="text" aria-label="Sample note" placeholder="Sample note" autocomplete="off">"""


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != self.server.route or self.headers.get_all("Host") != [self.server.authority]:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                         "form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(PAGE)


def open_fixture(url):
    subprocess.run(["/usr/bin/open", "-b", "com.apple.Safari", url], check=True, timeout=10,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3)


def run(cfg, root, url, opener):
    """stdout goes to jobrun's exclusive log.txt. Never serialize a helper response."""
    path = str(root / "main.png")

    def idle():
        return (d._idle() or 0) >= 600

    def idle_after(action):
        # HIDIdleTime cannot attribute input. Only a verified fill can have
        # posted keys. Never replay it or waive the full idle requirement.
        sample = d._idle()
        if sample is None or not 0 <= sample < float("inf"):
            return False
        if sample >= 600 or action != "fill":
            return sample >= 600
        start = time.monotonic()
        for minimum in range(10, 601, 10):
            time.sleep(10)
            elapsed = time.monotonic() - start
            if elapsed > 615 or not max(minimum, elapsed) <= (d._idle() or 0) < float("inf"):
                return False
        return True

    def invoke(args):
        report = d._launch(cfg)(args)
        if report.get("exit") != 0:
            raise ValueError
        return report

    def perform(action):
        if action == "preflight":
            r = invoke(["--preflight"])
            return all(r.get(k) is True for k in ("accessibility", "post_event", "screen_recording"))
        if action == "open":
            opener(url)
            return True
        if action == "click":
            return invoke(["--fixture-click", url]).get("revealed") is True
        if action == "fill":
            fields = invoke(["--fixture-fill", url])["fields"]
            return len(fields) == 1 and fields[0].get("read_back_ok") is True
        if action == "capture":
            r = invoke(["--capture-display", "--out", path])
            return (r.get("display") == "main" and r.get("path") == path and
                    d._check_capture(SimpleNamespace(workspace=root), path, r)[0])
        return False

    with closing(d._lock()):
        for action, target in (("preflight", "Deskhand"), ("open", "Safari fixture"),
                               ("click", "Reveal sample"), ("fill", "Sample note"), ("capture", "main")):
            start = time.monotonic()
            exception = None
            try:
                for reason, check in (("helper_check", lambda: d.helper_check(cfg) is None),
                                      ("idle_before", idle), ("perform", lambda: perform(action)),
                                      ("idle_after", lambda: idle_after(action))):
                    if not check():
                        break
                else:
                    reason = None
            except Exception as exc:
                exception = type(exc).__name__
            ok = reason is None
            row = dict(action=action, target=target, result="ok" if ok else "stopped",
                       ms=int((time.monotonic()-start)*1000),
                       capture_path=path if action == "capture" else None)
            if not ok:
                row.update(reason=reason, exception=exception)
            print(json.dumps(row), flush=True)
            if not ok:
                return False
    return True


def main(app, sha):
    # jobrun passes no job ID. Locate its already-open log, not the caller's cwd.
    raw = fcntl.fcntl(1, fcntl.F_GETPATH, bytes(1024))
    log = Path(os.fsdecode(raw.split(b"\0", 1)[0])).resolve(strict=True)
    root = log.parent
    if (not os.path.samestat(log.stat(), os.fstat(1)) or log.name != "log.txt" or not root.name.startswith("job-") or
            root.parent.name != "jobs" or root.stat().st_mode & 0o077 or
            not Path(app).is_absolute() or Path(app).parts[-2:] != ("deskhand-v4b", "Deskhand.app")):
        return False
    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        server.authority = "127.0.0.1:%d" % server.server_port
        server.route = "/deskhand/" + secrets.token_hex(16)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            return run(dict(helper=app, sha256=sha), root, "http://" + server.authority + server.route, open_fixture)
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    try:
        success = main(*sys.argv[1:])
    except Exception:
        success = False
    sys.exit(0 if success else 3)
