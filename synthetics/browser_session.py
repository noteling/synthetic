"""Employee-owned browser sessions. Async driver and calls share one event loop."""
from __future__ import annotations

import asyncio
import json
import secrets
from urllib.parse import urlsplit

from . import capture, sqlro


def origin(url):
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 or c == "\\" for c in url):
        raise ValueError("Expected HTTP(S) URL.")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
        if not host or parts.username is not None or parts.scheme not in ("http", "https"):
            raise ValueError
        if "%" in host:
            raise ValueError
        host = "[" + host + "]" if ":" in host else host.encode("idna").decode()
    except ValueError:
        raise ValueError("Expected HTTP(S) URL without credentials.") from None
    default = 443 if parts.scheme == "https" else 80
    suffix = "" if port in (None, default) else ":" + str(port)
    return parts.scheme + "://" + host + suffix


class _Session:
    def __init__(self, event, args, run_id):
        self.run_id = run_id
        self.id = secrets.token_hex(16)
        self.args = args
        self.expected = args[-2:]
        self.launching = None
        self.sender = event["sender"]
        self.thread = event["thread"]
        self.channel = event["auth"]["channel"]
        self.cursor = event["seq"]
        self.closed = False
        self.cleanup = self.window = self.pending = self.watcher = None
        self.lock = asyncio.Lock()
        self.receipt = None

    def stopped(self, db, cfg):
        # A recovered executor may leave the transport open. Check the run
        # independently of new calls and before returning data or dispatching.
        if self.run_id:
            row = db.execute("SELECT data FROM runs WHERE id=?", (self.run_id,)).fetchone()
            if not row or json.loads(row[0])["status"] != "running":
                return True
        # Include processed events. Start at the human request, not browser launch:
        # a stop may arrive before the model even asks to open the window.
        for seq, raw in db.execute("SELECT seq,data FROM events WHERE seq>? ORDER BY seq", (self.cursor,)):
            self.cursor = seq
            event = json.loads(raw)
            if (event.get("sender") == self.sender and event.get("thread") == self.thread
                    and (event.get("auth") or {}).get("channel") == self.channel
                    and capture.role_of(event, "in", cfg) == "human"
                    and event.get("body", "").strip().casefold() == "stop"):
                return True
        return False

    async def _dispose(self):
        # A cancelled launch can lose the only handle to a new browser.
        # Join the bounded launch even when stop wins before assignment.
        if self.launching:
            try:
                self.window = await self.launching
            except (Exception, asyncio.CancelledError):
                return
        if self.window:
            await self.window.close()

    async def close(self):
        if not self.closed:
            self.closed = True
            for task in (self.pending, self.watcher):
                if task and task is not asyncio.current_task():
                    task.cancel()
            self.cleanup = asyncio.create_task(self._dispose())
        if self.cleanup:
            await asyncio.shield(self.cleanup)
        return {"session": self.id, "status": "closed"}

    async def run(self, operation):
        self.pending = asyncio.create_task(operation)
        try:
            return await self.pending
        except asyncio.CancelledError:
            if not self.closed:
                raise
            return await self.close()
        finally:
            self.pending = None


