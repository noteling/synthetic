"""`near` in a real page: headless Chromium, fixed HTML, no network. Skipped without the browser extra."""
import contextlib
import unittest
from unittest.mock import AsyncMock, MagicMock

from synthetics.browser_driver import Window

SITE = "https://shop.example"
ADD = "<button onclick=\"document.title+='[' + this.id + ']'\" id=%s>Add</button>"


def card(name, button=None, kind="card", tag="div"):
    return "<%s class='%s'><div class=text><a href='#'><div class=name>%s</div></a><div class=about>Nice</div></div>" \
           "<div class=bar><div class=price>$5</div>%s</div></%s>" % (
               tag, kind, name, ADD % button if button else "Sold out", tag)


def page(*parts):
    return "<h1>Products</h1><div class=list>%s</div><footer>End</footer>" % "".join(parts)


def rows(*cells):
    return page("<table>%s</table>" % "".join("<tr>%s</tr>" % "".join("<td>%s</td>" % c for c in r) for r in cells))


def parts(first, second):
    """Two sections, each with a sold out item and another that has the only button."""
    return page(*("<section class=part>%s%s</section>" % (first % "A", second % ("B", ADD % "b"))
                  if i == 0 else "<section class=part><i>C</i>%s</section>" % (ADD % "c") for i in (0, 1)))


# name: (page, near, expected status, clicked button)
CASES = {
    "cards": (page(card("A", "a"), card("B", "b"), card("C", "c")), "B", "dispatched", "b"),
    "first card": (page(card("A", "a"), card("B", "b")), "A", "dispatched", "a"),
    "card without the button, several others": (
        page(card("A"), card("B", "b"), card("C", "c")), "A", "missing", None),
    "card without the button, one other": (page(card("A"), card("B", "b")), "A", "missing", None),
    "sold out card with an extra class": (
        page(card("A", kind="card gone"), card("B", "b")), "A", "missing", None),
    "sold out card with another class": (
        page(card("A", kind="gone"), card("B", "b"), card("C", "c")), "A", "missing", None),
    "sections that each have one button": (
        page(*("<section class=part>%s%s</section>" % (card(x), card(y, y.lower()))
               for x, y in ("AB", "CD"))), "A", "missing", None),
    "items alike, names not": (
        parts("<div class=card><h3>%s</h3></div>", "<div class=card><h4>%s</h4>%s</div>"), "A", "missing", None),
    "list items, nothing else alike": (
        parts("<ul><li class=gone><h3>%s</h3></li>", "<li class=card><h4>%s</h4>%s</li></ul>"), "A", "missing", None),
    "sold out name with an extra class": (
        parts("<div class=gone><p class='name old'>%s</p></div>", "<div class=card><p class=name>%s</p>%s</div>"),
        "A", "missing", None),
    "sold out card and name with classes of their own": (
        parts("<div class='card card--out'><h3 class='name name--out'>%s</h3></div>",
              "<div class='card card--new'><h3 class='name name--new'>%s</h3>%s</div>"), "A", "missing", None),
    "sold out card and name styled with utility classes": (
        parts("<div class='p-4 opacity-50'><p class='font-bold text-gray-400'>%s</p></div>",
              "<div class='p-4 shadow'><p class='font-bold text-black'>%s</p>%s</div>"), "A", "missing", None),
    "sold out name struck through": (
        parts("<div class='card card--out'><h3><s>%s</s></h3></div>",
              "<div class='card card--new'><h3>%s</h3>%s</div>"), "A", "missing", None),
    "sold out name with classes, the other without": (
        parts("<div class=gone><h3 class=old>%s</h3></div>", "<div class=card><h3>%s</h3>%s</div>"),
        "A", "missing", None),
    "flat part beside a plain element": (
        page("<div class=main><h2>A</h2>Sold out<p>B</p>%s</div><div>Delivery</div>" % (ADD % "b")),
        "A", "missing", None),
    "flat part beside one that shares a layout class": (
        page("<div class='col main'><h2>A</h2>Sold out<p>B</p>%s</div><div class='col side'>Help</div>" % (ADD % "b")),
        "A", "missing", None),
    "name in a tag with a colon": (
        page("<ul><li><o:p>A</o:p>%s</li><li><b>B</b>%s</li></ul>" % (ADD % "a", ADD % "b")), "A", "dispatched", "a"),
    "flat list without items": (
        page("<h3>A</h3><p>Sold out</p><h3>B</h3>", ADD % "b", "<h3>C</h3>", ADD % "c"), "A", "missing", None),
    "flat list, its own button": (
        page("<h3>A</h3>", ADD % "a", "<h3>B</h3>", ADD % "b"), "A", "missing", None),
    "flat names inside list items": (
        page("<ul><li><b>A</b> Sold out <b>B</b>%s</li><li><b>C</b>%s</li></ul>" % (ADD % "b", ADD % "c")),
        "A", "missing", None),
    "offer beside a sold out product": (
        "<h1>Products</h1><div class=main><h2>A</h2>Sold out<aside><p>B</p>%s</aside></div>" % (ADD % "b"),
        "A", "missing", None),
    "list items": (
        page("<ul><li><b>A</b>%s</li><li><b>B</b>%s</li></ul>" % (ADD % "a", ADD % "b")), "B", "dispatched", "b"),
    "list item without the button": (
        page("<ul><li><b>A</b></li><li><b>B</b>%s</li></ul>" % (ADD % "b")), "A", "missing", None),
    "table rows": (rows(("A", "$5", ADD % "a"), ("B", "$6", ADD % "b")), "B", "dispatched", "b"),
    "table row without the button": (rows(("A", "$5", "Sold out"), ("B", "$6", ADD % "b")), "A", "missing", None),
    "table as layout": (rows(("<p>A</p>Sold out", "<p>B</p>" + ADD % "b")), "A", "missing", None),
    "two names in one cell": (rows(("<p>A</p><p>B</p>", ADD % "b"), ("<p>C</p>", ADD % "c")), "A", "missing", None),
    "name spanning rows": (
        page("<table><tr><td rowspan=2>A</td><td>S</td><td>%s</td></tr><tr><td>M</td><td>%s</td></tr></table>"
             % (ADD % "s", ADD % "m")), "A", "missing", None),
    "two fitting buttons": (
        page("<ul><li><b>A</b>%s%s</li><li><b>B</b>%s</li></ul>" % (ADD % "a", ADD % "a2", ADD % "b")),
        "A", "ambiguous", None),
    "same name twice": (page(card("A", "a"), card("A", "a2")), "A", "ambiguous", None),
    "text not on the page": (page(card("A", "a"), card("B", "b")), "Z", "missing", None),
    "part of the text": (page(card("Bag large", "a"), card("Cup", "b")), "Bag", "missing", None),
    "part of a cell's text": (rows(("Bag large", ADD % "a"), ("Cup", ADD % "b")), "Bag", "missing", None),
    "hidden text": (
        page("<ul><li><b>A</b>%s</li><li><i style='display:none'>X</i><b>B</b>%s</li></ul>" % (ADD % "a", ADD % "b")),
        "X", "missing", None),
    "the button's own text": (page(card("A", "a"), card("B", "b")), "Add", "missing", None),
    "text inside the button": (
        page(*("<div class=card><b>%s</b><button aria-label=Add><i>Plus</i></button></div>" % x for x in "AB")),
        "Plus", "missing", None),
    "heading of the page": (page(card("A", "a"), card("B", "b")), "Products", "missing", None),
    "one button on the page, other item": (page(card("A"), card("B", "b")), "B", "dispatched", "b"),
}


