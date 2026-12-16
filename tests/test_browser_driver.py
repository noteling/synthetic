"""No real browser or network. Verify driver seams and the fixed in-page probe."""
import asyncio
import json
import shutil
import subprocess
import unittest
from unittest.mock import AsyncMock, MagicMock

from synthetics.browser_driver import Window, PROBE


class Driver(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.page = MagicMock()
        self.browser = MagicMock()
        self.browser.close = AsyncMock()
        self.driver = MagicMock()
        self.driver.stop = AsyncMock()
        self.window = Window(self.driver, self.browser, self.page)
        self.probe = self.page.get_by_text.return_value
        self.probe.evaluate_all = AsyncMock(return_value={"status": "ready"})

    async def test_redirect_during_read(self):
        self.assertTrue(await self.window.ready("https://a.example", "Cart"))
        self.probe.evaluate_all.return_value = {"status": "waiting"}
        self.assertEqual(await self.window.read(), {"status": "waiting"})
        self.assertEqual(self.probe.evaluate_all.await_count, 2)

    async def test_ambiguous_and_editability(self):
        await self.window.ready("https://a.example", "Cart")
        target = self.page.get_by_role.return_value.filter.return_value
        element = AsyncMock()
        target.element_handles = AsyncMock(return_value=[element, element])
        fill = lambda: self.window.perform("fill", None, "Name", "textbox", "word")
        self.assertEqual((await fill())["status"], "ambiguous")
        target.element_handles.return_value = [element]
        element.evaluate.return_value = False
        self.assertEqual((await fill())["status"], "unavailable")
        element.fill.assert_not_called()
        element.evaluate.return_value = True
        element.is_enabled.return_value = element.is_editable.return_value = True
        self.assertEqual((await fill())["status"], "dispatched")
        element.fill.assert_awaited_once_with("word")
        self.page.get_by_role.assert_called_with("textbox", name="Name", exact=True)

    async def test_cleanup_on_disconnect_error(self):
        self.browser.is_connected.return_value = False
        self.browser.close.side_effect = RuntimeError("gone")
        await asyncio.wait_for(self.window.close(), 2)
        self.driver.stop.assert_awaited_once()
        self.assertTrue(self.window.closed.is_set())

    async def test_never_claim_closed_if_still_connected(self):
        self.browser.is_connected.return_value = True
        self.browser.close.side_effect = RuntimeError("private URL")
        with self.assertRaisesRegex(ValueError, "^Browser teardown not confirmed"):
            await asyncio.wait_for(self.window.close(), 2)
        self.driver.stop.assert_awaited_once()

    @unittest.skipUnless(shutil.which("node"), "optional JS test")
    def test_atomic_probe(self):
        script = """
        const probe = (""" + PROBE + """);
        const location = {origin:"https://wrong.example"};
        let password = false;
        const document = {querySelector:()=>password, body:{innerText:'inventory '.repeat(3000)}};
        const label = {isConnected:true, getClientRects:()=>[1], innerText:'Cart'};
        const button = {...label, localName:'button', getAttribute:()=>null, value:'sentinel'};
        document.querySelectorAll = () => [button];
        const getComputedStyle = ()=>({visibility:'visible'});
        const run = () => probe([label], ['https://a.example','Cart',true]);
        const wrong = run();
        location.origin='https://a.example';
        const ok = run();
        password=true;
        const blocked=run();
        password=false;
        label.innerText='Login';
        console.log(JSON.stringify([wrong,ok,blocked,run()]));
        """
        wrong, ok, blocked, changed = json.loads(subprocess.check_output(["node", "-e", script], timeout=5))
        self.assertEqual([wrong, blocked, changed], [{"status": "waiting"}] * 3)
        self.assertEqual(ok["controls"], [{"kind": "button", "name": "Cart"}])
        self.assertNotIn("sentinel", str(ok))
        self.assertTrue(ok["truncated"])
        self.assertLessEqual(len(ok["text"]), 12000)
