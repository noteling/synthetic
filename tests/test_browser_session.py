"""BrowserSessions #301: real Store, no network, browser, or human credentials."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from synthetics.browser_session import BrowserSessions
from synthetics.store import Store
from tests.humans_fixture import write_host_humans


class Window:
    def __init__(self):
        self.closed = asyncio.Event()
        self.navigating = asyncio.Event()
        self.release = asyncio.Event()
        self.origin = "https://login.example"
        self.visible = set()
        self.password = False
        self.others = False
        self.reads = 0

    async def goto(self, url):
        self.navigating.set()
        await self.release.wait()

    async def ready(self, origin, name):
        return self.origin == origin and name in self.visible

    def other_tab(self):
        return self.others

    def tab(self):
        return None

    async def lost(self, origins):
        return self.origin in origins and not self.password

    async def read(self):
        self.reads += 1
        return {"text": "private inventory"}

    async def close(self):
        self.closed.set()


class Sessions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "employee"
        self.store = Store(home)
        self.addCleanup(self.store.close)
        self.store.initialize("Test", "engineer")
        write_host_humans(home)
        self.key = b"x" * 64
        self.store.channel_register("telegram", Store.credential_hash(self.key),
                                    ["telegram:"], "fixture", routes=["david"])
        self.feed("stop")
        event = self.feed("Check inventory")
        self.args = dict(key="inventory", event_id=event["id"],
                         url="https://app.example/?secret=sentinel",
                         why="Check inventory", return_origin="https://app.example",
                         ready_name="Inventory")
        self.window = Window()
        self.launches = 0

        async def launch():
            self.launches += 1
            return self.window

        self.controller = BrowserSessions(self.store, launch, interval=.01)
        self.addAsyncCleanup(self.controller.shutdown)

    def feed(self, body, thread="chat", sender="david", auth=True):
        return self.store.feed(sender, body, source="telegram:test", thread=thread,
                               credential=self.key if auth else None)

    def caller(self):
        run = self.store.run_begin()["id"]
        bound = Store(self.store.home, run_id=run)
        self.addCleanup(bound.close)
        return bound

    async def test_worker_reattach_and_processed_idle_stop(self):
        first = self.caller()
        self.window.release.set()
        call = self.controller.worker_call
        with patch.object(first, "message_send", wraps=first.message_send) as send:
            receipt = await call(first, lambda: True, "browser_session_request", self.args)
            send.assert_called_once()
        self.assertEqual(receipt["lifetime"], "worker")
        self.store.run_finish(first.run_id, "waiting")
        await asyncio.sleep(.06)
        self.assertFalse(self.window.closed.is_set())
        args = dict(session=receipt["session"], action="read")
        with self.assertRaisesRegex(ValueError, "inactive"):
            await call(first, lambda: True, "browser_session", dict(args, action="close"))
        second = self.caller()
        with self.assertRaisesRegex(ValueError, "inactive"):
            await call(second, lambda: False, "browser_session", args)
        with self.assertRaisesRegex(ValueError, "inactive"):
            await call(self.store, lambda: True, "browser_session", args)
        self.assertEqual(await call(second, lambda: True, "browser_session_request", self.args), receipt)
        self.assertEqual(self.launches, 1)
        self.window.origin = self.args["return_origin"]
        self.window.visible.add("Inventory")
        self.assertIn("text", await call(second, lambda: True, "browser_session", args))
        self.store.run_finish(second.run_id, "done")
        stop = self.feed("stop")
        run = self.store.run_begin([stop["id"]])
        self.store.run_finish(run["id"], "processed")
        await asyncio.wait_for(self.window.closed.wait(), 2)

    async def test_revoke_during_ready_and_queued_call(self):
        from unittest.mock import AsyncMock
        caller = self.caller()
        valid = True

        async def call(name, args):
            return await self.controller.worker_call(caller, lambda: valid, name, args)

        self.window.release.set()
        receipt = await call("browser_session_request", self.args)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def ready(*args):
            entered.set()
            await release.wait()
            return True

        self.window.ready = ready
        self.window.perform = AsyncMock(return_value={"status": "dispatched"})
        args = dict(session=receipt["session"], action="click", name="Add")
        tasks = [asyncio.create_task(call("browser_session", args)) for _ in range(2)]
        try:
            await asyncio.wait_for(entered.wait(), 2)
            valid = False
        finally:
            release.set()
        for task in tasks:
            with self.assertRaisesRegex(ValueError, "inactive"):
                await asyncio.wait_for(task, 2)
        self.window.perform.assert_not_called()
        self.assertFalse(self.window.closed.is_set())

    async def test_interrupted_worker_write_warns_next_run(self):
        caller = self.caller()
        call = self.controller.worker_call
        self.window.release.set()
        receipt = await call(caller, lambda: True, "browser_session_request", self.args)
        self.window.origin = self.args["return_origin"]
        self.window.visible.add("Inventory")
        entered = asyncio.Event()

        async def perform(*args):
            entered.set()
            await asyncio.Event().wait()

        self.window.perform = perform
        args = dict(session=receipt["session"], action="click", name="Add")
        task = asyncio.create_task(call(caller, lambda: True, "browser_session", args))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        self.store.run_finish(caller.run_id, "interrupted")
        second = self.caller()
        result = await call(second, lambda: True, "browser_session", dict(session=args["session"], action="status"))
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["previous_effect"], "unknown")

    async def test_duplicate_and_login_hold(self):
        self.window.release.set()
        result = await self.controller.request(**self.args)
        self.assertEqual(result, await self.controller.request(**self.args))
        self.assertEqual(self.launches, 1)
        message, = self.store.outbox_list()
        self.assertEqual((message["to"], message["thread"]), ("david", "chat"))
        self.assertEqual(result["message_id"], message["id"])
        self.assertNotIn("sentinel", str((message, result)))
        self.assertIn("stop", message["body"])
        self.assertIn("Write to me here when you're signed in.", message["body"])
        read = lambda: self.controller.action(result["session"], "read")
        self.window.visible.add("Inventory")
        self.assertEqual(await read(), {"status": "waiting"})
        self.window.origin = self.args["return_origin"]
        self.window.visible.clear()
        self.assertEqual(await read(), {"status": "waiting"})
        self.assertEqual(self.window.reads, 0)
        self.window.visible.add("Inventory")
        self.assertEqual((await read())["text"], "private inventory")

    async def test_processed_stop_interrupts_navigation(self):
        task = asyncio.create_task(self.controller.request(**self.args))
        await asyncio.wait_for(self.window.navigating.wait(), 2)
        self.feed("stop", auth=False)
        self.feed("stop", thread="elsewhere")
        self.feed("stop", sender="another")
        self.feed("do not stop")
        await asyncio.sleep(.08)
        self.assertFalse(self.window.closed.is_set())
        stop = self.feed("  STOP ")
        run = self.store.run_begin([stop["id"]])
        self.store.run_finish(run["id"], "processed")
        await asyncio.wait_for(self.window.closed.wait(), 2)
        self.assertEqual((await asyncio.wait_for(task, 2))["status"], "closed")
        self.assertEqual((await self.controller.request(**self.args))["status"], "closed")
        self.assertEqual(self.launches, 1)

    async def test_outbox_error_closes(self):
        self.window.release.set()
        with patch.object(self.store, "message_send", side_effect=ValueError("sentinel")):
            with self.assertRaisesRegex(ValueError, "announcement"):
                await self.controller.request(**self.args)
        self.assertTrue(self.window.closed.is_set())

    async def test_untrusted_event_and_prior_stop(self):
        for event in (self.feed("request", auth=False), self.feed("request", sender="other")):
            with self.assertRaises(ValueError):
                await self.controller.request(**dict(self.args, event_id=event["id"]))
        self.feed("stop")
        self.assertEqual((await asyncio.wait_for(self.controller.request(**self.args), 2))["status"], "closed")
        self.assertEqual(self.launches, 0)

    async def test_shutdown_joins_close_already_started_by_stop(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_close():
            entered.set()
            await release.wait()
            self.window.closed.set()

        self.window.close = slow_close
        self.window.release.set()
        await self.controller.request(**self.args)
        self.feed("stop")
        await asyncio.wait_for(entered.wait(), 2)
        shutdown = asyncio.create_task(self.controller.shutdown())
        try:
            await asyncio.sleep(.05)
            self.assertFalse(shutdown.done())
        finally:
            release.set()
        await asyncio.wait_for(shutdown, 2)
        self.assertTrue(self.window.closed.is_set())

    async def test_manual_close_is_terminal(self):
        self.window.release.set()
        result = await self.controller.request(**self.args)
        self.window.closed.set()
        again = await self.controller.request(**self.args)
        self.assertEqual(again["status"], "closed")
        self.assertEqual((await self.controller.action(result["session"], "read"))["status"], "closed")

    async def test_stop_during_write_never_replays(self):
        self.window.release.set()
        self.window.origin = self.args["return_origin"]
        self.window.visible.add("Inventory")
        session = (await self.controller.request(**self.args))["session"]
        entered = asyncio.Event()
        calls = []

        async def perform(*args, **kwargs):
            calls.append((args, kwargs))
            entered.set()
            await asyncio.Event().wait()

        self.window.perform = perform
        task = asyncio.create_task(self.controller.action(session, "click", name="Add"))
        await asyncio.wait_for(entered.wait(), 2)
        self.feed("stop")
        result = await asyncio.wait_for(task, 2)
        self.assertEqual(result["effect"], "unknown")
        self.assertEqual(result["status"], "closed")
        self.assertEqual((await self.controller.action(session, "click", name="Add"))["status"], "closed")
        self.assertEqual(len(calls), 1)

    async def test_change_landmark_only_after_dispatch(self):
        from unittest.mock import AsyncMock
        self.window.release.set()
        self.window.origin = self.args["return_origin"]
        self.window.visible.add("Inventory")
        session = (await self.controller.request(**self.args))["session"]
        self.window.perform = AsyncMock(side_effect=[{"status": "missing"}, {"status": "dispatched"}])
        call = lambda **kw: self.controller.action(session, "click", name="Cart", **kw)
        with self.assertRaises(ValueError):
            await call(next_origin="https://cart.example")
        destination = dict(next_origin="https://cart.example", next_name="Items")
        self.assertEqual((await call(**destination))["status"], "missing")
        self.assertEqual((await call(**destination))["status"], "dispatched")
        self.window.visible.add("Items")
        read = lambda: self.controller.action(session, "read")
        self.assertEqual(await read(), {"status": "waiting"})
        self.window.origin = destination["next_origin"]
        self.assertIn("text", await read())
        self.assertEqual((await self.controller.request(**self.args))["session"], session)

    async def test_near_reaches_the_page_only_for_a_target(self):
        from unittest.mock import AsyncMock
        self.window.release.set()
        self.window.origin = self.args["return_origin"]
        session = (await self.controller.request(**self.args))["session"]
        self.window.perform = AsyncMock(return_value={"status": "dispatched"})
        self.window.visible.add("Inventory")
        act = lambda action, **kw: self.controller.action(session, action, **kw)
        for action, kw in [("read", {}), ("goto", {"url": "https://app.example"}), ("click", {"name": "Add"})]:
            with self.assertRaisesRegex(ValueError, "near|Unexpected target"):
                await act(action, near=" " if action == "click" else "Cup", **kw)
        self.window.perform.assert_not_called()
        await act("click", name="Add", near="Cup")
        self.window.perform.assert_awaited_with("click", None, "Add", None, None, "Cup")
        await act("click", name="Add")
        self.window.perform.assert_awaited_with("click", None, "Add", None, None)

    async def lost_landmark(self):
        """Signed in, then a click without the new landmark leads to a page that doesn't show the old one."""
        from unittest.mock import AsyncMock
        self.window.release.set()
        self.window.origin = self.args["return_origin"]
        session = (await self.controller.request(**self.args))["session"]
        self.window.perform = AsyncMock(return_value={"status": "dispatched"})
        self.window.visible.add("Inventory")
        act = lambda action, **kw: self.controller.action(session, action, **kw)
        self.assertEqual((await act("click", name="Item"))["status"], "dispatched")
        self.window.visible.clear()
        self.window.perform.reset_mock()
        return act

    async def test_goto_leaves_a_page_without_the_landmark(self):
        act = await self.lost_landmark()
        there = dict(url="https://app.example/list", next_origin="https://app.example", next_name="List")
        # Still loading, perhaps: nothing may cut that off.
        self.assertEqual(await act("goto", **there), {"status": "waiting"})
        with patch("synthetics.browser_session.SETTLE", 0, create=True):
            for action, kw in (("status", {}), ("read", {}), ("click", dict(name="Buy")), ("fill", dict(name="Note", value="x")),
                               ("submit", dict(name="Buy"))):
                self.assertEqual(await act(action, **kw), {"status": "waiting", "landmark": "missing"})
            self.window.perform.assert_not_called()
            self.assertEqual(self.window.reads, 0)
            self.assertEqual((await act("goto", **there))["status"], "dispatched")
        self.window.visible.add("List")
        self.assertIn("text", await act("read"))

    async def test_goto_waits_after_a_write_that_failed(self):
        act = await self.lost_landmark()
        there = dict(url="https://app.example/list", next_origin="https://app.example", next_name="List")
        session = next(iter(self.controller.sessions.values()))
        session.wrote -= 60  # the first click is long over
        self.window.visible.add("Inventory")
        self.window.perform.side_effect = TimeoutError("sentinel")
        self.assertEqual((await act("submit", name="Save"))["effect"], "unknown")
        self.window.perform.side_effect = None
        self.window.perform.reset_mock()
        self.window.visible.clear()  # the page moves on only now
        self.assertEqual(await act("goto", **there), {"status": "waiting"})
        self.window.perform.assert_not_called()
        session.wrote -= 5
        self.assertEqual(await act("goto", **there), {"status": "waiting"})
        session.wrote -= 6  # a refused goto didn't start the wait again
        self.assertEqual((await act("goto", **there))["status"], "dispatched")

    async def test_goto_waits_for_the_human(self):
        act = await self.lost_landmark()
        with patch("synthetics.browser_session.SETTLE", 0, create=True):
            self.window.password = True  # signed out
            self.assertEqual(await act("goto", url="https://app.example/"), {"status": "waiting"})
            self.window.password = False
            self.window.origin = "https://login.example"
            self.assertEqual(await act("goto", url="https://app.example/"), {"status": "waiting"})
        self.window.perform.assert_not_called()

    async def signed_in(self):
        from unittest.mock import AsyncMock
        self.window.release.set()
        self.window.origin = self.args["return_origin"]
        self.window.visible = {"Inventory"}
        self.window.perform = AsyncMock(return_value={"status": "dispatched"})
        session = (await self.controller.request(**self.args))["session"]
        self.assertEqual(await self.controller.action(session, "status"), {"status": "ready"})
        return lambda action, **kw: self.controller.action(session, action, **kw)

    async def test_another_open_tab_is_the_humans_turn(self):
        act = await self.signed_in()
        self.window.others = True
        for action, kw in (("status", {}), ("read", {}), ("goto", dict(url="https://app.example/")), ("click", dict(name="Add")),
                           ("fill", dict(name="Note", value="x")), ("submit", dict(name="Add"))):
            self.assertEqual(await act(action, **kw), {"status": "waiting", "other_tab": "open"})
        self.window.perform.assert_not_called()
        self.assertEqual(self.window.reads, 0)
        self.window.others = False
        self.assertIn("text", await act("read"))
        self.window.others = True
        self.assertEqual((await act("close"))["status"], "closed")

    async def test_stop_with_another_tab_open(self):
        await self.signed_in()
        self.window.others = True
        self.feed("stop")
        await asyncio.wait_for(self.window.closed.wait(), 2)

    async def test_landmark_stays_when_the_click_opened_a_tab(self):
        act = await self.signed_in()
        self.window.perform.return_value = {"status": "dispatched", "new_tab": "closed"}
        help_page = dict(name="Help", next_origin="https://app.example", next_name="Help page")
        self.assertEqual(await act("click", **help_page), {"status": "dispatched", "new_tab": "closed"})
        self.assertEqual(await act("status"), {"status": "ready"})

    async def test_goto_waits_for_the_first_sign_in(self):
        from unittest.mock import AsyncMock
        self.window.release.set()
        self.window.origin = self.args["return_origin"]  # a start page without a password field yet
        self.window.perform = AsyncMock(return_value={"status": "dispatched"})
        session = (await self.controller.request(**self.args))["session"]
        with patch("synthetics.browser_session.SETTLE", 0, create=True):
            self.assertEqual(await self.controller.action(session, "goto", url="https://app.example/"), {"status": "waiting"})
        self.window.perform.assert_not_called()

    async def test_stop_during_launch_waits_for_cleanup(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_launch():
            entered.set()
            await release.wait()
            return self.window

        self.controller.launch = slow_launch
        task = asyncio.create_task(self.controller.request(**self.args))
        await asyncio.wait_for(entered.wait(), 2)
        self.feed("stop")
        try:
            await asyncio.sleep(.06)
            self.assertFalse(task.done())
        finally:
            release.set()
        self.assertEqual((await asyncio.wait_for(task, 2))["status"], "closed")
        self.assertTrue(self.window.closed.is_set())
        self.assertFalse(self.store.outbox_list())

    async def test_driver_failure_private(self):
        async def broken(url):
            raise RuntimeError(url)

        self.window.goto = broken
        with self.assertRaisesRegex(ValueError, "navigation"):
            await self.controller.request(**self.args)
        self.assertTrue(self.window.closed.is_set())

    async def test_action_validation_and_failed_dispatch(self):
        from unittest.mock import AsyncMock
        self.window.release.set()
        self.window.origin = self.args["return_origin"]
        self.window.visible.add("Inventory")
        session = (await self.controller.request(**self.args))["session"]
        self.window.perform = AsyncMock(side_effect=RuntimeError("sentinel"))
        for action, kwargs in [("goto", dict(url="file:///tmp")), ("click", dict(name="")),
                               ("submit", dict(name="Next", value="x")), ("fill", dict(name="Email"))]:
            with self.assertRaises(ValueError):
                await self.controller.action(session, action, **kwargs)
        self.window.perform.assert_not_called()
        result = await self.controller.action(session, "fill", name="Email", value="sentinel")
        self.assertEqual(result["effect"], "unknown")
        self.assertNotIn("sentinel", str(result))


class Transport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "employee"
        store = self.store = Store(self.home)
        self.addCleanup(store.close)
        store.initialize("Test", "engineer")
        write_host_humans(self.home)
        key = b"x" * 64
        store.channel_register("telegram", Store.credential_hash(key),
                               ["telegram:"], "fixture", routes=["david"])
        event = store.feed("david", "check", source="telegram:test", thread="chat", credential=key)
        self.args = dict(key="check", event_id=event["id"], url="https://app.example/?sentinel",
                         why="read inventory", return_origin="https://app.example", ready_name="Inventory")
        self.run_id = store.run_begin()["id"]

    def test_optional_tools(self):
        from synthetics import mcp
        server = mcp.Server(self.store, self.run_id)

        def names():
            return {entry["name"] for entry in server.tools()}

        with patch("importlib.util.find_spec", return_value=None), patch(
                "synthetics.browser_host.BrowserHost") as host:
            without = names()
            self.assertFalse(mcp.BROWSER_TOOLS & without)
            with self.assertRaisesRegex(ValueError, "Unknown tool"):
                server.call("browser_session_request", self.args)
            host.assert_not_called()
        with patch("importlib.util.find_spec", return_value=object()) as find:
            self.assertEqual(names(), without | mcp.BROWSER_TOOLS)
            find.assert_called_with("playwright")
            server.meeting = "meeting"
            self.assertFalse(mcp.BROWSER_TOOLS & names())
            with self.assertRaisesRegex(ValueError, "Unknown tool"):
                server.call("browser_session_request", self.args)

    @patch("importlib.util.find_spec", return_value=object())
    def test_serve_private_receipts_and_eof(self, _find):
        import io
        import json
        from synthetics import mcp
        output = io.StringIO()

        async def launch():
            self.window = Window()
            self.window.release.set()
            self.window.origin = "https://app.example"
            self.window.visible.add("Inventory")
            return self.window

        def request(name, /, **args):
            return json.dumps(dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=args)))

        def result():
            reply = json.loads(output.getvalue().splitlines()[-1])
            self.assertFalse(reply["result"].get("isError"), reply)
            return json.loads(reply["result"]["content"][0]["text"])

        def incoming():
            yield request("browser_session_request", **self.args)
            session = result()["session"]
            yield request("browser_session", session=session, action="read")
            self.assertEqual(result()["text"], "private inventory")
            yield request("browser_session", session=session, action="fill", name="cart", value="sentinel")
            yield request("browser_session", sentinel="invalid")

        with patch("synthetics.browser_driver.launch", launch):
            mcp.serve(self.home, self.run_id, incoming(), output)
        self.assertTrue(self.window.closed.is_set())
        ledger = (self.home / "runs" / (self.run_id + ".mcp.jsonl")).read_bytes()
        self.assertEqual(len(ledger.splitlines()), 4)
        for marker in (b"sentinel", b"private inventory", b"Inventory", b"app.example"):
            self.assertNotIn(marker, ledger)

    @patch("importlib.util.find_spec", return_value=object())
    def test_finished_run_cannot_launch(self, _find):
        from synthetics import mcp
        self.store.run_finish(self.run_id, "done")
        with patch("synthetics.browser_driver.launch") as launch:
            with self.assertRaisesRegex(ValueError, "active run"):
                mcp.Server(self.store, self.run_id).call("browser_session_request", self.args)
            launch.assert_not_called()

    def test_eof_reports_unconfirmed_cleanup(self):
        from synthetics.browser_host import BrowserHost

        async def launch():
            window = Window()
            window.release.set()

            async def close():
                raise RuntimeError("private URL")

            window.close = close
            return window

        with patch("synthetics.browser_driver.launch", launch):
            host = BrowserHost(self.home, self.run_id)
            try:
                host.call("browser_session_request", self.args)
            finally:
                with self.assertRaisesRegex(RuntimeError, "^Browser teardown not confirmed"):
                    host.close()

    def test_run_ends_with_transport_still_open(self):
        import threading
        from synthetics.browser_host import BrowserHost
        closed = threading.Event()

        async def launch():
            window = Window()
            window.release.set()
            original = window.close

            async def close():
                await original()
                closed.set()

            window.close = close
            return window

        with patch("synthetics.browser_driver.launch", launch):
            host = BrowserHost(self.home, self.run_id)
            try:
                result = host.call("browser_session_request", self.args)
                self.assertEqual(result["status"], "waiting")
                self.store.run_finish(self.run_id, "done")
                self.assertTrue(closed.wait(2), "idle window outlived its run")
                check = dict(session=result["session"], action="read")
                self.assertEqual(host.call("browser_session", check)["status"], "closed")
            finally:
                host.close()

    @patch("synthetics.browser_host.browser_available", return_value=True)
    def test_revoke_failure_keeps_completed_turn(self, _):
        import threading
        from synthetics.engine import Engine
        from tests.test_engine import Brain

        self.store.run_finish(self.run_id, "done")
        self.store.feed("david", "check cart")
        stop = threading.Event()
        brain = Brain(lambda context: stop.set())
        with patch("synthetics.browser_host.BrowserHost") as host:
            host.return_value.control.side_effect = [None, TimeoutError("private")]
            Engine(self.home, brain).serve(.01, .01, stop)
            host.return_value.close.assert_called_once_with()
        run = self.store.run_list()[0]
        self.assertEqual(run["summary"], "Work session ended.")
        self.assertEqual(run["status"], "finished")
        self.assertFalse(self.store.event_pending())
        note, = [r for r in self.store.audit_list() if r["action"] == "browser.revoke_failed"]
        self.assertEqual(note["record_id"], run["id"])
        self.assertEqual(note["data"], {"closed": True})

    @patch("synthetics.browser_host.browser_available", return_value=True)
    def test_failed_close_stops_before_next_turn(self, _):
        import threading
        from synthetics.engine import Engine
        from tests.test_engine import Brain

        self.store.run_finish(self.run_id, "done")
        self.store.work_put("check cart")
        stop = threading.Event()
        brain = Brain(lambda context: stop.set() if brain.calls > 1 else None)
        with patch("synthetics.browser_host.BrowserHost") as host:
            host.return_value.control.side_effect = [None, TimeoutError()]
            host.return_value.close.side_effect = RuntimeError("teardown not confirmed")
            with self.assertRaisesRegex(RuntimeError, "teardown not confirmed"):
                Engine(self.home, brain).serve(.01, .01, stop)
        self.assertEqual(brain.calls, 1)
        self.assertEqual(self.store.run_list()[0]["status"], "finished")
        note, = [r for r in self.store.audit_list() if r["action"] == "browser.revoke_failed"]
        self.assertEqual(note["data"], {"closed": False})

    def test_worker_rotation_and_shutdown(self):
        from synthetics.browser_host import BrowserWorker
        from synthetics.browser_ipc import Client

        async def launch():
            self.window = Window()
            self.window.release.set()
            self.window.origin = self.args["return_origin"]
            self.window.visible.add("Inventory")
            return self.window

        with patch("synthetics.browser_driver.launch", launch), patch(
                "synthetics.browser_host.browser_available", return_value=True), BrowserWorker(self.home) as worker:
            with self.assertRaisesRegex(RuntimeError, "brain failed"):
                with worker.run(self.run_id):
                    old = Client(self.home, self.run_id)
                    result = old.call("browser_session_request", self.args)
                    raise RuntimeError("brain failed")
            with self.assertRaises(ValueError):
                Client(self.home, self.run_id)
            self.store.run_finish(self.run_id, "done")
            second = self.store.run_begin()["id"]
            check = dict(session=result["session"], action="read")
            with worker.run(second):
                with self.assertRaises(ValueError):
                    old.call("browser_session", check)
                self.assertEqual(Client(self.home, second).call("browser_session", check)["text"],
                                 "private inventory")
            self.assertFalse(self.window.closed.is_set())
            worker.close()
            self.assertTrue(self.window.closed.is_set())
            self.store.run_finish(second, "done")
            third = self.store.run_begin()["id"]
            with worker.run(third), self.assertRaises(ValueError):
                Client(self.home, third).call("browser_session", check)

    def test_unavailable_worker_keeps_brain_usable(self):
        from synthetics.browser_host import BrowserWorker
        from synthetics.browser_ipc import Client
        with BrowserWorker(self.home) as worker:
            with patch("synthetics.browser_host.browser_available", return_value=False), patch(
                    "synthetics.browser_host.BrowserHost") as host, worker.run(self.run_id):
                host.assert_not_called()
            with patch("synthetics.browser_host.browser_available", return_value=True), patch(
                    "synthetics.browser_ipc.Broker.start", side_effect=OSError), worker.run(self.run_id):
                with self.assertRaises(ValueError):
                    Client(self.home, self.run_id)

    @patch("synthetics.browser_host.browser_available", return_value=True)
    def test_missing_supervisor_never_falls_back(self, _):
        from synthetics import mcp
        with patch("synthetics.browser_host.BrowserHost") as host:
            with self.assertRaisesRegex(ValueError, "worker unavailable"):
                mcp.Server(self.store, self.run_id, supervised=True).call("browser_session_request", self.args)
            host.assert_not_called()

    @patch("synthetics.browser_host.browser_available", return_value=True)
    def test_serve_two_runs(self, _):
        import io
        import json
        import threading
        from synthetics import mcp
        from synthetics.brain import ClaudeBrain
        from synthetics.codexbrain import CodexBrain
        from synthetics.engine import Engine
        from tests.test_engine import Brain

        async def launch():
            self.window = Window()
            self.window.release.set()
            self.window.origin = self.args["return_origin"]
            self.window.visible.add("Inventory")
            return self.window

        stop = threading.Event()
        results = []
        self.store.run_finish(self.run_id, "done")
        self.store.work_put("check cart")
        brains = [ClaudeBrain(self.home), CodexBrain(self.home)]

        def build(brain, run):
            if isinstance(brain, CodexBrain):
                return brain.command(run, instructions_file=self.home / "instructions")
            return brain.command(run)

        def step(context):
            run = context["run"]["id"]
            if results:
                stop.set()
            path = self.home / "runs" / (".browser-" + run)
            secret = json.loads(path.read_text())
            for brain in brains:
                command = str(build(brain, run))
                self.assertIn("--browser-worker", command)
                for key in ("address", "token"):
                    self.assertNotIn(secret[key], command)
            name, args = ("browser_session", dict(session=results[0]["session"], action="read")) if results else (
                "browser_session_request", self.args)
            output = io.StringIO()
            request = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=args))
            mcp.serve(self.home, run, [json.dumps(request)], output, supervised=True)
            results.append(json.loads(json.loads(output.getvalue())["result"]["content"][0]["text"]))
            self.assertFalse(self.window.closed.is_set())

        timer = threading.Timer(6, stop.set)
        timer.start()
        try:
            with patch("synthetics.browser_driver.launch", launch):
                Engine(self.home, Brain(step)).serve(.01, .01, stop)
        finally:
            timer.cancel()
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["lifetime"], "worker")
        self.assertEqual(results[1]["text"], "private inventory")
        self.assertTrue(self.window.closed.is_set())
        self.assertFalse(list((self.home / "runs").glob(".browser-*")))
        for brain in brains:
            self.assertNotIn("--browser-worker", str(build(brain, self.run_id)))
