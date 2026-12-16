"""Optional async Playwright adapter. No persistent profile or control port."""
from __future__ import annotations

import asyncio
from contextlib import suppress


# Recheck in the same document and JS turn that produces the text. Never
# serialize HTML, storage, href attributes, or form field .value properties.
PROBE = r"""(labels, [site, landmark, read]) => {
    const wait = {status:'waiting'};
    if (location.origin !== site || document.querySelector('input[type=password]'))
        return wait;
    const norm = s => s.replace(/\s+/g, ' ').trim();
    if (!labels.some(el => el.isConnected && el.getClientRects().length &&
        getComputedStyle(el).visibility === 'visible' &&
        norm(el.innerText || '') === norm(landmark))) return wait;
    if (!read) return {status:'ready'};
    const text = document.body.innerText;
    const controls = [];
    for (const el of document.querySelectorAll('button,a[href],input,textarea,select,[role]')) {
        if (!el.getClientRects().length || getComputedStyle(el).visibility !== 'visible') continue;
        const name = norm(el.getAttribute('aria-label') ||
            Array.from(el.labels || [], label => label.innerText).join(' ') ||
            (['textarea','input','select'].includes(el.localName) ? '' : el.innerText) || '');
        if (name) controls.push({kind:(el.getAttribute('role') || el.localName).slice(0,32),
                                 name:name.slice(0,256)});
        if (controls.length === 80) break;
    }
    return {status:'ready', controls, text:text.slice(0,12000), truncated:text.length>12000};
}"""

TARGET = """(el, [site, action]) => {
    if (!el.isConnected || location.origin !== site ||
        document.querySelector('input[type=password]') ||
        el.matches('input[type=file],input[type=password],input[type=hidden]')) return false;
    if (action === 'submit')
        return !!el.form && (el.type === 'submit' || el.type === 'image');
    return true;
}"""

ROLES = ("button", "link", "textbox", "searchbox", "checkbox", "radio",
         "combobox", "option", "tab", "menuitem", "switch", "spinbutton")


class Window:
    def __init__(self, driver, browser, page):
        self.driver = driver
        self.browser = browser
        self.page = page
        self.closed = asyncio.Event()
        page.set_default_timeout(5000)
        page.on("close", lambda *_: self.closed.set())
        page.on("crash", lambda *_: self.closed.set())
        browser.on("disconnected", lambda *_: self.closed.set())
        # One tab only. End the entire session rather than driving a stale tab.
        page.context.on("page", lambda *_: self.closed.set())

    async def close(self):
        self.closed.set()
        try:
            try:
                with suppress(Exception):
                    await asyncio.wait_for(self.browser.close(), 5)
                if self.browser.is_connected():
                    raise RuntimeError
            finally:
                await asyncio.wait_for(self.driver.stop(), 5)
        except Exception:
            raise ValueError("Browser teardown not confirmed. Check window manually.") from None

    async def goto(self, url):
        await self.page.goto(url, wait_until="domcontentloaded", timeout=30000)

    async def ready(self, site, landmark):
        self.site, self.landmark = site, landmark
        return (await self._probe(False))["status"] == "ready"

    async def _probe(self, read):
        labels = self.page.get_by_text(self.landmark, exact=True)
        return await labels.evaluate_all(PROBE, [self.site, self.landmark, read])

    async def read(self):
        return await self._probe(True)

    async def perform(self, action, url, name, role, value):
        if action == "goto":
            await self.goto(url)
        else:
            if role and role not in ROLES:
                return {"status": "unsupported_role"}
            locator = None
            for kind in ((role,) if role else ROLES):
                candidate = self.page.get_by_role(kind, name=name, exact=True)
                locator = candidate if locator is None else locator.or_(candidate)
            # Pin the selected node: do not silently retarget after rerender.
            elements = await locator.filter(visible=True).element_handles()
            try:
                if len(elements) != 1:
                    return {"status": "ambiguous" if elements else "missing"}
                el = elements[0]
                if (not await el.is_enabled() or
                        (action == "fill" and not await el.is_editable()) or
                        (await self._probe(False))["status"] != "ready" or
                        not await el.evaluate(TARGET, [self.site, action])):
                    return {"status": "unavailable"}
                if action == "fill":
                    await el.fill(value)
                else:
                    await el.click()
            finally:
                for element in elements:
                    with suppress(Exception):
                        await element.dispose()
        return {"status": "dispatched"}


async def launch():
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise ValueError("Install synthetics[browser] and run playwright install chromium.") from None
    driver = browser = None
    try:
        driver = await async_playwright().start()
        browser = await driver.chromium.launch(headless=False, timeout=15000)
        context = await browser.new_context(accept_downloads=False)
        return Window(driver, browser, await context.new_page())
    except BaseException as exc:
        for resource, method in ((browser, "close"), (driver, "stop")):
            if resource is not None:
                with suppress(Exception):
                    await asyncio.wait_for(getattr(resource, method)(), 5)
        if not isinstance(exc, Exception):
            raise
        raise ValueError("Could not open headed Chromium. Check display and playwright install chromium.") from None
