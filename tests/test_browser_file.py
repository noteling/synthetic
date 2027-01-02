"""open_file: real sessions and headless Chromium, files from 127.0.0.1; the PDF reader on macOS. Skipped without them."""
import asyncio
import contextlib
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from synthetics import browser_file
from synthetics.browser_driver import Window
from tests import test_browser_session as base

MAC = unittest.skipUnless(sys.platform == "darwin", "PDFKit")


def pdf(*pages, fields="", form=""):
    """A PDF written by hand. fields: annotation dictionaries on the first page."""
    objects = ["<</Type/Catalog/Pages 2 0 R%s>>" % form,
               "<</Type/Pages/Count %d/Kids[%s]>>" % (len(pages), " ".join("%d 0 R" % (4 + 2 * i) for i in range(len(pages)))),
               "<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>"]
    for i, text in enumerate(pages):
        stream = "BT /F1 12 Tf 50 700 Td (%s) Tj ET" % text if text else ""
        objects += ["<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 3 0 R>>>>/Contents %d 0 R/Annots[%s]>>"
                    % (5 + 2 * i, fields if not i else ""),
                    "<</Length %d>>stream\n%s\nendstream" % (len(stream), stream)]
    data, places = b"%PDF-1.4\n", []
    for n, text in enumerate(objects, 1):
        places.append(len(data))
        data += ("%d 0 obj%s endobj\n" % (n, text)).encode("latin-1")
    return data + ("xref\n0 %d\n0000000000 65535 f \n%strailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1, "".join("%010d 00000 n \n" % p for p in places), len(objects) + 1, len(data))).encode()


REPORT = pdf("Build 4711 failed", "Second page")
ATTACHED = 'attachment; filename="scan.pdf"'
FILES = {  # type, disposition, bytes
    "/r.pdf": ("application/pdf", None, REPORT), "/inline.pdf": ("application/pdf", 'inline; filename="named.pdf"', REPORT),
    "/att.pdf": ("application/pdf", ATTACHED, REPORT), "/slow.pdf": ("application/pdf", None, REPORT),
    "/a.csv": ("text/csv", None, b"file,line\nlogin.py,12\n"), "/log.txt": ("text/plain", None, b"line one\nlast line\n"),
    "/token.csv": ("text/csv", 'attachment; filename="../../x\xe2.csv"', b"file,line\n"),
    "/app.zip": ("application/zip", None, b"PK\x03\x04\0\0")}
LINK = "<a href=%s>%s</a> "
BUTTON = '<button onclick="%s">%s</button>'
SAVE = "{let a = document.createElement('a'); a.href = window.URL.createObjectURL(b); a.download = 'made.csv'; a.click()}"
INVENTORY = "<!doctype html><h1>Inventory</h1><label>Note <input></label>" + "".join(LINK % pair for pair in (
    ("/r.pdf", "Same tab"), ("/inline.pdf", "Named"), ("/r.pdf target=_blank", "New tab"),
    ("/r.pdf target=_blank rel=opener", "With opener"), ("/att.pdf", "Attached"), ("/att.pdf target=_blank", "Attached tab"),
    ("/a.csv", "Table"), ("/a.csv target=_blank", "Table tab"), ("/log.txt", "Log"), ("/hop", "Redirect"), ("/slow.pdf", "Slow"),
    ("/frame", "Frame"), ("/frame target=_blank", "Frame tab"), ("/r.pdf?token=secret#part", "Token"), ("/token.csv?token=secret", "Odd name"),
    ("/login", "Expired"), ("/login target=_blank", "Expired tab"), ("/gone", "Gone"), ("/gone.pdf", "Gone file"), ("/reset", "Broken"),
    ("/big.pdf", "Big"), ("/endless.bin", "Endless"), ("/endless.bin?slow", "Long"), ("/app.zip", "Archive"), ("/hang.pdf", "Hang"),
    ("/hang.pdf target=_blank", "Hang tab"), ("/login target=_blank rel=opener", "Popup"),
    ("/data.json", "Data"), ("/data.json target=_blank", "Data tab"), ("/pic.svg", "Picture"), ("/empty", "Empty"), ("/stall.csv", "Stalled"))) + (
    "<form method=post action=/r.pdf><button>Form</button></form>") + "".join(BUTTON % pair for pair in (
    ("let b = new Blob(['x,y']); " + SAVE, "Made"), ("fetch('/a.csv?wait').then(r => r.blob()).then(b => " + SAVE + ")", "Made late"),
    ("setInterval(() => fetch('/login'), 300); location = '/a.csv'", "Polling"),
    ("let w = window.open(''); setTimeout(() => w.location = '/r.pdf', 200)", "Blank first"), ("this.dataset.n = 1", "Nothing"),
    ("fetch('/r.pdf').then(r => r.blob()).then(b => window.open(window.URL.createObjectURL(b)))", "Made tab"),
    ("fetch('/r.pdf').then(r => r.blob()).then(b => { location = window.URL.createObjectURL(b) })", "Made here"),
    ("location = '/a.csv'; setTimeout(() => location = '/att.pdf', 300)", "Two")))


class Pages(BaseHTTPRequestHandler):
    seen = []
    go = threading.Event()

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.do_GET()

    def do_GET(self):
        path = self.path.split("?")[0]
        self.seen.append(path)
        with contextlib.suppress(OSError):
            if path == "/reset":
                self.close_connection = True
                return self.connection.shutdown(socket.SHUT_RDWR)
            if path in ("/data.json", "/pic.svg"):
                return self.out(200, [("Content-Type", "application/json" if "json" in path else "image/svg+xml")],
                                b"<svg xmlns='http://www.w3.org/2000/svg'/>")
            if path == "/empty":
                return self.out(204, [("Content-Type", "application/json")])
            if path == "/hop":
                return self.out(302, [("Location", "/r.pdf")])
            if path == "/slow.pdf" or "wait" in self.path:
                time.sleep(2)
            if path == "/hang.pdf":
                self.go.wait(20)
                path = "/r.pdf"
            if path == "/stall.csv":
                self.out(200, [("Content-Type", "text/csv"), ("Content-Length", "1000")], b"file,line\n")
                return self.go.wait(20)
            if path == "/big.pdf":
                return self.out(200, [("Content-Type", "application/pdf"), ("Content-Length", str(browser_file.MAX_BYTES + 1))], b"%PDF-")
            if path == "/endless.bin":
                self.out(200, [("Content-Type", "application/octet-stream")])
                for Pages.sent in range(600):
                    self.wfile.write(bytes(100000))
                    time.sleep(.01 if "slow" in self.path else 0)
                return
            if path in FILES:
                kind, way, data = FILES[path]
                return self.out(200, [("Content-Type", kind), ("Content-Length", str(len(data)))]
                                + [("Content-Disposition", way)] * bool(way), data)
            page = {"/": INVENTORY, "/login": "<h1>Session expired</h1>",
                    "/frame": "<h1>Viewer</h1><iframe src=/r.pdf></iframe>"}.get(path)
            self.out(200 if page else 404, [("Content-Type", "text/html")], (page or "<h1>Not here</h1>").encode())

    def out(self, code, headers, data=b""):
        self.send_response(code)
        for pair in headers:
            self.send_header(*pair)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


def setUpModule():
    global SERVER, SITE
    SERVER = ThreadingHTTPServer(("127.0.0.1", 0), Pages)
    SITE = "http://127.0.0.1:%d" % SERVER.server_port
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()


def tearDownModule():
    SERVER.shutdown()
    SERVER.server_close()


class Opened(base.Sessions):
    async def asyncSetUp(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("optional browser extra")
        await super().asyncSetUp()
        driver = await async_playwright().start()
        try:  # the small headless one has no PDF viewer
            browser = await driver.chromium.launch(headless=True, channel="chromium")
        except Exception:
            await driver.stop()
            self.skipTest("Chromium not installed")
        Pages.seen.clear()
        Pages.go.clear()
        self.addCleanup(Pages.go.set)
        self.context = await browser.new_context(accept_downloads=False)
        self.page = await self.context.new_page()
        self.window = Window(driver, browser, self.page)
        self.run = self.caller()
        receipt = await self.call("browser_session_request", dict(self.args, url=SITE + "/", return_origin=SITE))
        self.session = self.controller.sessions[receipt["session"]]
        self.assertEqual(await self.act("status"), {"status": "ready"})

    async def call(self, name, args):
        return await self.controller.worker_call(self.run, lambda: True, name, args)

    async def act(self, action, name=None, **kw):
        return await self.call("browser_session", dict(kw, session=self.session.id, action=action, **({"name": name} if name else {})))

    async def open(self, name, **kw):
        result = await self.act("open_file", name, **kw)
        self.assertEqual(self.left(), [])
        return result

    def left(self):
        return list(self.session.folder.path.iterdir()) if self.session.folder else []

    async def again(self):
        await self.page.goto(SITE + "/")

    async def until(self, test):
        for _ in range(200):
            if test():
                return
            await asyncio.sleep(.05)
        self.fail("timed out")

    async def closed_off(self):
        """After any outcome: the person's PDFs open, downloads are refused, one tab is left."""
        self.assertEqual(len(self.context.pages), 1)
        await self.again()
        await self.refused()
        self.assertEqual(await self.act("click", "Same tab"), {"status": "dispatched"})
        await self.until(lambda: self.page.url == SITE + "/r.pdf")
        await self.again()

    async def refused(self):
        """A plain click's download is refused before a byte is taken. Chromium's own default takes them first,
        and in a visible window it can save the file in the person's Downloads."""
        ends, cdp = [], self.window.file_cdp
        heard = lambda e: e["state"] == "inProgress" and not e["receivedBytes"] or ends.append((e["state"], e["receivedBytes"]))
        cdp.on("Browser.downloadProgress", heard)
        self.assertEqual((await self.act("click", "Table"))["status"], "dispatched")
        await self.until(lambda: ends)
        cdp.remove_listener("Browser.downloadProgress", heard)
        self.assertEqual(ends, [("canceled", 0)])
        self.assertEqual(self.left(), [])

    async def test_every_way_a_text_file_comes(self):
        await self.page.fill("input", "draft")
        for name, text, shown in (("Table", "login.py,12", "a.csv"), ("Table tab", "login.py,12", "a.csv"),
                                  ("Log", "last line", "log.txt"), ("Made", "x,y", "made.csv"), ("Made late", "login.py,12", "made.csv")):
            with self.subTest(name):
                result = await self.open(name)
                self.assertEqual(result["status"], "dispatched", result)
                self.assertIn(text, result.get("text", ""), result)
                file = result["file"]
                self.assertEqual((file["status"], file["type"], file["name"]), ("ok", "text", shown))
                self.assertEqual((file["site"], file["page"], file["page_text"], file["from"]), (SITE, SITE + "/", "Inventory", SITE))
                self.assertEqual(await self.page.input_value("input"), "draft")
        await self.closed_off()

    @MAC
    async def test_every_way_a_pdf_comes(self):
        await self.page.fill("input", "draft")
        for name in ("Same tab", "Named", "New tab", "With opener", "Attached", "Attached tab", "Redirect", "Slow", "Form", "Blank first"):
            with self.subTest(name):
                result = await self.open(name)
                self.assertEqual(result["status"], "dispatched")
                self.assertIn("Build 4711 failed", result.get("text", ""))
                self.assertIn("--- page 2 ---\nSecond page", result["text"])
                self.assertEqual((result["file"]["type"], result["file"]["pages"]), ("PDF", 2))
                self.assertNotIn("page", result)
                self.assertEqual(result["file"]["name"], {"Named": "named.pdf", "Attached": "scan.pdf", "Attached tab": "scan.pdf",
                                                          "Slow": "slow.pdf"}.get(name, "r.pdf"))
                self.assertEqual(await self.page.input_value("input"), "draft")
                self.assertEqual(len(self.context.pages), 1)
        for name in ("Frame tab", "Frame"):
            with self.subTest(name):
                result = await self.open(name)
                self.assertIn("Build 4711 failed", result.get("text", ""))
                self.assertIn("another page", result["page"])
        self.assertEqual(await self.act("read"), {"status": "waiting"})
        await self.closed_off()

    async def test_address_and_name_are_cut(self):
        await self.page.goto(SITE + "/?token=secret#part")
        result = await self.open("Odd name")
        self.assertIn("file,line", result["text"])
        self.assertNotIn("secret", str(result))
        self.assertEqual(result["file"]["page"], SITE + "/")
        self.assertNotIn("/", result["file"]["name"])

    async def test_no_text_and_why(self):
        for name, why in (("Nothing", "no file came"), ("Broken", "no file came"), ("Expired", "a page came"),
                                ("Gone", "a page came"), ("Gone file", "a page came"), ("Expired tab", "a page came"),
                                ("Made tab", "the page made"), ("Made here", "the page made"), ("Two", "several files"),
                                ("Data", "the click led to something"), ("Data tab", "the click led to something"),
                                ("Picture", "the click led to something"), ("Empty", "no file came"),
                                ("Big", "too large"), ("Endless", "too large"), ("Archive", "unknown type")):
            with self.subTest(name):
                result = await self.open(name)
                self.assertEqual(result["status"], "dispatched")
                self.assertTrue(result["file"]["status"].startswith(why), result)
                self.assertNotIn("text", result)
                self.assertEqual("name" in result["file"], name in ("Endless", "Archive"))  # Big never started
                self.assertEqual(await self.act("read_file", start=0), {"status": "no_file"})
                await self.again()
        await self.closed_off()

    async def test_no_text_and_why_keeps_nothing(self):
        self.assertIn("login.py,12", (await self.open("Table"))["text"])
        await self.open("Nothing")  # no file now, so the last one doesn't pass for it
        self.assertEqual(await self.act("read_file", start=0), {"status": "no_file"})

    async def test_unclear(self):
        async def unknown(catch, frame):
            return None
        with patch.object(browser_file.Catch, "_ours", unknown):
            for name in ("Table", "Log", "Made"):
                with self.subTest(name):
                    result = await self.open(name)
                    self.assertIn("unclear whose", result["file"]["status"])
                    self.assertNotIn("text", result)
                    await self.again()
        await self.closed_off()

    async def test_too_large_is_stopped_on_the_way(self):
        with patch.object(browser_file, "MAX_BYTES", 10 ** 6):
            result = await self.open("Long")
        self.assertEqual(result["file"]["status"], "too large")
        self.assertLess(Pages.sent, 300)  # of 600

    async def test_listeners_go(self):
        heard, begins = [], browser_file.Catch._begins
        with patch.object(browser_file.Catch, "_begins", lambda catch, event: (heard.append(catch), begins(catch, event))):
            for _ in range(2):
                self.assertIn("login.py,12", (await self.open("Table"))["text"])
        self.assertEqual(len(heard), 2)  # one each, the first no longer answers for the second

    async def test_a_file_that_never_comes(self):
        with patch.multiple(browser_file, STARTING=1.5, LOADING=3):
            result = await self.open("Hang")
        self.assertEqual(result["file"]["status"], "took too long")
        await self.closed_off()

    async def test_a_tab_whose_site_never_answers(self):
        with patch.multiple(browser_file, STARTING=1.5, LOADING=3):
            result = await self.open("Hang tab")
        self.assertEqual(result["file"]["status"], "took too long")
        await self.no_tab_comes()

    async def no_tab_comes(self):
        Pages.go.set()
        await asyncio.sleep(1)  # the tab would be reported now
        self.assertEqual(len(self.context.pages), 1)
        self.assertEqual((await self.act("status"))["status"], "ready")
        await self.refused()

    async def test_a_page_that_keeps_fetching(self):
        began = time.monotonic()
        self.assertIn("login.py,12", (await self.open("Polling"))["text"])
        self.assertLess(time.monotonic() - began, 10)  # not LOADING
        await self.closed_off()

    async def test_a_file_that_never_ends(self):
        with patch.multiple(browser_file, STARTING=1.5, LOADING=3):
            result = await self.open("Stalled")
        self.assertEqual(result["file"]["status"], "took too long")
        self.assertNotIn("text", result)
        await self.closed_off()

    async def test_refused_where_click_is(self):
        self.assertEqual(await self.open("Unknown"), {"status": "missing"})
        person = await self.context.new_page()
        self.assertEqual(await self.open("Table"), {"status": "waiting", "other_tab": "open"})
        await person.close()
        await self.page.evaluate("document.body.insertAdjacentHTML('beforeend', '<input type=password>')")
        self.assertEqual(await self.open("Table"), {"status": "waiting"})
        await self.again()
        self.window.site = "https://calendar.google.com"
        self.assertEqual(await self.window.open_file("Table", None, None, None, None), {"status": "private_calendar"})
        self.assertNotIn("/a.csv", Pages.seen)

    async def test_the_persons_files_are_left_alone(self):
        """Our answer is held back while the person opens a PDF and a download in tabs of their own."""
        task = asyncio.create_task(self.act("open_file", "Hang"))
        await self.until(lambda: "/hang.pdf" in Pages.seen)
        one, two = await self.context.new_page(), await self.context.new_page()
        await one.goto(SITE + "/r.pdf")
        with contextlib.suppress(Exception):  # a download ends the navigation
            await two.goto(SITE + "/a.csv")
        self.assertEqual(one.url, SITE + "/r.pdf")
        Pages.go.set()
        result = await task
        self.assertEqual(result["status"], "dispatched")
        self.assertEqual(result["file"]["name"], "hang.pdf")
        if sys.platform == "darwin":
            self.assertIn("Build 4711 failed", result["text"])
        self.assertEqual(self.left(), [])
        self.assertEqual((one.is_closed(), two.is_closed()), (False, False))
        self.assertEqual(await self.act("read"), {"status": "waiting", "other_tab": "open"})

    async def test_only_the_persons_file(self):
        async def person():
            await self.until(lambda: self.session.pending)
            await asyncio.sleep(.4)
            tab = await self.context.new_page()
            with contextlib.suppress(Exception):
                await tab.goto(SITE + "/a.csv")
            await tab.close()
        result, _ = await asyncio.gather(self.open("Nothing"), person())
        self.assertIn("/a.csv", Pages.seen)
        self.assertTrue(result["file"]["status"].startswith("no file came"), result)

    async def test_two_at_once(self):
        one, two = await asyncio.gather(self.act("open_file", "Table"), self.act("open_file", "Log"))
        self.assertIn("login.py,12", one["text"])
        self.assertIn("last line", two["text"])
        self.assertIn("last line", (await self.act("read_file", start=0))["text"])
        await self.closed_off()

    async def test_read_file_parts(self):
        text = "".join("line %d\n" % i for i in range(3000)).encode()
        with patch.dict(FILES, {"/a.csv": ("text/csv", None, text)}):
            first = await self.open("Table")
        self.assertEqual((len(first["text"]), first["start"], first["next_start"], first["length"]), (12000, 0, 12000, len(text)))
        await self.page.goto(SITE + "/login")  # it needs no page
        rest = await self.act("read_file", start=first["next_start"])
        self.assertEqual(rest["status"], "ready")
        last = await self.act("read_file", start=rest["next_start"])
        self.assertIsNone(last["next_start"])
        self.assertEqual((first["text"] + rest["text"] + last["text"]).encode(), text)
        self.assertEqual((await self.act("read_file", start=-10))["text"], "\nline 2999\n"[-10:])
        for start in (-10 ** 9, 10 ** 9):
            self.assertEqual((await self.act("read_file", start=start))["text"], first["text"] if start < 0 else "")
        for wrong in (dict(action="read_file"), dict(action="read", start=0), dict(action="read_file", start=True)):
            with self.assertRaises(ValueError):
                await self.act(**wrong)
        await self.act("close")
        self.assertIsNone(self.session.text)
        self.assertEqual(await self.act("read_file", start=0), {"session": self.session.id, "status": "closed"})

    async def test_stop_while_it_comes(self):
        task = asyncio.create_task(self.act("open_file", "Hang"))
        await self.until(lambda: "/hang.pdf" in Pages.seen)
        folder = self.session.folder.path
        self.assertTrue(folder.is_dir())
        self.feed("stop")
        self.assertEqual((await task)["status"], "closed")
        self.assertFalse(folder.exists())
        self.assertFalse(self.window.browser.is_connected())

    async def test_interrupted_call_switches_it_off(self):
        task = asyncio.create_task(self.act("open_file", "Hang"))
        await self.until(lambda: "/hang.pdf" in Pages.seen)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        Pages.go.set()
        self.assertEqual(self.left(), [])
        self.assertEqual((await self.act("status"))["previous_effect"], "unknown")
        await self.again()
        await self.refused()
        await self.act("click", "Same tab")
        await self.until(lambda: self.page.url == SITE + "/r.pdf")

    async def test_interrupted_call_closes_its_tab(self):
        for name, there in (("Popup", lambda: len(self.context.pages) == 2), ("Hang tab", lambda: "/hang.pdf" in Pages.seen)):
            with self.subTest(name):
                task = asyncio.create_task(self.act("open_file", name))
                await self.until(there)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                await self.no_tab_comes()
                Pages.go.clear()

    async def test_window_goes_when_switching_off_is_interrupted(self):
        """Held pages would hang otherwise, the person's too."""
        real, began = browser_file.Catch._off, asyncio.Event()

        async def off(catch):
            began.set()
            await real(catch)
        with patch.object(browser_file.Catch, "_off", off):
            task = asyncio.create_task(self.act("open_file", "Table"))
            await began.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        await self.until(lambda: not self.window.browser.is_connected())
        self.assertEqual((await self.act("status"))["status"], "closed")
        self.assertFalse(self.session.folder.path.exists())

    async def test_window_goes_when_it_cannot_be_switched_off(self):
        async def stuck(catch):
            raise RuntimeError
        with patch.object(browser_file.Catch, "_off", stuck):
            result = await self.act("open_file", "Table")
        self.assertEqual(result["status"], "closed")
        await self.until(lambda: not self.window.browser.is_connected())
        self.assertFalse(self.session.folder.path.exists())


class Kept(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_private_whatever_the_umask(self):
        (self.home / "browser-files").mkdir()
        (self.home / "browser-files").chmod(0o755)  # mkdir's own mode depends on the umask
        for mask in (0, 0o77):
            old = os.umask(mask)
            try:
                folder = browser_file.Folder(self.home)
            finally:
                os.umask(old)
            for path in (folder.path, folder.path.parent):
                self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            folder.remove()
            folder.empty()
            folder.remove()
            self.assertFalse(folder.path.exists())

    def test_a_file_that_starts_while_it_is_switched_off(self):
        catch = browser_file.Catch(None, None, self.home)
        catch.context, sent = "context", []

        class Cdp:
            async def send(self, name, args=None):
                sent.append(name)
                if name == "Browser.cancelDownload":
                    catch.files["second"] = {"ours": None, "state": "inProgress"}
        catch.cdp, catch.files = Cdp(), {"first": {"ours": True, "state": "inProgress"}}
        asyncio.run(catch._off())
        self.assertEqual(sent[-1], "Fetch.disable")

    def test_tabs_opened_by_our_tabs(self):
        catch = browser_file.Catch(None, None, self.home)
        catch.own, catch.mine = "own", {"own"}
        tabs = [{"targetId": one, "openerId": by, "type": kind, "url": ""} for one, by, kind in (
            ("second", "first", "page"), ("first", "own", "page"), ("own", "", "page"), ("frame", "own", "iframe"),
            ("other", "person", "page"), ("person", "", "page"))]

        class Cdp:
            async def send(self, name):
                return {"targetInfos": tabs}
        catch.cdp = Cdp()
        self.assertEqual([tab["targetId"] for tab in asyncio.run(catch.tabs())], ["second", "first"])

    def test_sweep_takes_only_what_nobody_holds(self):
        browser_file.sweep(self.home)
        self.assertFalse((self.home / "browser-files").exists())
        code = ("import os, signal, sys; from synthetics import browser_file as f; d = f.Folder(sys.argv[1]);"
                "(d.path / 'report').write_text('x'); print(d.path, flush=True); os.kill(os.getpid(), signal.SIGKILL)")
        out = subprocess.run([sys.executable, "-c", code, str(self.home)], capture_output=True, text=True,
                             cwd=Path(browser_file.__file__).parents[1])
        self.assertEqual(out.returncode, -signal.SIGKILL, out.stderr)
        dead, used = Path(out.stdout.strip()), browser_file.Folder(self.home)
        self.assertTrue((dead / "report").exists())
        outside = self.home / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        (dead.parent / "link").symlink_to(outside)
        browser_file.sweep(self.home)
        self.assertEqual(list(dead.parent.iterdir()), [used.path])
        self.assertTrue((outside / "keep").exists())
        used.remove()

    def test_names(self):
        self.assertEqual(browser_file.shown_name("a\n\x1b\u202eb" + "x" * 200), "ab" + "x" * 118)
        for url, site in (("https://u:p@a.example:8443/x?t=1", "https://a.example:8443"), ("blob:https://a.example/1-2", "https://a.example"),
                          ("data:text/plain,secret", "the page itself"), ("blob:null/1", "the page itself")):
            self.assertEqual(browser_file.site_of(url), site)


class Read(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.path = self.home / "file"

    async def read(self, data):
        self.path.write_bytes(data)
        return await browser_file.read(self.path, self.home)

    async def test_text(self):
        for data, status, text in ((b"#!/bin/sh\nrm x\n", "ok", "#!/bin/sh\nrm x\n"), ("\ufeffkäse".encode(), "ok", "käse"),
                                   ("käse".encode("utf-16"), "ok", "käse"), (b"\x1b[31mred\x1b[0m\b", "ok", "\x1b[31mred\x1b[0m\b"),
                                   ("käse".encode("latin-1"), "unknown encoding", ""), (b"PK\3\4\0\xff", "unknown type", ""),
                                   (b"a\0b", "unknown type", ""), (b"a\x01b", "unknown type", ""), (b"", "no text", ""), (b" \n", "no text", " \n")):
            with self.subTest(data):
                result = await self.read(data)
                self.assertEqual((result["status"], result["text"], result["size"]), (status, text, len(data)))
        with patch.multiple(browser_file, MAX_TEXT=5, MAX_BYTES=10):
            self.assertEqual([(await self.read(b"x" * n))["status"] for n in (5, 6, 10, 11)], ["ok"] + ["too large"] * 3)

    async def test_a_link_is_not_followed(self):
        other = self.home / "secret"
        other.write_text("secret")
        self.path.symlink_to(other)
        with self.assertRaises(OSError):
            await browser_file.read(self.path, self.home)

    async def test_other_systems(self):
        with patch.object(browser_file.sys, "platform", "linux"):
            self.assertEqual((await self.read(REPORT))["status"], "not readable on this system")
            self.assertEqual((await self.read(b"text"))["status"], "ok")

    @MAC
    async def test_pdf(self):
        result = await self.read(REPORT)
        self.assertEqual((result["status"], result["pages"], result["pages_without_text"], result.get("form")), ("ok", 2, [], None))
        self.assertEqual(result["text"], "--- page 1 ---\nBuild 4711 failed\n\n--- page 2 ---\nSecond page")
        self.assertEqual((await self.read(pdf("one", "")))["pages_without_text"], [2])
        self.assertEqual((await self.read(pdf("")))["status"], "no text")
        self.assertEqual((await self.read(b"%PDF-1.4 nothing"))["status"], "damaged")
        with patch.object(browser_file, "MAX_TEXT", 20):
            self.assertEqual((await self.read(REPORT))["status"], "too large")

    @MAC
    async def test_form_values_and_notes(self):
        def field(kind, name, rest):
            return "<</Type/Annot/Subtype/Widget/Rect[50 50 90 70]/FT/%s/T(%s)%s>>" % (kind, name, rest)
        on = "<</N<</Yes<<>>/Off<<>>>>>>"
        fields = "".join((field("Tx", "amount", "/V(1250)/DA(/Helv 12 Tf)"), field("Tx", "blank", ""), field("Ch", "colour", "/V(blue)/Opt[(blue)(red)]/Ff 131072"),
                          field("Btn", "agree", "/V/Yes/AS/Yes/AP" + on), field("Btn", "later", "/V/Off/AS/Off/AP" + on),
                          "<</Type/Annot/Subtype/FreeText/Rect[50 90 200 120]/DA(/Helv 12 Tf)/Contents(typed on top)>>",
                          "<</Type/Annot/Subtype/Link/Rect[1 1 2 2]/Contents(a link)>>"))
        text = (await self.read(pdf("Form", fields=fields)))["text"]
        for line in ("[form field] amount: 1250", "[form field] blank: (empty)", "[form field] colour: blue", "[note] typed on top"):
            self.assertIn(line, text)
        self.assertRegex(text, r"\[form field\] agree.*: \[on\]")
        self.assertRegex(text, r"\[form field\] later.*: \[off\]")
        self.assertNotIn("a link", text)
        result = await self.read(pdf("Form", fields=field("Sig", "signed", "")))
        self.assertIn("could not be read", result["form"])
        self.assertIn("could not be read", (await self.read(pdf("Please wait", form="/AcroForm<</XFA(x)/Fields[]>>")))["form"])

    @MAC
    async def test_locked(self):
        code = """ObjC.import('PDFKit'); function run(a) { const d = $.PDFDocument.alloc.initWithURL($.NSURL.fileURLWithPath(a[0]))
            d.writeToFileWithOptions(a[1], $(a[2] ? {PDFDocumentUserPasswordOption: 'pw', PDFDocumentOwnerPasswordOption: 'own'} :
                {PDFDocumentOwnerPasswordOption: 'own', PDFDocumentAccessPermissionsOption: 0})) }"""
        plain, made = self.home / "plain", self.home / "made"
        plain.write_bytes(REPORT)
        for more, status in ((["pw"], "password"), ([], "copying not allowed")):
            subprocess.run([browser_file.OSASCRIPT, "-l", "JavaScript", "-e", code, str(plain), str(made)] + more, check=True, timeout=20)
            self.assertEqual((await self.read(made.read_bytes()))["status"], status)

    @MAC
    async def test_in_the_workers_thread(self):
        """browser_host runs its loop beside the main thread, which matters for child processes."""
        self.path.write_bytes(REPORT)
        result = await asyncio.to_thread(lambda: asyncio.run(browser_file.read(self.path, self.home)))
        self.assertEqual(result["status"], "ok")

    async def boxed(self, script):
        with patch.object(browser_file, "READER", script):
            return (await browser_file._pdf(self.path, self.home))["status"]

    @MAC
    async def test_reader_is_stopped(self):
        self.path.write_bytes(REPORT)
        real, started = asyncio.create_subprocess_exec, []

        async def start(*args, **kw):
            started.append(await real(*args, **kw))
            return started[-1]
        with patch.object(browser_file.asyncio, "create_subprocess_exec", start):
            with patch.object(browser_file, "READING", 1):
                self.assertEqual(await self.boxed("function run() { while (true) {} }"), "took too long")
            with patch.object(browser_file, "READER", "function run() { while (true) {} }"):
                task = asyncio.create_task(browser_file._pdf(self.path, self.home))
                while len(started) < 2:
                    await asyncio.sleep(.01)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual([p.returncode for p in started], [-signal.SIGKILL] * 2)
        self.assertEqual(await self.boxed("function run() { throw 1 }"), "reader failed")
        with patch.object(browser_file, "READING", -3), patch.object(browser_file.asyncio, "wait_for", lambda work, _: work):
            began = time.monotonic()  # a killed worker stops nothing, so the reader ends by itself
            self.assertEqual(await self.boxed("function run() { while (true) {} }"), "reader failed")
            self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(await self.boxed("function run() { return '[]' }"), "reader failed")

    @MAC
    async def test_box(self):
        """Each refusal of the box, next to the same thing outside it."""
        self.path.write_bytes(b"mine")
        secret = self.home / "secret"
        secret.write_text("secret")
        sleeper = subprocess.Popen(["/bin/sleep", "60"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        temps = [tempfile.NamedTemporaryFile(dir=where) for where in ("/private/tmp", "/private/var/tmp")]
        for temp in temps:
            self.addCleanup(temp.close)
            temp.write(b"secret")
            temp.flush()
        load = "const load = p => $.NSString.stringWithContentsOfFileEncodingError(p, 4, null).js === undefined ? 'refused' : 'ok';"
        head = "ObjC.import('Foundation'); ObjC.import('AppKit'); ObjC.import('signal'); ObjC.import('stdlib');" + load
        server = SITE.rpartition(":")[2]
        for what, code, inside, outside in (
                ("its file", "load(%r)" % str(self.path), "ok", "ok"),
                ("home", "load(%r)" % str(secret), "refused", "ok"),
                ("temp folder", "load(%r)" % temps[0].name, "refused", "ok"),
                ("other temp folder", "load(%r)" % temps[1].name, "refused", "ok"),
                ("people's folders", "load(%r)" % str(Path(__file__).resolve()),
                 "refused" if str(Path(__file__).resolve()).startswith("/Users/") else "ok", "ok"),
                ("write", "$('x').writeToFileAtomicallyEncodingError(%r, false, 4, null) ? 'ok' : 'refused'" % str(self.home / "new"), "refused", "ok"),
                ("network", "$.NSData.dataWithContentsOfURL($.NSURL.URLWithString('http://127.0.0.1:%s/a.csv')).js === undefined ? 'refused' : 'ok'" % server, "refused", "ok"),
                ("signal", "$.kill(%d, 0) === 0 ? 'ok' : 'refused'" % sleeper.pid, "refused", "ok"),
                ("program", "$.system('/usr/bin/true') === 0 ? 'ok' : 'refused'", "refused", "ok"),
                ("clipboard", "$.NSPasteboard.generalPasteboard.changeCount > 0 ? 'ok' : 'refused'", "refused", None),
                ("environment", "ObjC.unwrap($.NSProcessInfo.processInfo.environment.objectForKey('SECRET')) ? 'ok' : 'refused'", "refused", None)):
            with self.subTest(what), patch.dict(os.environ, SECRET="x"):
                script = head + "function run() { return JSON.stringify({status: %s}) }" % code
                self.assertEqual(await self.boxed(script), inside)
                if what == "home":  # the test's own is in a temp folder, too: tests.parallel's is in /tmp
                    elsewhere = browser_file.BOX
                    for temp in ("/private/tmp", "/private/var/tmp", "/private/var/folders"):
                        elsewhere = elsewhere.replace('(subpath "%s")' % temp, "")
                    for box, answer in ((elsewhere, "refused"), (elsewhere.replace('(subpath (param "HOME"))', ""), "ok")):
                        with patch.object(browser_file, "BOX", box):
                            self.assertEqual(await self.boxed(script), answer)
                if outside:
                    with patch.object(browser_file, "BOX", "(version 1)(allow default)"):
                        self.assertEqual(await self.boxed(script), outside)


# The setup is borrowed, not the tests.
for _name in [name for name in dir(base.Sessions) if name.startswith("test_")]:
    setattr(Opened, _name, None)
