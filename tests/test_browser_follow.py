"""Work in one followed new tab: real sessions and headless Chromium, pages from 127.0.0.1. Skipped without the browser extra."""
import asyncio
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
import time
from unittest.mock import patch

from synthetics import browser_driver, browser_session
from synthetics.browser_driver import Window
from tests import test_browser_session as base

COUNT = """<button onclick="this.dataset.n = +(this.dataset.n || 0) + 1">Save</button>
<label>Note <input></label><form onsubmit="event.preventDefault(); document.title = 'sent'"><button>Send</button></form>"""
OPEN = "<button onclick=\"%s\">%s</button>"
FIRST = "<!doctype html><title>first</title><h1>Inventory</h1>" + COUNT + "".join(OPEN % pair for pair in (
    ("window.open('/report')", "Report"),
    ("window.open('/slow')", "Slow"),
    ("window.open('/slow', '_blank', 'noopener')", "Apart"),
    ("window.open('/hop')", "Early"),
    ("window.open('/report'); window.open('/slow')", "Two"),
    ("let w = window.open(''); setTimeout(() => w.location = '/report', 200)", "Blank first"),
    ("window.open('/login')", "Login"),
    ("window.open('/empty', '_blank', 'noopener')", "Empty"),
    ("window.open('/reset')", "Broken"),
    ("window.open('OTHER/report')", "Elsewhere"),
    ("let w = window.open('/report'); setTimeout(() => w.close(), 200)", "Brief")))
REPORT = "<!doctype html><title>second</title><h1>Report</h1>" + COUNT + OPEN % ("window.open('/report')", "More") + OPEN % (
    "setTimeout(() => window.close(), 300)", "Done")
PAGES = {"/": FIRST, "/report": REPORT, "/slow": REPORT, "/old": "<h1>Old</h1>",
         "/login": "<h1>Report</h1><input type=password>", "/plain": "<h1>Moved</h1>"}

MOVED = {"/hop": "/old", "/empty": "/nothing", "/nothing": ""}


class Pages(BaseHTTPRequestHandler):
    delay = {}

    def do_GET(self):
        time.sleep(self.delay.get(self.path, 0))
        with contextlib.suppress(OSError):  # the browser may have gone
            if self.path == "/reset":  # the connection breaks
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if self.path in MOVED:  # a company login redirects like this
                self.send_response(302 if MOVED[self.path] else 204)
                self.send_header("Location", MOVED[self.path])
                self.end_headers()
                return
            self.send_response(200 if self.path in PAGES else 404)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGES.get(self.path, "").replace("OTHER", OTHER).encode())

    def log_message(self, *_):
        pass


SERVER = ThreadingHTTPServer(("127.0.0.1", 0), Pages)
SITE = "http://127.0.0.1:%d" % SERVER.server_port
OTHER = "http://localhost:%d" % SERVER.server_port


def setUpModule():
    threading.Thread(target=SERVER.serve_forever, daemon=True).start()


def tearDownModule():
    SERVER.shutdown()
    SERVER.server_close()


