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

# Chromium's own error page has no site's origin. A certificate warning is one too:
# goto can take it from the human, a known limit in docs/browser-session.md.
# A visible field marked as user name or one-time code means somebody is signing in
# again. Hidden ones are often there for password managers only.
LOST = """sites => location.protocol === 'chrome-error:' || sites.includes(location.origin) &&
    !document.querySelector('input[type=password]') &&
    ![...document.querySelectorAll('input[autocomplete]')].some(el => {
        const box = el.getBoundingClientRect();
        return /(^|\\s)(username|one-time-code)(\\s|$)/i.test(el.getAttribute('autocomplete')) &&
            el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
            box.width > 1 && box.height > 1 && box.right + scrollX > 0 && box.bottom + scrollY > 0;
    })"""

# Which of several equal controls stands in the same list item, table row or card as
# an exact visible text? Returns the indexes that fit. Nearness on the screen says
# nothing: an item may lack the button while its neighbour has it. So both must share
# an item we can recognize, and nothing in it may look like a second item's name.
# When the page doesn't show where items begin and end, nothing fits.
NEAR = r"""([els, near]) => {
    const norm = s => (s || '').replace(/\s+/g, ' ').trim();
    const flat = s => (s || '').replace(/\s+/g, '').toLowerCase();
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible';
    const classes = el => [...el.classList];
    // Two comparisons, each erring towards a refusal. alike: may be two items or names,
    // a sold out one often has classes of its own. same: surely two of a kind.
    const pair = (a, b) => a.localName === b.localName &&
        [classes(a), classes(b)].sort((p, q) => p.length - q.length);
    const alike = (a, b) => {
        const [x, y] = pair(a, b) || [];
        return !!x && (!x.length || x.some(c => y.includes(c)));
    };
    const same = (a, b) => {
        const [x, y] = pair(a, b) || [];
        return !!x && (x.length ? x.every(c => y.includes(c)) : !y.length);
    };
    const kind = el => el.getAttribute('role') || el.localName;
    const row = el => ['tr', 'row'].includes(kind(el));
    const entry = el => row(el) || ['li', 'listitem', 'article'].includes(kind(el));
    const item = el => entry(el) || (classes(el).length && el.parentElement &&
        [...el.parentElement.children].some(other => other !== el && same(el, other)));
    const control = 'button,a[href],input,select,textarea,[role=button],[role=link]';
    const wanted = norm(near), key = flat(near);
    let names = [...document.body.querySelectorAll('*')].filter(el =>
        flat(el.textContent).includes(key) && visible(el) && norm(el.innerText) === wanted);
    names = names.filter(el => !names.some(other => other !== el && el.contains(other)) &&
        !els.some(button => button.contains(el)));
    const together = (name, button) => {
        let shared = name.parentElement, a = name, b = button;
        while (shared && !shared.contains(button)) [a, shared] = [shared, shared.parentElement];
        if (!shared) return false;
        while (b.parentElement !== shared) b = b.parentElement;
        // An item that holds only one of the two: they belong to different items.
        for (const end of [name, button])
            for (let el = end; el !== shared; el = el.parentElement) if (entry(el)) return false;
        if (row(shared)) {
            // Cells of one row look alike. Text beside the button may name another item.
            const rest = b.cloneNode(true);
            rest.querySelectorAll(control).forEach(el => el.remove());
            if (a.rowSpan > 1 || b !== button && norm(rest.textContent)) return false;
        } else if (alike(a, b)) return false;
        let box = row(shared) ? a : shared;
        while (!row(shared) && !item(box)) {
            box = box.parentElement;
            if (!box || box === document.body) return false;
        }
        return ![...box.querySelectorAll(CSS.escape(name.localName))].some(el => alike(el, name) &&
            visible(el) && norm(el.innerText) && norm(el.innerText) !== wanted);
    };
    return els.flatMap((el, i) => names.some(name => together(name, el)) ? [i] : []);
}"""


ROLES = ("button", "link", "textbox", "searchbox", "checkbox", "radio",
         "combobox", "option", "tab", "menuitem", "switch", "spinbutton")


