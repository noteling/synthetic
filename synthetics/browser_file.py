"""One file from the employee's browser: catch it, keep it for a moment, turn it into text, delete it.

The file is never opened by another app or run, and the site's name for it is never used as a path.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import sys
import tempfile
import time
import unicodedata
from urllib.parse import urlsplit

MAX_BYTES = 20 * 1024 * 1024
MAX_TEXT = 5_000_000  # characters
PART = 12000  # characters per answer, as for a page
READING = 15  # seconds for a PDF
STARTING = 25  # seconds for a file to start: a report may be made on request
LOADING = 45  # seconds until it is there. Both stay below the limits of browser_ipc and browser_host
LATE = 1  # seconds without anything loading, then the click is over
DISPLAYED = ("application/pdf", "text/plain")  # Chromium would show these instead of handing them over
PAGE = ("text/html", "application/xhtml+xml")

OSASCRIPT, SANDBOX = "/usr/bin/osascript", "/usr/bin/sandbox-exec"
# The PDF comes from outside. Whatever it does to the reader, this is all the reader can do. Later rules win.
BOX = """(version 1)
(allow default)
(deny network*)
(deny file-write*)
(deny process-fork)
(deny process-exec*)
(allow process-exec* (literal "/usr/bin/osascript"))
(deny signal)
(deny appleevent-send)
(deny lsopen)
(deny mach-lookup (global-name-prefix "com.apple.pasteboard"))
(deny file-read* (subpath "/Users") (subpath "/Volumes") (subpath "/private/tmp") (subpath "/private/var/tmp")
    (subpath "/private/var/folders") (subpath (param "HOME")))
(allow file-read* (literal (param "FILE")))
"""
# The worker stops a slow reader. If the worker was killed, the alarm does: it outlives the exec.
TIMED = ("import os, signal, sys; signal.signal(signal.SIGPIPE, signal.SIG_DFL); "
         "signal.alarm(int(sys.argv[1])); os.execv(sys.argv[2], sys.argv[2:])")
# PDFKit leaves form values and typed notes out of a page's text, so they are read separately.
READER = r"""ObjC.import('PDFKit')
function run(args) {
  const text = s => !s || s.isNil() ? '' : String(ObjC.unwrap(s))
  const doc = $.PDFDocument.alloc.initWithURL($.NSURL.fileURLWithPath(args[0]))
  const answer = o => JSON.stringify(o)
  if (!doc || doc.isNil()) return answer({status: 'damaged'})
  if (doc.isLocked) return answer({status: 'password'})
  if (!doc.allowsCopying) return answer({status: 'copying not allowed'})
  const count = Number(doc.pageCount), pages = []
  if (!count) return answer({status: 'damaged'})
  let size = 0, unread = 0
  for (let i = 0; i < count; i++) {
    const page = doc.pageAtIndex(i), extra = []
    if (!page || page.isNil()) return answer({status: 'damaged'})
    const notes = page.annotations
    for (let j = 0; j < Number(notes.count); j++) {
      const a = notes.objectAtIndex(j), type = text(a.type)
      if (type === 'Widget') {
        const kind = text(a.widgetFieldType), name = text(a.fieldName)
        if (kind === '/Tx' || kind === '/Ch') extra.push([name, text(a.widgetStringValue)])
        else if (kind === '/Btn') {
          if (Number(a.widgetControlType) !== 0)
            extra.push([name + (text(a.buttonWidgetStateString) ? ' / ' + text(a.buttonWidgetStateString) : ''),
                        Number(a.buttonWidgetState) === 1 ? '[on]' : '[off]'])
        } else unread++
      } else if (type !== 'Link' && type !== 'Popup' && text(a.contents)) extra.push([null, text(a.contents)])
    }
    const string = text(page.string)
    size += string.length + extra.reduce((n, e) => n + (e[0] || '').length + e[1].length, 0)
    if (size > Number(args[1])) return answer({status: 'too large'})
    pages.push([string, extra])
  }
  return answer({status: 'ok', pages, unread})
}"""


class Folder:
    """A private folder for one window. Its lock tells a killed worker's leftovers from one in use."""

    def __init__(self, home):
        with _locked(_root(home)) as root:
            self.path = Path(tempfile.mkdtemp(dir=root)).resolve()
            self.lock = os.open(self.path, os.O_RDONLY)
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def empty(self):
        if self.lock is None:  # already gone with the window
            return
        for path in self.path.iterdir():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)

    def remove(self):
        if self.lock is not None:
            shutil.rmtree(self.path, ignore_errors=True)
            os.close(self.lock)
            self.lock = None


def _root(home):
    return Path(home).resolve() / "browser-files"


