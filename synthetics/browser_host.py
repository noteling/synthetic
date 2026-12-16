"""One lazy browser loop for a serial MCP server; polling continues between calls."""
import asyncio
import concurrent.futures
import threading

from . import browser_driver
from .browser_session import BrowserSessions
from .store import Store


class BrowserHost:
    def __init__(self, home, run_id):
        self.home = home
        self.run_id = run_id
        self.failed = False
        self.ready = concurrent.futures.Future()
        self.thread = threading.Thread(target=self._run, name="browser-host", daemon=True)
        self.thread.start()

    def _run(self):
        try:
            asyncio.run(self._serve())
        except Exception:
            self.failed = True
            if not self.ready.done():
                self.ready.set_exception(ValueError("Browser controller unavailable."))

    async def _serve(self):
        store = Store(self.home, run_id=self.run_id)
        try:
            sessions = BrowserSessions(store, browser_driver.launch)
            self.stop = asyncio.Event()
            self.ready.set_result((asyncio.get_running_loop(), sessions))
            try:
                await self.stop.wait()
            finally:
                await sessions.shutdown()
        finally:
            store.close()

    def call(self, name, args):
        try:
            loop, sessions = self.ready.result(timeout=10)
            method = sessions.request if name == "browser_session_request" else sessions.action
            pending = asyncio.run_coroutine_threadsafe(method(**args), loop)
            try:
                return pending.result(timeout=90)
            except concurrent.futures.TimeoutError:
                pending.cancel()
                raise
        except ValueError:
            raise
        except Exception:
            raise ValueError("Browser operation interrupted; effect unknown. Do not retry.") from None

    def close(self):
        def signal(ready):
            if not ready.exception():
                loop, _ = ready.result()
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self.stop.set)
        self.ready.add_done_callback(signal)
        self.thread.join(timeout=45)
        if self.thread.is_alive() or self.failed:
            raise RuntimeError("Browser teardown not confirmed.")