class Follow(base.Sessions):
    """One session per test, as an employee uses it."""

    async def asyncSetUp(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("optional browser extra")
        await super().asyncSetUp()
        driver = await async_playwright().start()
        try:
            browser = await driver.chromium.launch(headless=True)
        except Exception:
            await driver.stop()
            self.skipTest("Chromium not installed")
        self.context = await browser.new_context()
        self.delay = Pages.delay = {"/slow": 1.6, "/old": 1}
        self.page = await self.context.new_page()
        self.window = Window(driver, browser, self.page)
        self.run = self.caller()
        receipt = await self.call(self.run, "browser_session_request", dict(self.args, url=SITE + "/", return_origin=SITE))
        self.session = self.controller.sessions[receipt["session"]]
        self.assertEqual(await self.act("status"), {"status": "ready"})

    async def call(self, run, name, args):
        return await self.controller.worker_call(run, lambda: True, name, args)

    async def act(self, action, name=None, run=None, pair=None, **kw):
        args = dict(kw, session=self.session.id, action=action)
        if name:
            args["name"] = name
        if pair:
            args.update(next_origin=pair[0], next_name=pair[1])
        return await self.call(run or self.run, "browser_session", args)

    async def follow(self, name="Report", pair=(SITE, "Report"), **kw):
        result = await self.act("click", name, pair=pair, **kw)
        self.assertIn("followed;", result.get("new_tab", ""))
        self.assertEqual((result["status"], result.get("tab")), ("dispatched", "new"))
        return self.window.page

    async def until(self, test):
        for _ in range(100):
            if test():
                return
            await asyncio.sleep(.05)
        self.fail("timed out")

    async def untouched(self, page=None):
        state = await (page or self.page).evaluate(
            "() => [document.querySelector('button').dataset.n || '', document.querySelector('input').value, document.title]")
        self.assertEqual(state[:2] + [state[2] == "sent"], ["", "", False])

    async def parallel(self):
        """What an employee may have sent at once, meant for the tab."""
        return await asyncio.gather(self.act("fill", "Note", value="a"), self.act("fill", "Note", value="b"),
                                    self.act("submit", "Send"), self.act("read"), self.act("goto", url=SITE + "/plain"),
                                    self.act("close_tab"))

    async def held(self, tab):
        for result in await self.parallel():
            self.assertEqual(result, {"status": "waiting", "tab": tab})
        await self.untouched()
        self.assertEqual(self.page.url, SITE + "/")

    async def test_work_in_the_tab_and_go_back(self):
        for name in ("Report", "Slow", "Apart", "Blank first"):
            with self.subTest(name):
                tab = await self.follow(name)
                self.assertIsNot(tab, self.page)
                result = await self.act("read")
                self.assertEqual((result["status"], result["tab"]), ("ready", "new"))
                self.assertIn("Report", result["text"])
                self.assertEqual(await self.act("fill", "Note", value="x"), {"status": "dispatched", "tab": "new"})
                self.assertEqual(await tab.locator("input").input_value(), "x")
                await self.untouched()
                self.session.meeting = ("ref", "", None)
                self.assertEqual(await self.act("close_tab"), {"status": "ready"})
                self.assertIsNone(self.session.meeting)
                self.assertEqual(self.context.pages, [self.page])
                self.assertIn("Inventory", (await self.act("read"))["text"])
        self.assertEqual(await self.act("close_tab"), {"status": "ready"})  # nothing to close

    async def test_without_a_pair_it_is_closed_and_says_how(self):
        for name in ("Report", "Slow", "Two"):
            with self.subTest(name):
                result = await self.act("click", name)
                self.assertIn("closed;", result.get("new_tab", ""))
                self.assertIn("next_origin", result["new_tab"])
                self.assertNotIn("tab", result)
                self.assertEqual(self.context.pages, [self.page])
                self.assertEqual(await self.act("status"), {"status": "ready"})

    async def test_every_answer_says_it_also_in_a_later_run(self):
        tab = await self.follow()
        self.store.run_finish(self.run.run_id, "done")
        later = self.caller()
        self.assertEqual(await self.act("status", run=later), {"status": "ready", "tab": "new"})
        self.assertEqual(await self.act("click", "Gone", run=later), {"status": "missing", "tab": "new"})
        with patch.object(self.window, "_act", side_effect=RuntimeError):
            result = await self.act("click", "Save", run=later)
        self.assertEqual((result["status"], result["tab"]), ("failed", "new"))
        await tab.evaluate("document.querySelector('h1').remove()")
        result = await self.act("status", run=later)
        self.assertEqual((result["status"], result["tab"]), ("waiting", "new"))

    async def test_nothing_acts_after_the_tab_closed_until_status(self):
        tab = await self.follow()
        await tab.close()
        await self.held("closed")
        await self.held("closed")
        self.assertEqual(await self.act("status"), {"status": "ready"})
        self.assertEqual(await self.act("fill", "Note", value="x"), {"status": "dispatched"})
        self.assertEqual(await self.page.locator("input").input_value(), "x")

    async def test_the_tab_closes_during_an_action(self):
        await self.follow()
        result = await self.act("click", "Done")
        self.assertEqual(result, {"status": "dispatched", "tab": "closed"})
        await self.held("closed")
        self.assertEqual(await self.act("status"), {"status": "ready"})

    async def test_the_tab_closes_between_check_and_click(self):
        tab = await self.follow()
        probe, checks = self.window._probe, []

        async def closing(read):
            result = await probe(read)
            checks.append(result)
            if len(checks) == 2:  # the last check before the click
                await tab.close()
            return result
        with patch.object(self.window, "_probe", closing):
            result = await self.act("click", "Save")
        self.assertEqual(len(checks), 2)
        self.assertEqual((result["status"], result["tab"], result["effect"]), ("failed", "closed", "unknown"))
        await self.untouched()

    async def test_a_tab_that_opens_and_closes(self):
        result = await self.act("click", "Brief", pair=(SITE, "Report"))
        self.assertEqual((result["status"], result.get("tab")), ("dispatched", "closed"))
        await self.held("closed")
        self.assertEqual(await self.act("status"), {"status": "ready"})

    async def test_nothing_acts_after_a_tab_was_not_followed(self):
        result = await self.act("click", "Two", pair=(SITE, "Report"))
        self.assertIn("several tabs", result.get("new_tab", ""))
        self.assertEqual(result["tab"], "not followed")
        self.assertEqual(self.context.pages, [self.page])
        await self.held("not followed")
        self.assertEqual(await self.act("status"), {"status": "ready"})  # the first page kept its own pair
        self.assertEqual(await self.act("fill", "Note", value="x"), {"status": "dispatched"})

    async def test_a_tab_that_takes_too_long(self):
        self.delay["/slow"] = 3
        with patch.object(browser_driver, "SLOW", .3, create=True):
            result = await self.act("click", "Slow", pair=(SITE, "Report"))
        self.assertIn("not open yet", result.get("new_tab", ""))
        await self.held("not followed")
        self.assertEqual(await self.act("status"), {"status": "ready"})
        await self.until(lambda: len(self.context.pages) == 2)
        self.assertEqual(await self.act("status"), {"status": "waiting", "other_tab": "open"})
        await self.context.pages[1].close()
        self.assertEqual(await self.act("status"), {"status": "ready"})

    async def test_no_wait_for_a_tab_that_never_comes(self):
        began = time.monotonic()
        self.assertEqual(await self.act("click", "Empty", pair=(SITE, "Inventory")), {"status": "dispatched"})
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(self.window.coming, {})
        self.assertEqual(self.context.pages, [self.page])

    async def test_no_second_followed_tab(self):
        tab = await self.follow()
        result = await self.act("click", "More", pair=(SITE, "Nowhere"))
        self.assertIn("from the new tab", result["new_tab"])
        self.assertEqual(result["tab"], "not followed")
        for result in await self.parallel():
            self.assertEqual(result, {"status": "waiting", "tab": "not followed"})
        await self.untouched(tab)
        self.assertEqual(await self.act("status"), {"status": "ready", "tab": "new"})
        self.assertIs(self.window.page, tab)
        self.assertEqual(await self.act("close_tab"), {"status": "ready"})

    async def test_an_earlier_tab_is_neither_followed_nor_closed(self):
        self.delay.update({"/hop": 1.3, "/slow": 4})  # redirects during our click, arrives before our tab
        await self.page.get_by_role("button", name="Early").click()  # the human's
        await asyncio.sleep(.5)
        tab = await self.follow_beside("Slow")
        self.assertTrue(tab.url.endswith("/slow"))
        early = [page for page in self.context.pages if page not in (self.page, tab)]
        self.assertEqual([page.url for page in early], [SITE + "/old"])
        for action in ("status", "read", "close_tab"):  # the human's turn
            self.assertEqual(await self.act(action), {"status": "waiting", "other_tab": "open", "tab": "new"})
        await early[0].close()
        self.assertEqual(await self.act("close_tab"), {"status": "ready"})

    async def follow_beside(self, name):
        result = await self.act("click", name, pair=(SITE, "Report"))
        self.assertIn("followed;", result.get("new_tab", ""))
        return self.window.page

    async def test_an_earlier_tab_whose_page_fails_during_the_click(self):
        self.delay["/reset"] = 1.2
        for name, pair in (("Save", None), ("Save", (SITE, "Inventory")), ("Report", (SITE, "Report"))):
            with self.subTest(name, pair=pair):
                await self.page.get_by_role("button", name="Broken").click()  # the human's
                await asyncio.sleep(.6)
                result = await self.act("click", name, pair=pair)
                self.assertEqual(result["status"], "dispatched")
                if name == "Report":
                    self.assertIn("followed;", result.get("new_tab", ""))
                    self.assertEqual(self.window.page.url, SITE + "/report")
                else:
                    self.assertNotIn("new_tab", result)
                    self.assertIs(self.window.page, self.page)
                broken = [page for page in self.context.pages if page not in (self.page, self.window.page)]
                self.assertEqual(len(broken), 1)
                await broken[0].close()
                await self.act("close_tab")

    async def test_a_tab_asked_for_just_before_the_click_is_not_ours(self):
        probe, checks = self.window._probe, []

        async def opening(read):
            checks.append(read)
            if len(checks) == 2:  # the last check before the click
                await self.page.evaluate("() => { window.open('/old'); }")
                await asyncio.sleep(.2)
            return await probe(read)
        with patch.object(self.window, "_probe", opening):
            tab = await self.follow_beside("Slow")
        self.assertTrue(tab.url.endswith("/slow"))
        self.assertEqual(len(self.context.pages), 3)

    async def test_a_popup_of_the_human_during_the_wait_stays(self):
        self.delay["/slow"] = 3
        task = asyncio.create_task(self.act("click", "Slow", pair=(SITE, "Report")))
        await asyncio.sleep(2)
        await self.page.evaluate("() => { window.open('/old'); }")
        result = await task
        self.assertIn("followed;", result.get("new_tab", ""))
        self.assertTrue(self.window.page.url.endswith("/slow"))
        await self.until(lambda: len(self.context.pages) == 3)

    async def test_a_tab_that_will_not_close(self):
        tab = await self.follow()

        async def stuck(tabs):
            pass
        with patch.object(self.window, "_close_tabs", stuck):
            self.assertEqual(await self.act("close_tab"), {"status": "failed", "tab": "new"})
        self.assertIs(self.window.page, tab)
        self.assertEqual(await self.act("status"), {"status": "ready", "tab": "new"})

    async def test_another_address_without_repeating_the_click(self):
        await self.follow(pair=(SITE, "Wrong"))
        self.assertEqual(await self.act("status"), {"status": "waiting", "tab": "new"})
        with patch.object(browser_session, "SETTLE", 0):
            self.assertEqual(await self.act("status"), {"status": "waiting", "landmark": "missing", "tab": "new"})
            result = await self.act("goto", url=SITE + "/report", pair=(SITE, "Report"))
        self.assertEqual(result, {"status": "dispatched", "tab": "new"})
        self.assertEqual(await self.act("status"), {"status": "ready", "tab": "new"})

    async def test_a_sign_in_page_in_the_tab(self):
        await self.follow("Login")
        with patch.object(browser_session, "SETTLE", 0):
            self.assertEqual(await self.act("goto", url=SITE + "/report"), {"status": "waiting", "tab": "new"})
        self.assertEqual(await self.act("close_tab"), {"status": "ready"})

    async def test_each_page_keeps_its_own_origin(self):
        await self.follow("Elsewhere", (OTHER, "Report"))
        self.assertEqual(await self.act("status"), {"status": "ready", "tab": "new"})
        self.assertEqual(self.session.confirmed, OTHER)
        await self.page.goto(SITE + "/plain")  # so that going back doesn't confirm it anew
        self.assertEqual(await self.act("close_tab"), {"status": "waiting"})
        self.assertEqual((self.session.confirmed, self.session.expected), (SITE, (SITE, "Inventory")))

    async def test_goto_leaves_a_first_page_that_reloads_alone(self):
        for by_hand in (True, False):
            with self.subTest(by_hand=by_hand):
                await self.page.goto(SITE + "/")
                tab = await self.follow()
                self.session.wrote = float("-inf")  # the last write was long ago
                await self.page.goto(SITE + "/plain")
                if by_hand:
                    await tab.close()
                    await self.until(lambda: self.window.tab() == "closed")
                    result = await self.act("status")
                else:
                    result = await self.act("close_tab")
                self.assertEqual(result, {"status": "waiting"})
                self.session.wrote = time.monotonic() - 11
                self.assertEqual(await self.act("status"), {"status": "waiting", "landmark": "missing"})

    async def test_a_crashed_tab_counts_as_closed(self):
        tab = await self.follow("Apart")  # the others share a process with the first page, which would crash too
        with contextlib.suppress(Exception):
            await tab.goto("chrome://crash", timeout=3000)
        await self.until(lambda: self.window.tab() == "closed")
        self.assertFalse(self.window.closed.is_set())
        await self.held("closed")
        self.assertEqual(await self.act("status"), {"status": "ready"})
        self.assertEqual(self.context.pages, [self.page])

    async def test_closing_the_first_tab_ends_the_session(self):
        await self.follow()
        await self.page.close()
        self.assertEqual((await self.act("status"))["status"], "closed")

    async def test_an_interrupted_wait_holds_the_next_run(self):
        self.delay["/slow"] = 3
        task = asyncio.create_task(self.act("click", "Slow", pair=(SITE, "Report")))
        await asyncio.sleep(1.5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.store.run_finish(self.run.run_id, "interrupted")
        later = self.caller()
        result = await self.act("fill", "Note", value="x", run=later)
        self.assertEqual((result["status"], result.get("tab")), ("waiting", "not followed"))
        await self.untouched()

    async def test_stop_during_the_wait(self):
        self.delay["/slow"] = 10
        task = asyncio.create_task(self.act("click", "Slow", pair=(SITE, "Report")))
        await asyncio.sleep(1.5)
        began = time.monotonic()
        self.feed("stop")
        self.assertEqual((await task)["status"], "closed")
        self.assertLess(time.monotonic() - began, 3)


# The setup is borrowed, not the tests.
for _name in [name for name in dir(base.Sessions) if name.startswith("test_")]:
    setattr(Follow, _name, None)