class _locked:
    """The folder of folders, held while one is made or deleted."""

    def __init__(self, root):
        self.root = root

    def __enter__(self):
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.fd = os.open(self.root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        os.fchmod(self.fd, 0o700)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self.root

    def __exit__(self, *_):
        os.close(self.fd)


def sweep(home):
    """Delete what a killed worker left behind."""
    root = _root(home)
    if not root.is_dir() or root.is_symlink():
        return
    with _locked(root):
        for path in root.iterdir():
            if path.is_symlink() or not path.is_dir():
                path.unlink(missing_ok=True)
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                shutil.rmtree(path, ignore_errors=True)
            except BlockingIOError:  # another window's
                pass
            finally:
                os.close(fd)


def shown_name(name):
    """The site's name for the file, for reading only."""
    return "".join(c for c in str(name) if not unicodedata.category(c).startswith("C"))[:120]


def site_of(url):
    """Where it came from, without the address: that can hold access tokens."""
    parts = urlsplit(url[5:] if url.startswith("blob:") else url)
    return "%s://%s" % (parts.scheme, parts.netloc.rpartition("@")[2]) if parts.netloc else "the page itself"


def _plain(data):
    """A text file's status and text. The content decides, not the name."""
    try:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = data.decode("utf-16")
        else:
            text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ("unknown type" if b"\0" in data else "unknown encoding"), ""
    # Build logs have colours (escape) and progress bars (backspace).
    if any(unicodedata.category(c) == "Cc" and c not in "\t\n\r\f\b\x1b\x85" for c in set(text)):
        return "unknown type", ""
    if len(text) > MAX_TEXT:
        return "too large", ""
    return ("ok" if text.strip() else "no text"), text


async def read(path, home):
    """{"status": "ok", "text", ...} or the reason why there is none."""
    def load():
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("Expected a file.")
            data = f.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return {"status": "too large"}, data
        about = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        if data.startswith(b"%PDF-"):
            return dict(about, type="PDF"), data
        status, text = _plain(data)
        if status in ("ok", "no text", "too large"):
            about["type"] = "text"
        return dict(about, status=status, text=text), data

    about, data = await asyncio.to_thread(load)
    if about.get("type") != "PDF":
        return about
    found = await _pdf(path, home)
    if found["status"] != "ok":
        return dict(about, status=found["status"])
    parts, blank = [], []
    for number, (text, extra) in enumerate(found["pages"], 1):
        lines = ["--- page %d ---" % number, text]
        lines += ["[note] " + value if name is None else "[form field] %s: %s" % (name, value or "(empty)")
                  for name, value in extra]
        parts.append("\n".join(lines))
        if not text.strip():
            blank.append(number)
    about.update(pages=len(parts), pages_without_text=blank[:50])
    if len(blank) > 50:
        about["pages_without_text_total"] = len(blank)
    if len(blank) == len(parts) and not any(extra for _, extra in found["pages"]):
        return dict(about, status="no text")
    if found["unread"] or b"/XFA" in data:
        about["form"] = "has fields that could not be read, such as signatures"
    # Half a character, as broken fonts can give, would stop the answer later.
    text = "\n\n".join(parts).encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return dict(about, status="ok", text=text)


async def _pdf(path, home):
    if sys.platform != "darwin" or not (os.access(OSASCRIPT, os.X_OK) and os.access(SANDBOX, os.X_OK)):
        return {"status": "not readable on this system"}
    path = str(Path(path).resolve())
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-S", "-c", TIMED, str(READING + 5),
        SANDBOX, "-D", "FILE=" + path, "-D", "HOME=" + str(Path(home).resolve()), "-p", BOX,
        OSASCRIPT, "-l", "JavaScript", "-e", READER, path, str(MAX_TEXT),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={}, cwd="/", start_new_session=True)

    async def answer():
        data = bytearray()
        # JSON needs up to 6 bytes for one character.
        while len(data) <= 6 * MAX_TEXT + MAX_BYTES:
            chunk = await proc.stdout.read(1 << 20)
            if not chunk:
                return bytes(data) if await proc.wait() == 0 else b""
            data += chunk
        return b""
    try:
        found = json.loads(await asyncio.wait_for(answer(), READING))
        return found if isinstance(found.get("status"), str) else {"status": "reader failed"}
    except asyncio.TimeoutError:
        return {"status": "took too long"}
    except (ValueError, AttributeError):
        return {"status": "reader failed"}
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


