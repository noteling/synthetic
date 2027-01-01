import asyncio
import contextlib
import unittest

from synthetics.browser_driver import Window

SITE = "https://shop.example"
SIGN_IN = "https://login.example"


class Unreachable(unittest.IsolatedAsyncioTestCase):
    """A real error page: nothing but Chromium can say what it looks like."""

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
        self.page = await self.browser.new_page()
        await self.page.route("**/*", self.answer)
        self.window = Window(self.driver, self.browser, self.page)

    async def asyncTearDown(self):
        with contextlib.suppress(Exception):
            await self.window.close()

    async def answer(self, route):
        if route.request.url.endswith("/gone"):
            return await route.abort("namenotresolved")
        field = "<input type=password>" if "/password" in route.request.url else ""
        await route.fulfill(body="<!doctype html><body><h1>Products</h1>" + field, content_type="text/html")

    async def lost(self):
        """The error page appears a moment after goto fails."""
        for _ in range(50):
            if self.page.url.startswith("chrome-error:") and await self.window.lost([SITE]):
                return True
            await asyncio.sleep(0.05)
        return False

    async def test_goto_can_leave_the_error_page(self):
        for address in (SITE + "/gone", "https://other.example/gone"):
            with self.subTest(address):
                await self.window.goto(SITE)
                self.assertTrue(await self.window.ready(SITE, "Products"))
                with self.assertRaises(Exception):
                    await self.window.goto(address)
                self.assertTrue(await self.lost())
                self.assertFalse(await self.window.ready(SITE, "Products"))
                await self.window.goto(SITE)
                self.assertTrue(await self.window.ready(SITE, "Products"))

    async def test_pages_for_the_human_stay_theirs(self):
        for address, expected in ((SITE + "/", True), (SITE + "/password", False),
                                  (SIGN_IN + "/", False), (SIGN_IN + "/password", False)):
            with self.subTest(address):
                await self.window.goto(address)
                self.assertIs(await self.window.lost([SITE]), expected)


if __name__ == "__main__":
    unittest.main()
