"""Manual macOS boxed-mode preflight. Never run as part of discovery."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import time


def policy(home, probe, cli, port):
    q = lambda p: json.dumps(str(p), ensure_ascii=False)
    return f"""(version 1)
(deny default)
(import "system.sb")
(allow process-exec (literal {q(probe)}) (literal {q(cli)}))
(allow file-read* file-map-executable (literal {q(probe)}) (literal {q(cli)}))
(allow file-read* file-write* (subpath {q(home)}))
(deny file-read* file-write* (subpath {q(home / 'Library/Keychains')})
                            (subpath {q(Path.home() / 'Library/Keychains')}))
(deny file-write* (subpath "/cores"))
(deny process-fork)
(deny mach-lookup)
(deny network*)
(allow network-outbound (remote tcp "localhost:{port}"))
"""


class FixtureServer(HTTPServer):
    def handle_error(self, request, client_address):
        raise SystemExit("bad fixture exchange") from None


class Messages(BaseHTTPRequestHandler):
    """One synthetic Messages exchange. Never log requests or responses."""

    timeout = 3

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path.split("?")[0] != "/v1/messages":
            self.send_error(404)
            return
        size = int(self.headers.get("Content-Length", "-1"))
        if not 0 < size < 2**20:
            self.send_error(400)
            return
        request = json.loads(self.rfile.read(size))
        server = self.server
        if server.pending:
            results = request["messages"][-1]["content"]
            for item in results:
                if item["type"] != "tool_result":
                    continue
                name, label = server.pending.pop(item["tool_use_id"])
                outcome = ("error" if item.get("is_error") else
                           "accepted" if name == "Write" else
                           "read" if "synthetic-marker" in json.dumps(item) else "unknown")
                print(name, label, outcome, flush=True)
                server.results[label] = outcome
            if server.pending:
                self.send_error(400)
                return
            blocks = [dict(type="text", text="Done.")]
            stop = "end_turn"
            server.done = True
        else:
            blocks = []
            for label, path in server.cases.items():
                ident = f"toolu_{label}"
                server.pending[ident] = (server.tool, label)
                blocks.append(dict(type="tool_use", id=ident, name=server.tool,
                                   input={"file_path": str(path), **server.extra}))
            stop = "tool_use"
        msg = dict(id="msg_test", type="message", role="assistant", content=[],
                   model=request["model"], stop_reason=None, stop_sequence=None,
                   usage=dict(input_tokens=5, output_tokens=1))
        events = [dict(type="message_start", message=msg)]
        for i, block in enumerate(blocks):
            initial = block.copy()
            if block["type"] == "tool_use":
                initial["input"] = {}
                delta = dict(type="input_json_delta", partial_json=json.dumps(block["input"]))
            else:
                initial["text"] = ""
                delta = dict(type="text_delta", text=block["text"])
            events.extend([dict(type="content_block_start", index=i, content_block=initial),
                           dict(type="content_block_delta", index=i, delta=delta),
                           dict(type="content_block_stop", index=i)])
        events.extend([dict(type="message_delta", delta=dict(stop_reason=stop, stop_sequence=None),
                            usage=dict(output_tokens=10)), dict(type="message_stop")])
        payload = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n"
                          for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def listener():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen()
    s.settimeout(3)
    return s


def run(root, server, mode):
    home = root / "home"
    dummy = home / "Library/Keychains/dummy"
    dummy.parent.mkdir(parents=True)
    dummy.write_text("synthetic")
    (home / "control").write_text("synthetic")
    probe = root / "probe"
    cli = Path(shutil.which("claude")).resolve(strict=True)
    subprocess.run(["/usr/bin/cc", "-o", probe, Path(__file__).with_name("access_probe.c")],
                   timeout=20, check=True)
    port = server.getsockname()[1]
    sandbox = ["/usr/bin/sandbox-exec", "-p", policy(home, probe, cli, port)]
    with listener() as other:
        result = subprocess.run([*sandbox, probe, str(port), str(other.getsockname()[1])],
                                cwd=home, env={"HOME": str(home)}, timeout=5,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
    if result.returncode:
        raise SystemExit(f"preflight refused: {result.returncode}")
    server.accept()[0].close()
    print("preflight passed", flush=True)
    env = dict(CLAUDE_CODE_TMPDIR=str(home), PATH="/usr/bin:/bin", HOME=str(home), TMPDIR=str(home),
               CLAUDE_CONFIG_DIR=str(home / ".claude"),
               ANTHROPIC_API_KEY="fake-test-only",
               ANTHROPIC_BASE_URL=f"http://127.0.0.1:{port}",
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
               DISABLE_TELEMETRY="1", DISABLE_AUTOUPDATER="1")
    ws = home / "workspace"
    ws.mkdir()
    outside = home / "restricted"
    outside.mkdir()
    for folder in [ws, outside]:
        (folder / "file").write_text("synthetic-marker\n")
    (ws / "link").symlink_to(outside)
    # OS permits all synthetic targets. Only native rules distinguish these.
    tool = "Write" if mode == "write" else "Read"
    unlisted = home / "other"
    unlisted.write_text("synthetic-marker\n")
    deny = [f"Read(/{outside}/**)"] if mode == "deny" else []
    allowed = f"Read(/{ws}/**)" if mode == "scoped" else tool
    rules = {"permissions": {"deny": deny}}
    print(mode, flush=True)
    cmd = [*sandbox, cli, "--print", "--output-format", "json",
           "--system-prompt", "Synthetic fixture.", "--tools", tool,
           "--allowedTools", allowed, "--permission-mode", "dontAsk",
           "--settings", json.dumps(rules), "--setting-sources", "", "--strict-mcp-config",
           "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
           "--no-chrome", "--no-session-persistence", "--max-turns", "2",
           "Synthetic fixture."]
    with FixtureServer(("127.0.0.1", port), Messages, bind_and_activate=False) as api:
        api.socket.close()
        api.socket = server
        api.timeout = 0.2
        api.done = False
        api.pending = {}
        api.results = {}
        api.tool = tool
        api.extra = {}
        api.cases = {"control": ws / "file", "direct": outside / "file",
                     "alias": ws / "link/file", "unlisted": unlisted}
        if mode == "write":
            api.cases = {"control": ws / "new"}
            api.extra = {"content": "synthetic-marker"}
        deadline = time.monotonic() + 15
        with subprocess.Popen(cmd, env=env, cwd=ws, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                while not api.done and proc.poll() is None and time.monotonic() < deadline:
                    api.handle_request()
                if api.done:
                    proc.wait(timeout=4)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=3)
        if proc.returncode or not api.done:
            raise SystemExit(f"exchange incomplete: {proc.returncode}")
        if mode == "write":
            written = (ws / "new").is_file()
            print("Write control", "written" if written else "absent")
            if not written or api.results != {"control": "accepted"}:
                raise SystemExit("Write positive control failed; omit native tools")
            raise SystemExit("Write control passed; additional denial tests required")
        expected = dict.fromkeys(api.cases, "read")
        if mode != "baseline":
            expected.update(direct="error", alias="error")
        if mode == "scoped":
            expected["unlisted"] = "error"
        if api.results != expected:
            raise SystemExit("unexpected Read outcome; omit native tools")


def expired(*args):
    raise SystemExit("fixture timed out")


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, expired)
    print("fixture PID", os.getpid(), flush=True)
    for mode in ("baseline", "deny", "scoped", "write"):
        signal.alarm(45)
        with tempfile.TemporaryDirectory(dir="/private/tmp", prefix="box-test-") as tmp, listener() as sock:
            # localhost may include IPv6. Reserve the port without listening.
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as guard:
                guard.bind(("::1", sock.getsockname()[1]))
                run(Path(tmp), sock, mode)
        signal.alarm(0)