class Catch:
    """Files asked for by one page's click. On only around that click.

    It hears the whole browser, because a file may come in a new tab. Chromium says for every tab
    which page opened it, even for noopener links, so the person's own files are told apart:
    their PDFs open as always, their downloads are refused as always.
    """

    def __init__(self, browser, page, folder, cdp=None):
        self.browser, self.page, self.folder = browser, page, folder
        # Kept for the window's whole life: if it's detached, Chromium goes back to its own default, which can save files.
        self.cdp = cdp
        self.heard = []
        self.files = {}  # by Chromium's id: name, url, ours, state
        self.came = False  # a page came, in our page or a tab of ours
        self.shown = False  # something else that Chromium shows by itself, such as JSON or an image
        self.owners = {}
        self.tasks = set()
        self.loading = {}  # requests of pages and scripts: is it a page?
        self.touched = time.monotonic()

    async def _info(self, page):
        """A page's target and the ids of its frames."""
        cdp = await self.page.context.new_cdp_session(page)
        try:
            info = (await cdp.send("Target.getTargetInfo"))["targetInfo"]
            todo, frames = [(await cdp.send("Page.getFrameTree"))["frameTree"]], set()
            while todo:
                tree = todo.pop()
                frames.add(tree["frame"]["id"])
                todo += tree.get("childFrames", [])
            return info, frames
        finally:
            with suppress(Exception):
                await cdp.detach()

    async def on(self):
        info, _ = await asyncio.wait_for(self._info(self.page), 5)
        self.context, self.own = info["browserContextId"], info["targetId"]
        self.mine = {self.own}
        if self.cdp is None:
            self.cdp = await self.browser.new_browser_cdp_session()
        context = self.page.context
        self.heard = [(self.cdp, "Fetch.requestPaused", lambda e: self._start(self._paused(e))),
                      (self.cdp, "Browser.downloadWillBegin", self._begins),
                      (self.cdp, "Browser.downloadProgress", self._progress),
                      (context, "request", self._requested), (context, "requestfinished", self._answered),
                      (context, "requestfailed", self._answered)]
        for source, name, heard in self.heard:
            source.on(name, heard)
        await self.cdp.send("Browser.setDownloadBehavior", {
            "behavior": "allowAndName", "browserContextId": self.context,
            "downloadPath": str(self.folder), "eventsEnabled": True})
        await self.cdp.send("Fetch.enable", {"patterns": [
            {"urlPattern": "*", "resourceType": "Document", "requestStage": "Response"}]})

    async def off(self):
        """Raises if the browser lives on and might still accept files."""
        if not self.heard:  # it was never switched on
            return
        try:
            await asyncio.wait_for(self._off(), 5)
        except Exception:
            if self.browser.is_connected():
                raise
        finally:
            for source, name, heard in self.heard:
                with suppress(Exception):
                    source.remove_listener(name, heard)
            for task in self.tasks:
                task.cancel()

    async def _off(self):
        await self.cdp.send("Browser.setDownloadBehavior", {
            "behavior": "deny", "browserContextId": self.context, "eventsEnabled": True})
        for guid, file in list(self.files.items()):  # another may start meanwhile
            if file["state"] == "inProgress":
                file["state"] = "late"  # not the site's fault, as "canceled" would say
                await self._cancel(guid)
        await self.cdp.send("Fetch.disable")  # a held answer goes on

    def _start(self, work):
        self.touched = time.monotonic()
        task = asyncio.ensure_future(work)
        self.tasks.add(task)

        def done(task):
            self.tasks.discard(task)
            self.touched = time.monotonic()
            if not task.cancelled():
                task.exception()  # never logged: it can hold addresses
        task.add_done_callback(done)

    def _requested(self, request):
        if request.resource_type in ("document", "fetch", "xhr"):
            self.loading[request] = request.resource_type == "document"
            self._heard(request)

    def _answered(self, request):
        if self.loading.pop(request, None) is not None:
            self._heard(request)

    def _heard(self, request):
        # A page may fetch a report first and then make the file itself. Once a file is there, its other calls don't matter.
        if request.resource_type == "document" or not self._started():
            self.touched = time.monotonic()

    def _started(self):
        return [f for f in self.files.values() if f["ours"] is not False]

    async def ours(self, frame):
        """True for our page and tabs opened from it, False for the person's, None if unknown."""
        if frame not in self.owners:
            self.owners[frame] = await asyncio.wait_for(self._ours(frame), 5)
        return self.owners[frame]

    async def _ours(self, frame):
        if frame in self.mine:
            return True
        with suppress(Exception):  # only a tab's main frame is a target of its own
            info = (await self.cdp.send("Target.getTargetInfo", {"targetId": frame}))["targetInfo"]
            if info["type"] == "page":
                return self._tab(info)
        for page in self.page.context.pages:
            with suppress(Exception):
                info, frames = await self._info(page)
                if frame in frames:
                    return self._tab(info)
        return None

    def _tab(self, info):
        if info["targetId"] not in self.mine and info.get("openerId") not in self.mine:
            return False
        self.mine.add(info["targetId"])
        return True

    async def _paused(self, event):
        change = {}
        try:
            change = await self._change(event)
        except Exception:  # whoever's page it is, it must go on
            pass
        request = {"requestId": event["requestId"]}
        if change is None:
            await self.cdp.send("Fetch.failRequest", dict(request, errorReason="Aborted"))
        elif change:
            await self.cdp.send("Fetch.continueResponse", dict(request, **change))
        else:
            await self.cdp.send("Fetch.continueRequest", request)

    async def _change(self, event):
        """Headers that make a PDF or text a download. {}: leave it alone. None: refuse it."""
        code, headers = event.get("responseStatusCode"), event.get("responseHeaders") or []
        if not code or 300 <= code < 400:
            return {}
        first = {h["name"].lower(): h["value"] for h in reversed(headers)}
        kind = first.get("content-type", "").split(";")[0].strip().lower()
        way, _, rest = first.get("content-disposition", "").partition(";")
        sent = way.strip().lower() == "attachment"
        frame = event["frameId"]
        # Asked now, whatever comes: a tab that only brings a file is gone when the download starts.
        ours = await self.ours(frame)
        if code != 200 or not (sent or kind in DISPLAYED):
            if ours and frame in self.mine:
                if kind in PAGE:
                    self.came = True
                elif kind and code not in (204, 205):  # these leave the page as it is
                    self.shown = True  # unless it's a download, then a file starts
            return {}
        if not ours:
            if ours is None:
                self.files[event["requestId"]] = {"ours": None, "state": "left"}
            return {}
        length = first.get("content-length", "")
        if length.isdigit() and int(length) > MAX_BYTES:
            self.files[event["requestId"]] = {"ours": True, "state": "too large", "name": "", "url": event["request"]["url"]}
            return None
        if sent:
            return {}
        keep = [h for h in headers if h["name"].lower() != "content-disposition"]
        value = "attachment" + (";" + rest if rest else "")
        return {"responseCode": code, "responseHeaders": keep + [{"name": "Content-Disposition", "value": value}]}

    def _begins(self, event):
        file = self.files[event["guid"]] = {"ours": None, "state": "inProgress",
                                            "name": event["suggestedFilename"], "url": event["url"]}

        async def whose():
            file["ours"] = await self.ours(event["frameId"])
            if not file["ours"]:
                await self._cancel(event["guid"])
        self._start(whose())

    def _progress(self, event):
        file = self.files.get(event["guid"])
        if file is None:
            return
        self.touched = time.monotonic()
        if max(event["totalBytes"], event["receivedBytes"]) > MAX_BYTES and file["state"] != "too large":
            file["state"] = "too large"
            self._start(self._cancel(event["guid"]))
        elif file["state"] == "inProgress":
            file["state"] = event["state"]

    async def _cancel(self, guid):
        with suppress(Exception):  # it may just have ended
            await self.cdp.send("Browser.cancelDownload", {"guid": guid, "browserContextId": self.context})

    def _busy(self):
        started = self._started()
        return (bool(self.tasks) or any(f["state"] == "inProgress" for f in started)
                or any(page or not started for page in self.loading.values()))

    async def wait(self):
        """Until the click's file is there and nothing else comes. False: it took too long."""
        start = time.monotonic()
        while True:
            now = time.monotonic()
            if not self._busy() and now - self.touched >= LATE:
                return True
            if now - start > (LOADING if self._started() else STARTING):
                return False
            await asyncio.sleep(.05)

    def found(self):
        """(status, guid, file): the one file of this click, or why there is none."""
        files = [(guid, f) for guid, f in self.files.items() if f["ours"] is not False]
        if any(f["ours"] is None for _, f in files):
            return "unclear", None, None
        if len(files) > 1:
            return "several", None, None
        if not files:
            return ("page" if self.came else "shown" if self.shown else "none"), None, None
        (guid, file), = files
        return {"completed": "ok", "too large": "too large", "late": "took too long"}.get(
            file["state"], "download failed"), guid, file

    async def tabs(self):
        """Tabs our click opened. Asked of Chromium: Playwright doesn't list one whose site hasn't answered yet."""
        infos, size = (await self.cdp.send("Target.getTargets"))["targetInfos"], 0
        while size != len(self.mine):  # a tab may have opened another
            size = len(self.mine)
            found = [info for info in infos if info["type"] == "page" and self._tab(info) and info["targetId"] != self.own]
        return found

    async def close_tabs(self):
        """However the click ended. One that won't close shows up later as other_tab."""
        async def close():
            while True:
                tabs = await self.tabs()
                if not tabs:
                    return
                for tab in tabs:
                    with suppress(Exception):  # it may just have closed
                        await self.cdp.send("Target.closeTarget", {"targetId": tab["targetId"]})
                await asyncio.sleep(.05)
        if self.heard:
            with suppress(Exception):
                await asyncio.wait_for(close(), 5)
