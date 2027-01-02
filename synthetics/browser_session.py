"""Employee-owned browser sessions. Async driver and calls share one event loop."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import re
import secrets
import time
from urllib.parse import urlsplit

from . import browser_file, capture, sqlro, stand_transport, zoom_launch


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


SETTLE = 10  # seconds a dispatched write gets to finish loading before goto may leave without the landmark


class _Inactive(ValueError):
    pass


class _Session:
    def __init__(self, event, args, run_id):
        self.run_id = run_id
        self.id = secrets.token_hex(16)
        self.args = args
        self.expected = args[-2:]
        self.confirmed = None  # origin where a landmark was last seen: the human has signed in
        self.first = None  # while in a new tab: expected and confirmed of the first one
        self.wrote = float("-inf")  # the clock may start at 0 with the process (Python 3.9)
        self.launching = None
        self.sender = event["sender"]
        self.thread = event["thread"]
        self.channel = event["auth"]["channel"]
        self.cursor = event["seq"]
        self.closed = False
        self.cleanup = self.window = self.pending = self.watcher = None
        self.lock = asyncio.Lock()
        self.meeting = None
        self.receipt = None
        self.folder = None  # made for the first open_file, gone with the window
        self.file = self.text = None  # the last file read: what it is, and its text, only here
        self.uncertain = False

    def report(self, result):
        # Sticky: a disconnected client cannot acknowledge a warning.
        if self.uncertain:
            return dict(result, previous_effect="unknown")
        return result

    def part(self, start):
        """Part of the last file's text. A negative start counts from the end."""
        size = len(self.text)
        start = min(size, start) if start >= 0 else max(0, size + start)
        end = min(size, start + browser_file.PART)
        return {"status": "ready", "file": dict(self.file), "text": self.text[start:end], "start": start,
                "next_start": end if end < size else None, "length": size}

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
        try:
            if self.launching:
                try:
                    self.window = await self.launching
                except (Exception, asyncio.CancelledError):
                    return
            if self.window:
                await self.window.close()
        finally:
            if self.folder:
                self.folder.remove()

    async def close(self):
        if not self.closed:
            self.closed = True
            self.meeting = self.file = self.text = None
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
        self.meeting = stand_transport.worker(store)
        self.sessions = {}
        self.requests = {}
        self.cfg = capture.humans(store)
        self.db = sqlro.connect_ro(store.path, timeout=.2)
        try:
            browser_file.sweep(store.home)
        except OSError:  # tried again at the next start
            pass

    async def shutdown(self):
        try:
            # One failed close must not abandon other signed-in windows.
            ended, *results = await asyncio.gather(
                asyncio.to_thread(self.meeting.shutdown),
                *(s.close() for s in self.sessions.values()),
                return_exceptions=True)
            if ended is not True:
                raise RuntimeError("Meeting teardown not confirmed. Check Stand and Zoom.")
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

    async def worker_call(self, store, valid, name, args):
        # Per-client Store, never swapped on the shared controller. The worker
        # also revokes the lease before the run settlement reaches SQLite.
        def check():
            if store.home == self.store.home and store.run_id and valid():
                row = self.db.execute("SELECT data FROM runs WHERE id=?", (store.run_id,)).fetchone()
                if row and json.loads(row[0])["status"] == "running":
                    return
            raise _Inactive("Browser caller inactive.")

        check()
        if name == "browser_session_request":
            result = await self._request(store, check, **args)
        elif name == "browser_session":
            result = await self._action(check, store, **args)
        else:
            raise ValueError("Unknown browser operation.")
        check()
        return result

    async def request(self, **args):
        return await self._request(self.store, None, **args)

    async def _request(self, store, check, /, *, key, event_id, url, why, return_origin, ready_name):
        for value in (key, why, ready_name):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Expected request key, task description and signed-in landmark.")
        site = origin(url)
        if origin(return_origin) != return_origin:
            raise ValueError("Expected canonical return origin only.")
        event = store.event_get(event_id)
        channel = (event.get("auth") or {}).get("channel")
        if (not channel or not event.get("thread") or capture.role_of(event, "in", self.cfg) != "human"
                or channel not in (store.routed_by(event["sender"]) or [])):
            raise ValueError("Expected an authenticated human thread with a return route.")
        args = (event["id"], url, why, return_origin, ready_name)
        if check:
            check()
        s = self.requests.get(key)
        if s is None:
            s = self.requests[key] = _Session(event, args, None if check else store.run_id)
            self.sessions[s.id] = s
        if s.args != args:
            raise ValueError("Request key already used for different arguments.")
        async with s.lock:
            if check:
                check()
            if s.closed or (s.window and s.window.closed.is_set()) or s.stopped(self.db, self.cfg):
                return await s.close()
            if s.receipt:
                return s.report(dict(s.receipt))
            s.watcher = asyncio.create_task(self._watch(s))
            try:
                return await s.run(self._open(s, site, store, check))
            except BaseException:
                await s.close()
                raise

    async def _open(self, s, site, store, check):
        event_id, url, why, _, _ = s.args
        if check:
            check()
        s.launching = asyncio.create_task(asyncio.wait_for(self.launch(), 25))
        s.window = await asyncio.shield(s.launching)
        s.launching = None
        if s.closed or s.stopped(self.db, self.cfg):
            return await s.close()
        if check:
            check()
        body = (f"Browser {s.id}: please sign in yourself in the new window for {site}. "
                "Write to me here when you're signed in. "
                f"Task and intended changes: {why}. I can use sites accessible through this sign-in. "
                "I can also read reports (PDF, text, CSV) that I open there. "
                "Reply stop to this message to close my browsers in this thread.")
        try:
            msg = store.message_send(s.sender, body, key="browser:" + s.id,
                                     thread=s.thread, in_reply_to=event_id)
            if s.channel not in msg["routed_by"]:
                raise ValueError
        except Exception:
            raise ValueError("Browser announcement failed.") from None
        if s.stopped(self.db, self.cfg):
            return await s.close()
        if check:
            check()
        try:
            await s.window.goto(url)
        except Exception:
            raise ValueError("Initial browser navigation failed.") from None
        if s.closed or s.window.closed.is_set() or s.stopped(self.db, self.cfg):
            return await s.close()
        s.receipt = dict(session=s.id, message_id=msg["id"], routed_by=msg["routed_by"], status="waiting",
                         lifetime="worker" if check else "run")
        return s.report(dict(s.receipt))

    async def action(self, *args, **kwargs):
        return await self._action(None, None, *args, **kwargs)

    async def _action(self, check, store, /, session, action, *, url=None, name=None, role=None, value=None,
                      near=None, next_origin=None, next_name=None, zone=None, meeting_ref=None,
                      start=None):
        s = self.sessions.get(session)
        if not s:
            raise ValueError("Unknown browser session.")
        if action == "next_meeting":
            if (not check or not isinstance(zone, str) or len(zone) > 128
                    or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*", zone)):
                raise ValueError("Expected worker session and Calendar display zone.")
        elif zone is not None:
            raise ValueError("Unexpected calendar zone.")
        if action == "launch_zoom":
            if not check or not isinstance(meeting_ref, str):
                raise ValueError("Expected worker session and meeting reference.")
        elif meeting_ref is not None:
            raise ValueError("Unexpected meeting reference.")
        if (type(start) is not int) if action == "read_file" else start is not None:
            raise ValueError("Expected a start with read_file, and only there.")
        write = action in ("click", "fill", "submit", "goto", "open_file", "next_meeting", "launch_zoom")
        if not write and action not in ("status", "read", "read_file", "close", "close_tab"):
            raise ValueError("Unknown browser action.")
        if next_origin is not None or next_name is not None:
            if (action not in ("goto", "click", "submit") or origin(next_origin) != next_origin
                    or not isinstance(next_name, str) or not next_name.strip()):
                raise ValueError("Specify both next origin and visible landmark for navigation.")
        if action == "goto":
            origin(url)
        if write and action not in ("goto", "next_meeting", "launch_zoom"):
            if not isinstance(name, str) or not name.strip() or len(name) > 512:
                raise ValueError("Expected exact accessible name.")
            if role is not None and (not isinstance(role, str) or not role.isalpha()):
                raise ValueError("Expected a role.")
            if near is not None and (not isinstance(near, str) or not near.strip() or len(near) > 512):
                raise ValueError("Expected exact visible text for near.")
        elif name is not None or role is not None or near is not None:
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
            if check:
                check()
            if s.closed or s.stopped(self.db, self.cfg) or s.window.closed.is_set():
                return await s.close()
            if action == "read_file":  # from memory: it needs no page, and shows nothing of one
                return s.report(s.part(start) if s.file else {"status": "no_file"})
            meeting = None
            if action == "launch_zoom":
                meeting = s.meeting
                if not meeting or meeting[0] != meeting_ref:
                    raise ValueError("Invalid or consumed meeting reference.")
                if not zoom_launch.floor_supported(store, store.run_id):
                    return s.report({"status": "refused"})
            if write or action == "close_tab":
                # Consume before yielding, including on refusal or cancellation.
                s.meeting = None
            try:
                result = await s.run(self._dispatch(s, action, url, name, role, value, near, check, zone,
                                                    meeting, store, next_origin and (next_origin, next_name)))
            except _Inactive:
                raise
            except asyncio.CancelledError:
                if check:
                    if write:
                        s.uncertain = True
                else:
                    await s.close()
                raise
            except Exception:
                # Never return Playwright errors (URLs, selectors, input values).
                result = {"status": "failed"}
            if s.closed or s.window.closed.is_set() or s.stopped(self.db, self.cfg):
                result = await s.close()
            elif s.window.tab():
                result["tab"] = s.window.tab()
            # An action that opened a tab usually left this page as it was. A followed tab has its pair already.
            if next_origin and result.get("status") == "dispatched" and "new_tab" not in result:
                s.expected = (next_origin, next_name)
            if write and result.get("status") in ("closed", "failed", "uncertain"):
                result["effect"] = "unknown"
                if check:
                    s.uncertain = True
            if check:
                try:
                    check()
                except _Inactive:
                    if write and result.get("status") == "dispatched":
                        s.uncertain = True
                    raise
            return s.report(result)

    async def _dispatch(self, s, action, url, name, role, value, near, check, zone, meeting, store, pair):
        if s.window.tab() in ("closed", "not followed"):
            # Several calls may be under way, all meant for that tab. None of them may
            # land on the page behind it, so only status goes on.
            if action != "status":
                return {"status": "waiting"}
            closed = await s.window.back()
            if closed is not None:
                self._first_tab(s, closed)
        if s.window.other_tab():  # a login popup, say: the human's turn
            return {"status": "waiting", "other_tab": "open"}
        if action == "close_tab":
            if s.window.tab():
                if not await s.window.close_tab():
                    return {"status": "failed"}
                self._first_tab(s, time.monotonic())
            action = "status"
        if await s.window.ready(*s.expected):
            s.confirmed = s.expected[0]
        elif (not s.confirmed or time.monotonic() - s.wrote < SETTLE
                or not await s.window.lost([s.confirmed, s.expected[0]])):
            return {"status": "waiting"}
        elif action != "goto":
            return {"status": "waiting", "landmark": "missing"}
        # Else an earlier action left the landmark. Only goto may leave such a
        # page: it reads nothing, and without it the session is stuck for good.
        if s.stopped(self.db, self.cfg):
            return await s.close()
        if check:
            check()
        if action == "launch_zoom":
            ref, start, target = meeting
            if s.uncertain or datetime.fromisoformat(start) < datetime.now(timezone.utc):
                return {"status": "refused"}
            if s.closed or s.window.closed.is_set():
                return await s.close()
            # Lease checked after readiness above. Once submitted, stop
            # cannot recall the handoff. The guard owns its DB connection.
            status = await asyncio.to_thread(zoom_launch.guarded_join, store.home, store.run_id,
                                             ref, start, target.number, target.password,
                                             meeting=self.meeting)
            return {"status": status}
        if action == "next_meeting":
            result, target = await s.window.calendar(zone, datetime.now(timezone.utc))
            check()
            # Deliberately narrow the receipt even if an adapter adds metadata.
            receipt = {"status": result["status"]}
            if "start" in result:
                receipt["start"] = result["start"]
            if target and not s.closed:
                ref = secrets.token_hex(16)
                s.meeting = (ref, result["start"], target)
                receipt["meeting_ref"] = ref
            return receipt
        if action == "status":
            return {"status": "ready"}
        if action == "read":
            return await s.window.read()
        if action == "open_file":
            s.file = s.text = None
            s.folder = s.folder or browser_file.Folder(self.store.home)
            try:
                result = await s.window.open_file(name, role, near, s.folder, self.store.home)
            finally:
                s.wrote = time.monotonic()
            file = result.get("file", {})
            text = file.pop("text", "")
            if file.get("status") == "ok":
                s.file, s.text = file, text
                result.update(s.part(0), status=result["status"])
            return result
        target = (action, url, name, role, value) + (() if near is None else (near,))
        follow = {"follow": True} if pair and action != "goto" else {}
        before = s.window.tab()
        try:
            result = await s.window.perform(*target, **follow)
        finally:  # also after a timeout or interruption: the page may still be loading
            s.wrote = time.monotonic()
        # No await since the window moved: an interruption can't come between it and the pair.
        if follow and not before and s.window.tab() in ("new", "closed"):
            s.first = s.expected, s.confirmed
            s.expected = pair
        return result

    def _first_tab(self, s, closed):
        s.expected, s.confirmed = s.first
        s.first = None
        s.wrote = max(s.wrote, closed)  # after a login it often reloads
