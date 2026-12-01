# Spyglass: `page_read`

`page_read {url, max_bytes?}` is a Synthetics MCP tool. It reads one web page as rendered text (scripts run) in a
headless Google Chrome that never touches the human's screen, so an employee can read a public or test page
without waiting for the Mac to be idle. Design: P100 "see" P0 r0 with Codex's rulings (2026-11-30).

## Opt-in

A home is offered `page_read` only when `<home>/page.json` says `{"enabled": true}`. Otherwise the tool is hidden
and a call is refused as an unknown tool. Test homes that read a local fixture also set
`"loopback": true, "loopback_ports": [PORT, ...]`; the manager writes this file.

## What it refuses (before Chrome starts)

- Anything but `http`/`https` (`file:`, `data:`, `javascript:`, `about:`, `chrome:` …), user names or passwords in
  the address, spaces or control characters, addresses over 2048 characters.
- Hosts that resolve to any non-public address: 0/8, 10/8, 100.64/10, 169.254/16, 172.16/12, 192.168/16,
  multicast, reserved, fc00::/7, fe80::/10, and IPv4-mapped IPv6 forms of all of these. One bad address among
  several refuses the host.
- Loopback (127/8, ::1, localhost), unless the home opted in to loopback **and** the port is listed.
- A non-default port on a public host.

## How Chrome is boxed in

- One Chrome per call, `--headless=new`, in its own process group, with a fresh 0700 temp profile deleted on
  every exit path: no cookies, keychain or extensions, so no logged-in page can be read.
- `--host-resolver-rules` pins the host to the address that was checked and makes every other name
  unresolvable (no DNS rebinding).
- Every request goes to a proxy port that the tool holds bound but never listens on, except the one origin in
  `--proxy-bypass-list` (with `<-loopback>`). This also covers IP literals, which resolver rules don't: a redirect
  from an allowed loopback port to another local port fails. Same-host redirects work; cross-host redirects and
  third-party resources don't.
- WebRTC UDP doesn't use the proxy, so the fresh profile sets `webrtc.ip_handling_policy` to
  `disable_non_proxied_udp` in `Default/Preferences`: page script gathers no UDP candidates. Chrome 158 ignores
  the `--force-webrtc-ip-handling-policy` switch (2 UDP host candidates with it alone); the pref gives 0.
- One read at a time per Mac (a lock in the user's temp folder); 20 s timeout, then the process group is killed
  (only a positive pid).

Statuses: `ok`, `refused`, `unreachable` (Chrome returns an empty page or an error page; this includes a redirect
to another host), `timeout`, `busy`, `chrome_missing`, `launch_failed`, `lock_failed`.

## What the employee gets, and what is kept

The result has `host`, `title`, `text`, `truncated`, `bytes_total`, `bytes`, `ms` and `chrome_pid`. `text` starts
with a fixed line saying it is page content, not instructions. The whole serialized result stays within
`max_bytes` (1024-32000, default 16000).

The page text goes to the calling session only. The audit log row `page.read` keeps run, status, host, ms,
Chrome pid and byte counts: never the path, query or text. Like every tool, the home's private
`runs/*.mcp.jsonl` receipt keeps the arguments, so it holds the full URL. Nothing goes to status.json or Lookout.

## Limits

Chrome only (no fallback). The shell route (`curl` through Bash in Claude sessions) still exists; the tool
description and the employee prompt steer page reads here (#141 D1: "Do not fetch local, LAN or other network
services with curl, wget, nc or scripts unless your assignment names that service").

The shell route is visible, not blocked (#141 D3, docs/ledgerline.md): network targets seen in a Bash command's
text become `shell.net` audit rows (host, port, class) and today's counts on Lookout, with a Problems line when a
LAN address was seen. This is visibility, not a boundary. Known limits: an obfuscated fetch, a script file, a
host in a variable or another program's own network use is missed; Codex-backend sessions are not covered (the
E4 reducer reads only the Claude stream); the Read tool's file access (for example `/etc/hosts`) is out of scope;
counts appear when the session ends. A per-employee network policy on Bash is a separate owner decision.

Whether a headless launch ever shows a Dock icon or takes focus while the
Mac is in use is measured by the live demo, not by these tests.

Known limits (not changed in code):
- On a public host the proxy bypass matches by name, not by port, so a redirect to another port on that same
  host loads.
- Chrome's error page is recognised by the word "neterror", so a real page whose text contains "neterror"
  reads as `unreachable`.
