"""Optional async Playwright adapter. No persistent profile or control port."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import time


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
SLOW = 20  # seconds to wait for a tab that was asked for in that time; its page may be slow to answer
DONE = "the action itself happened, so read and check before trying it again"
NEW_TAB = "closed; " + DONE + ". To work in such a tab, give next_origin and next_name with the click"
SEVERAL = "closed; several tabs opened, so none was followed; " + DONE
THIRD = "closed; a tab opened from the new tab can't be followed; " + DONE
TOO_SLOW = "asked for, but not open yet; if it opens, ask the human to close it; " + DONE
FOLLOWED = "followed; you work in it now, close_tab goes back to the first page"
NO_FILE = {
    "none": "no file came; " + DONE,
    "page": "a page came instead of a file; " + DONE,
    "shown": "the click led to something other than a page, PDF or text file, such as JSON or an image, which can't be read; " + DONE,
    "made": "the page made the file itself and only shows it, which can't be read; " + DONE,
    "several": "several files came, so none was read; " + DONE,
    "unclear": "a file came, but it's unclear whose it is, so it wasn't read; " + DONE,
    "download failed": "the download stopped; " + DONE,
}
OLD_TAB = "closed; it came from something earlier, this action did nothing"


class Window:
    def __init__(self, driver, browser, page):
        self.driver = driver
        self.browser = browser
        # Work happens in page: the first tab, or one new tab followed from it. page changes
        # only at the end of perform, in close_tab and in back, never in the middle of an action.
        self.first = self.page = page
        self.gone = None  # when the followed tab closed or crashed
        self.missed = False  # a tab the employee wanted to work in was not followed
        self.closed = asyncio.Event()
        page.set_default_timeout(5000)
        page.on("close", lambda *_: self.closed.set())
        page.on("crash", lambda *_: self.closed.set())
        browser.on("disconnected", lambda *_: self.closed.set())
        # Any other tab is the human's, for example a login popup, unless the employee's own
        # click asked for it. Chromium reports a tab only when its page starts to answer, but
        # the request for that page at once, so a tab is as old as its first request.
        self.coming = {}  # requests of tabs not reported yet: when they started
        self.failed = {}  # the same for requests that failed; an error page may still be reported
        self.tabs = {}  # reported tabs: when they were asked for
        self.file_cdp = None  # open_file's connection to the browser, kept until the window closes
        page.context.on("request", self._requested)
        page.context.on("requestfailed", self._failed)
        page.context.on("page", self._reported)

    def _requested(self, request):
        # A redirect continues an older request.
        if request.is_navigation_request() and not request.redirected_from and not self._tab_of(request):
            self.coming[request] = time.monotonic()

    def _failed(self, request):  # a download or an empty answer, say: no use waiting for a tab
        while request.redirected_from:
            request = request.redirected_from
        if request in self.coming:
            self.failed[request] = self.coming.pop(request)

    def _reported(self, tab):
        asked = [requests.pop(request) for requests in (self.coming, self.failed) for request in list(requests)
                 if self._tab_of(request) is tab]
        self.tabs[tab] = min(asked, default=time.monotonic())

    def _tab_of(self, request):
        try:
            return request.frame.page
        except Exception:  # not reported yet
            return None

    def other_tab(self):
        return any(tab not in (self.first, self.page) for tab in self.first.context.pages)

    def tab(self):
        """Where the employee stands: None is the first tab, "new" a followed one.

        After "closed" and "not followed" nothing may act until back()."""
        if self.gone is not None:
            return "closed"
        if self.missed:
            return "not followed"
        return None if self.page is self.first else "new"

    def _follow(self, tab):
        self.page, self.gone = tab, None
        tab.set_default_timeout(5000)
        tab.on("close", lambda *_: self._left(tab))
        tab.on("crash", lambda *_: self._left(tab))
        if tab.is_closed():
            self._left(tab)

    def _left(self, tab):
        if tab is self.page and self.gone is None:
            self.gone = time.monotonic()

    async def back(self):
        """The employee has heard that a tab closed or wasn't followed. Returns when it closed, if it did."""
        gone, self.missed = self.gone, False
        if gone is not None:
            tab = self.page
            await self._close_tabs([tab])  # a crashed one is still there
            self.page, self.gone = self.first, None
        return gone

    async def close_tab(self):
        """Close the followed tab and go back to the first one. False: still in the tab."""
        await self._close_tabs([self.page])
        if not self.page.is_closed():
            return False
        self.page, self.gone = self.first, None
        return True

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

    async def perform(self, action, url, name, role, value, near=None, follow=False):
        # goto may load for long, and the human can open a login popup meanwhile.
        if action not in ("click", "submit"):
            return await self._act(action, url, name, role, value, near)
        self.since = time.monotonic()  # _act moves it to the click itself
        until = None

        def ours(tabs):
            return [tab for tab, asked in tabs.items() if self.since <= asked <= (until or asked)]
        try:
            result = await self._act(action, url, name, role, value, near)
            done = result["status"] == "dispatched"
            if done:
                await asyncio.sleep(LATE)
            until = time.monotonic()
            while done and ours(self.coming) and time.monotonic() - until < SLOW:
                await asyncio.sleep(.05)
        except BaseException as exc:
            opened = ours(self.tabs)
            self.missed = follow and bool(opened or ours(self.coming))
            if isinstance(exc, Exception):
                await self._close_tabs(opened)
            raise
        opened, slow = ours(self.tabs), done and ours(self.coming)
        if not opened and not slow:
            return result
        if follow and len(opened) == 1 and not slow and done and self.page is self.first:
            self._follow(opened[0])
            return dict(result, new_tab=FOLLOWED)
        self.missed = follow and done
        await self._close_tabs(opened)
        if slow:
            text = TOO_SLOW
        elif not all(tab.is_closed() for tab in opened):
            text = "open"
        elif not done:
            text = OLD_TAB
        elif not follow:
            text = NEW_TAB
        else:
            text = SEVERAL if len(opened) > 1 else THIRD
        return dict(result, new_tab=text)

    async def open_file(self, name, role, near, folder, home):
        """Click like click, and read the one file that comes. Nothing of it stays on disk."""
        if self.site == "https://calendar.google.com":
            return {"status": "private_calendar"}
        from . import browser_file
        page = self.page
        about = {"site": self.site, "page": page.url.split("#")[0].split("?")[0], "page_text": self.landmark}
        catch = browser_file.Catch(self.browser, page, folder.path, self.file_cdp)
        try:
            try:
                await catch.on()
                result = await self._act("click", None, name, role, None, near, wait=False)
                if result["status"] != "dispatched":
                    return result
                in_time = await catch.wait()
                made = any(url.startswith("blob:") for url in [page.url] + [tab["url"] for tab in await catch.tabs()])
            finally:
                self.file_cdp = catch.cdp
                try:
                    await catch.off()
                except BaseException:  # also when interrupted: held pages would hang, the person's too
                    self.closed.set()  # it might still accept files, so the window must go
                    raise
                await catch.close_tabs()
            status, guid, file = catch.found()
            if status == "none":
                status = "made" if made else status if in_time else "took too long"
            if file:
                if file["name"]:  # refused before it started, it has none yet
                    about["name"] = browser_file.shown_name(file["name"])
                about["from"] = browser_file.site_of(file["url"])
            if status == "ok":
                about.update(await browser_file.read(folder.path / guid, home))
                status = about.pop("status")
            result["file"] = dict(about, status=NO_FILE.get(status, status))
            if catch.came and status != "page":
                result["page"] = "the click also led to another page"
            return result
        finally:
            folder.empty()

    async def _close_tabs(self, tabs):
        for tab in tabs:
            with suppress(Exception):
                await asyncio.wait_for(tab.close(), 5)

    async def _act(self, action, url, name, role, value, near, wait=True):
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
                    self.since = time.monotonic()
                    # A report may take longer to answer than a click may wait for its page.
                    await el.click(**({} if wait else {"no_wait_after": True}))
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