# Initial provider adapter: English Google Schedule, one rendered batch.
CHIPS = '[role=main] [data-eventid]'
_CALENDAR = r"""
    const visible = el => el.isConnected && el.getClientRects().length &&
        getComputedStyle(el).visibility === 'visible';
    const dialogs = [...document.querySelectorAll('[role=dialog]')].filter(visible);
    if (location.origin !== 'https://calendar.google.com' ||
        !/^\/calendar\/(?:u\/\d+\/)?r\/agenda(?:\/|$)/.test(location.pathname) ||
        document.querySelector('input[type=password]')) return null;
"""
AGENDA = "([nodes, selector]) => {" + _CALENDAR + """
    const current = document.querySelectorAll(selector);
    if (dialogs.length || current.length !== nodes.length ||
        nodes.some((el,i) => el !== current[i] || !visible(el) ||
            el.closest('a,form') || el.querySelector('a,button,input') ||
            el.getAttribute('role') !== 'button')) return null;
    const rows = nodes.map(el => [el.getAttribute('aria-label'), el.getAttribute('data-eventid')]);
    return rows.every(([label,id]) => label && label.length <= 1024 && id && id.length <= 512)
        && new Set(rows.map(row => row[1])).size === rows.length ? rows : null;
}"""
DETAILS = "id => {" + _CALENDAR + """
    if (dialogs.length !== 1) return null;
    const box = dialogs[0];
    const ids = [box, ...box.querySelectorAll('[data-eventid]')]
        .map(el => el.getAttribute('data-eventid')).filter(Boolean);
    if (!ids.length || ids.some(key => key !== id) ||
        box.getAttribute('aria-busy') === 'true') return null;
    const text = box.innerText;
    const links = [...box.querySelectorAll('a[href]')].filter(visible)
        .map(a => [a.innerText || a.getAttribute('aria-label') || '', a.href]);
    if (!text || text.length > 32768 || links.length > 64 ||
        links.some(([name,url]) => name.length > 1024 || url.length > 4096)) return null;
    return [text, links];
}"""


LATE = 1  # seconds after a click in which a new tab still counts as opened by it
NEW_TAB = "closed; the action itself happened, so read and check before trying it again"
OLD_TAB = "closed; it came from something earlier, this action did nothing"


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
        # Only the first tab is ever read or driven. Others are the human's, for
        # example a login popup, unless one opens during the employee's own action.
        self.opened = None
        page.context.on("page", lambda tab: self.opened is not None and self.opened.append(tab))

    def other_tab(self):
        return any(tab is not self.page for tab in self.page.context.pages)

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

    async def lost(self, sites):
        """On one of these origins without a password field, or on the browser's own error page.

        Says nothing else about the page."""
        try:
            return await self.page.evaluate(LOST, sites)
        except Exception:  # navigating
            return False

    async def _probe(self, read):
        labels = self.page.get_by_text(self.landmark, exact=True)
        return await labels.evaluate_all(PROBE, [self.site, self.landmark, read])

    async def read(self):
        if self.site == "https://calendar.google.com":
            return {"status": "private_calendar"}
        return await self._probe(True)

    async def calendar(self, zone, now):
        """Open a single Schedule chip; never click a detail or export its text."""
        from .browser_calendar import next_event, schedule, zoom_target
        refused = {"status": "unavailable"}, None
        if self.site != "https://calendar.google.com":
            return refused
        nodes = await self.page.locator(CHIPS).element_handles()
        try:
            if not 0 < len(nodes) <= 256:
                return refused
            labels = await self.page.evaluate(AGENDA, [nodes, CHIPS])
            if not labels:
                return refused
            status, row = next_event(schedule([label for label, _ in labels], zone), now)
            if not row:
                return {"status": status}, None
            if ((await self._probe(False))["status"] != "ready"
                    or await self.page.evaluate(AGENDA, [nodes, CHIPS]) != labels):
                return refused
            await nodes[row.index].click()
            await self.page.wait_for_selector('[role=dialog]:visible', state="visible")
            event_id = labels[row.index][1]
            details = await self.page.evaluate(DETAILS, event_id)
            if not details:
                return refused
            # Reject a dialog still changing after the initial render.
            await asyncio.sleep(0.25)
            if await self.page.evaluate(DETAILS, event_id) != details:
                return refused
            status, target = zoom_target(*details)
            return {"status": status, "start": row.start.isoformat()}, target
        finally:
            for node in nodes:
                with suppress(Exception):
                    await node.dispose()

    async def perform(self, action, url, name, role, value, near=None):
        # goto may load for long, and the human can open a login popup meanwhile.
        clicks = action in ("click", "submit")
        opened = []
        if clicks:
            self.opened = opened
        try:
            result = await self._act(action, url, name, role, value, near)
            if clicks and result["status"] == "dispatched":
                await asyncio.sleep(LATE)
        except Exception:
            await self._close_tabs(opened)
            raise
        finally:
            self.opened = None
        if opened:
            await self._close_tabs(opened)
            closed = NEW_TAB if result["status"] == "dispatched" else OLD_TAB
            result["new_tab"] = closed if all(tab.is_closed() for tab in opened) else "open"
        return result

    async def _close_tabs(self, tabs):
        for tab in tabs:
            with suppress(Exception):
                await asyncio.wait_for(tab.close(), 5)

    async def _act(self, action, url, name, role, value, near):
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
                found = elements
                if near is not None:
                    fits = await self.page.evaluate(NEAR, [elements, near])
                    found = [elements[i] for i in fits]
                if len(found) != 1:
                    return {"status": "ambiguous" if found else "missing"}
                el = found[0]
                if (not await el.is_enabled() or
                        (action == "fill" and not await el.is_editable()) or
                        (await self._probe(False))["status"] != "ready" or
                        not await el.evaluate(TARGET, [self.site, action]) or
                        # A list may reuse the same button for another item meanwhile.
                        (near is not None and await self.page.evaluate(NEAR, [elements, near]) != fits)):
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