class Arguments(unittest.IsolatedAsyncioTestCase):
    async def test_old_calls_never_look_for_an_item(self):
        pg, browser = MagicMock(), MagicMock()
        window = Window(MagicMock(), browser, pg)
        pg.evaluate = AsyncMock()
        pg.get_by_text.return_value.evaluate_all = AsyncMock(return_value={"status": "ready"})
        await window.ready(SITE, "Products")
        element = AsyncMock()
        pg.get_by_role.return_value.filter.return_value.element_handles = AsyncMock(return_value=[element, element])
        self.assertEqual(await window.perform("click", None, "Add", "button", None), {"status": "ambiguous"})
        pg.evaluate.assert_not_called()
        element.click.assert_not_called()

    async def test_item_changed_just_before_the_click(self):
        pg = MagicMock()
        window = Window(MagicMock(), MagicMock(), pg)
        pg.get_by_text.return_value.evaluate_all = AsyncMock(return_value={"status": "ready"})
        await window.ready(SITE, "Products")
        element, other = AsyncMock(), AsyncMock()
        pg.get_by_role.return_value.filter.return_value.element_handles = AsyncMock(return_value=[element, other])
        pg.evaluate = AsyncMock(side_effect=[[1], [0]])
        result = await window.perform("click", None, "Add", "button", None, "B")
        self.assertEqual(result, {"status": "unavailable"})
        element.click.assert_not_called()
        other.click.assert_not_called()


class Near(unittest.IsolatedAsyncioTestCase):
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
        self.html = ""
        await self.page.route("**/*", lambda route: route.fulfill(
            body="<!doctype html><body>" + self.html, content_type="text/html"))
        self.window = Window(self.driver, self.browser, self.page)

    async def asyncTearDown(self):
        with contextlib.suppress(Exception):
            await self.window.close()

    async def show(self, html):
        self.html = html
        await self.window.goto(SITE)
        self.assertTrue(await self.window.ready(SITE, "Products"))

    async def test_which_button(self):
        for case, (html, near, status, clicked) in CASES.items():
            with self.subTest(case):
                await self.show(html)
                result = await self.window.perform("click", None, "Add", "button", None, near)
                self.assertEqual((result["status"], await self.page.title()),
                                 (status, "[%s]" % clicked if clicked else ""))

    async def test_fill_and_submit(self):
        form = "<li><b>%s</b><form onsubmit=\"document.title+='%s:'+this.n.value;return false\">" \
               "<input name=n aria-label=Count><button>Save</button></form></li>"
        await self.show(page("<ul>", form % ("A", "a"), form % ("B", "b"), "</ul>"))
        self.assertEqual((await self.window.perform("fill", None, "Count", None, "7"))["status"], "ambiguous")
        self.assertEqual((await self.window.perform("fill", None, "Count", None, "7", "B"))["status"], "dispatched")
        self.assertEqual((await self.window.perform("submit", None, "Save", None, None, "B"))["status"], "dispatched")
        self.assertEqual(await self.page.title(), "b:7")

    async def test_without_near(self):
        await self.show(page(card("A", "a"), card("B", "b")))
        self.assertEqual((await self.window.perform("click", None, "Add", "button", None))["status"], "ambiguous")
        await self.show(page(card("A"), card("B", "b")))
        self.assertEqual((await self.window.perform("click", None, "Add", "button", None))["status"], "dispatched")
        self.assertEqual(await self.page.title(), "[b]")


if __name__ == "__main__":
    unittest.main()
