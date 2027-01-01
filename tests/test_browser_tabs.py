"""Other tabs and sign-in pages in real headless Chromium, fixed HTML, no network. Skipped without the browser extra."""
import asyncio
import contextlib
import unittest
from unittest.mock import patch

from synthetics import browser_driver
from synthetics.browser_driver import Window

SITE = "https://app.example"
APP = """<!doctype html><h1>Inventory</h1><p>none</p>
<script>const mark = () => document.querySelector('p').innerText = 'clicked';</script>
<a href="/other" target=_blank onclick="mark()">Help</a>
<a href="/other" target=_blank rel=noopener onclick="mark()">Manual</a>
<button onclick="mark(); window.open('/other', 'x', 'width=400,height=300')">Chat</button>
<button onclick="mark(); setTimeout(() => window.open('/other'), 200)">Soon</button>
<button onclick="mark(); setTimeout(() => window.open('/other'), 1200)">Later</button>
<button onclick="mark()">Plain</button>
<form target=_blank action="/other"><button>Send</button></form>"""


class Tabs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("optional browser extra")
        self.driver = await async_playwright().start()
        try:
            self.browser = await self.driver.chromium.launch(headless=True)
        except Exception:
            await self.driver.stop()
            self.skipTest("Chromium not installed")
        context = await self.browser.new_context()
        self.body = APP
        await context.route("**/*", self.answer)
        self.page = await context.new_page()
        self.window = Window(self.driver, self.browser, self.page)
        await self.start()

    async def asyncTearDown(self):
        with contextlib.suppress(Exception):
            await self.window.close()

    async def answer(self, route):
        await route.fulfill(content_type="text/html", body=self.body if route.request.url == SITE + "/" else "<h1>Other</h1>")

    async def start(self):
        await self.window.goto(SITE + "/")
        self.assertTrue(await self.window.ready(SITE, "Inventory"))

    async def tabs(self, count):
        for _ in range(60):
            if len(self.page.context.pages) == count:
                return
            await asyncio.sleep(.05)
        self.fail("expected %d tabs, found %d" % (count, len(self.page.context.pages)))

    async def test_a_popup_of_the_human_stays_and_work_goes_on_after_it(self):
        await self.page.get_by_role("button", name="Chat").click()  # not through perform: the human's own click
        await self.tabs(2)
        await asyncio.sleep(.2)
        self.assertFalse(self.window.closed.is_set())
        self.assertTrue(self.window.other_tab())
        popup = self.page.context.pages[1]
        self.assertFalse(popup.is_closed())
        await popup.close()
        self.assertFalse(self.window.other_tab())
        self.assertIn("Inventory", (await self.window.read())["text"])

    async def test_a_tab_from_the_employees_click_is_closed_and_reported(self):
        for action, name in (("click", "Help"), ("click", "Manual"), ("click", "Chat"), ("click", "Soon"), ("submit", "Send")):
            with self.subTest(name):
                await self.start()
                result = await self.window.perform(action, None, name, None, None)
                self.assertFalse(self.window.closed.is_set())
                self.assertEqual(result["status"], "dispatched")
                self.assertIn("closed; the action itself happened", result.get("new_tab", ""))
                await self.tabs(1)
                text = (await self.window.read())["text"]
                self.assertIn("none" if name == "Send" else "clicked", text)

    async def test_no_word_of_a_tab_when_none_opened(self):
        self.assertEqual(await self.window.perform("click", None, "Plain", None, None), {"status": "dispatched"})

    async def test_an_earlier_tab_doesnt_make_a_click_that_did_nothing_look_done(self):
        self.body += "<button>Twin</button><button>Twin</button><button disabled>Off</button>"
        act = self.window._act

        async def late(*args):  # the tab of something earlier is reported only now
            await self.page.evaluate("() => { window.open('/other'); }")
            await self.tabs(2)
            return await act(*args)
        for name, status in (("Gone", "missing"), ("Twin", "ambiguous"), ("Off", "unavailable")):
            with self.subTest(name):
                await self.start()
                with patch.object(self.window, "_act", late):
                    result = await self.window.perform("click", None, name, None, None)
                self.assertEqual(result["status"], status)
                self.assertIn("closed", result["new_tab"])
                self.assertIn("did nothing", result["new_tab"])
                await self.tabs(1)

    async def test_a_late_tab_stays_open(self):
        with patch.object(browser_driver, "LATE", .2, create=True):
            self.assertEqual(await self.window.perform("click", None, "Later", None, None), {"status": "dispatched"})
        await self.tabs(2)
        await asyncio.sleep(.3)
        self.assertFalse(self.window.closed.is_set())
        self.assertTrue(self.window.other_tab())

    async def test_a_popup_during_goto_stays_open(self):
        self.body += "<script>window.open('/other')</script>"
        self.assertEqual(await self.window.perform("goto", SITE + "/", None, None, None), {"status": "dispatched"})
        await self.tabs(2)
        await asyncio.sleep(.3)
        self.assertFalse(self.window.closed.is_set())
        self.assertTrue(self.window.other_tab())

    async def test_a_failed_click_leaves_no_tab(self):
        async def act(*_):
            await self.page.get_by_role("button", name="Chat").click()
            await self.tabs(2)
            raise TimeoutError
        with patch.object(self.window, "_act", act):
            with self.assertRaises(TimeoutError):
                await self.window.perform("click", None, "Chat", None, None)
        await self.tabs(1)
        await self.page.get_by_role("button", name="Chat").click()  # the next one is the human's again
        await self.tabs(2)
        await asyncio.sleep(.2)
        self.assertTrue(self.window.other_tab())

    async def test_closing_with_two_tabs(self):
        await self.page.get_by_role("button", name="Chat").click()
        await self.tabs(2)
        await asyncio.sleep(.2)
        self.assertFalse(self.window.closed.is_set())
        await self.page.close()  # the first tab, by hand
        await asyncio.wait_for(self.window.closed.wait(), 2)
        await self.window.close()
        self.assertFalse(self.browser.is_connected())

    async def test_goto_leaves_sign_in_fields_alone(self):
        for field, lost in (
                ("<input autocomplete=username>", False),
                ("<input autocomplete='section-a Username webauthn'>", False),
                ("<input autocomplete=one-time-code>", False),
                ("<div style='height:3000px'></div><input autocomplete=username>", False),
                ("<input autocomplete=email>", True),
                ("<input autocomplete=my-username>", True),
                ("<input name=username>", True),
                ("<input type=hidden autocomplete=username>", True),
                ("<input style='display:none' autocomplete=username>", True),
                ("<input style='visibility:hidden' autocomplete=username>", True),
                ("<div style='opacity:0'><input autocomplete=username></div>", True),
                ("<input style='position:absolute;left:-9999px' autocomplete=username>", True),
                ("<input style='position:absolute;top:-9999px' autocomplete=username>", True),
                ("<input style='width:1px;height:1px;padding:0;border:0' autocomplete=username>", True)):
            with self.subTest(field):
                self.body = "<!doctype html><h1>Inventory</h1><button>Save</button>" + field
                await self.start()
                self.assertIs(await self.window.lost([SITE]), lost)
                # An ordinary page with such a field stays usable while its landmark is there.
                self.assertEqual((await self.window.read())["status"], "ready")
                self.assertEqual((await self.window.perform("click", None, "Save", None, None))["status"], "dispatched")


if __name__ == "__main__":
    unittest.main()