class BrowserSessions:
    def __init__(self, store, launch, interval=.25):
        self.store = store
        self.launch = launch
        self.interval = interval
        self.sessions = {}
        self.requests = {}
        self.cfg = capture.humans(store)
        self.db = sqlro.connect_ro(store.path, timeout=.2)

    async def shutdown(self):
        try:
            # One failed close must not abandon other signed-in windows.
            results = await asyncio.gather(*(s.close() for s in self.sessions.values()),
                                           return_exceptions=True)
            if any(isinstance(result, BaseException) for result in results):
                raise RuntimeError("Browser teardown not confirmed.")
        finally:
            self.db.close()

    async def _watch(self, s):
        try:
            while not s.closed:
                await asyncio.sleep(self.interval)
                if s.stopped(self.db, self.cfg) or (s.window and s.window.closed.is_set()):
                    break
        finally:
            try:
                await s.close()
            except Exception:
                # The cleanup task retains the error for status and shutdown.
                pass

    async def request(self, *, key, event_id, url, why, return_origin, ready_name):
        for value in (key, why, ready_name):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Expected request key, task description and signed-in landmark.")
        site = origin(url)
        if origin(return_origin) != return_origin:
            raise ValueError("Expected canonical return origin only.")
        event = self.store.event_get(event_id)
        channel = (event.get("auth") or {}).get("channel")
        if (not channel or not event.get("thread") or capture.role_of(event, "in", self.cfg) != "human"
                or channel not in (self.store.routed_by(event["sender"]) or [])):
            raise ValueError("Expected an authenticated human thread with a return route.")
        args = (event["id"], url, why, return_origin, ready_name)
        s = self.requests.get(key)
        if s is None:
            s = self.requests[key] = _Session(event, args, self.store.run_id)
            self.sessions[s.id] = s
        if s.args != args:
            raise ValueError("Request key already used for different arguments.")
        async with s.lock:
            if s.closed or (s.window and s.window.closed.is_set()) or s.stopped(self.db, self.cfg):
                return await s.close()
            if s.receipt:
                return dict(s.receipt)
            s.watcher = asyncio.create_task(self._watch(s))
            try:
                return await s.run(self._open(s, site))
            except BaseException:
                await s.close()
                raise

    async def _open(self, s, site):
        event_id, url, why, _, _ = s.args
        s.launching = asyncio.create_task(asyncio.wait_for(self.launch(), 25))
        s.window = await asyncio.shield(s.launching)
        s.launching = None
        if s.closed or s.stopped(self.db, self.cfg):
            return await s.close()
        body = (f"Browser {s.id}: please sign in yourself in the new window for {site}. "
                f"Task and intended changes: {why}. I can use sites accessible through this sign-in. "
                "Reply stop to this message to close my browsers in this thread.")
        try:
            msg = self.store.message_send(s.sender, body, key="browser:" + s.id,
                                          thread=s.thread, in_reply_to=event_id)
            if s.channel not in msg["routed_by"]:
                raise ValueError
        except Exception:
            raise ValueError("Browser announcement failed.") from None
        if s.stopped(self.db, self.cfg):
            return await s.close()
        try:
            await s.window.goto(url)
        except Exception:
            raise ValueError("Initial browser navigation failed.") from None
        if s.closed or s.window.closed.is_set() or s.stopped(self.db, self.cfg):
            return await s.close()
        s.receipt = dict(session=s.id, message_id=msg["id"], routed_by=msg["routed_by"], status="waiting")
        return dict(s.receipt)

    async def action(self, session, action, *, url=None, name=None, role=None, value=None,
                     next_origin=None, next_name=None):
        s = self.sessions.get(session)
        if not s:
            raise ValueError("Unknown browser session.")
        write = action in ("click", "fill", "submit", "goto")
        if not write and action not in ("status", "read", "close"):
            raise ValueError("Unknown browser action.")
        if next_origin is not None or next_name is not None:
            if (action not in ("goto", "click", "submit") or origin(next_origin) != next_origin
                    or not isinstance(next_name, str) or not next_name.strip()):
                raise ValueError("Specify both next origin and visible landmark for navigation.")
        if action == "goto":
            origin(url)
        if write and action != "goto":
            if not isinstance(name, str) or not name.strip() or len(name) > 512:
                raise ValueError("Expected exact accessible name.")
            if role is not None and (not isinstance(role, str) or not role.isalpha()):
                raise ValueError("Expected a role.")
        elif name is not None or role is not None:
            raise ValueError("Unexpected target.")
        if action != "goto" and url is not None:
            raise ValueError("Unexpected URL.")
        if action == "fill":
            if not isinstance(value, str) or len(value) > 16384:
                raise ValueError("Expected text.")
        elif value is not None:
            raise ValueError("Unexpected value.")
        if action == "close":
            return await s.close()
        async with s.lock:
            if s.closed or s.stopped(self.db, self.cfg) or s.window.closed.is_set():
                return await s.close()
            try:
                result = await s.run(self._dispatch(s, action, url, name, role, value))
            except asyncio.CancelledError:
                await s.close()
                raise
            except Exception:
                # Never return Playwright errors (URLs, selectors, input values).
                result = {"status": "failed"}
            if s.closed or s.window.closed.is_set() or s.stopped(self.db, self.cfg):
                result = await s.close()
            if next_origin and result.get("status") == "dispatched":
                s.expected = (next_origin, next_name)
            if write and result.get("status") in ("closed", "failed"):
                result["effect"] = "unknown"
            return result

    async def _dispatch(self, s, action, url, name, role, value):
        if not await s.window.ready(*s.expected):
            return {"status": "waiting"}
        if s.stopped(self.db, self.cfg):
            return await s.close()
        if action == "status":
            return {"status": "ready"}
        if action == "read":
            return await s.window.read()
        return await s.window.perform(action, url, name, role, value)
