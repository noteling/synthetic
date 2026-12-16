"""Browser loop for a worker or one-shot MCP server; polling continues between calls."""
import asyncio
import importlib.util
import concurrent.futures
import sys
import threading
from contextlib import contextmanager
from contextvars import ContextVar

from . import browser_driver
from .browser_session import BrowserSessions
from .store import Store


def browser_available():
    """Advertise the optional extra without importing the driver or starting Chromium."""
    return importlib.util.find_spec("playwright") is not None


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
            try:
                if self.run_id is None:
                    from .browser_ipc import Broker
                    broker = Broker(sessions)
                    try:
                        await broker.start()
                        await self._listen(broker)
                    finally:
                        await broker.close()
                else:
                    await self._listen(sessions)
            finally:
                await sessions.shutdown()
        finally:
            store.close()

    async def _listen(self, endpoint):
        self.ready.set_result((asyncio.get_running_loop(), endpoint))
        await self.stop.wait()

    def control(self, method, *args):
        loop, broker = self.ready.result(timeout=10)
        if loop.is_closed() or self.stop.is_set():
            raise RuntimeError("Browser controller stopped.")
        pending = asyncio.run_coroutine_threadsafe(getattr(broker, method)(*args), loop)
        return pending.result(timeout=45)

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
        if self.thread.is_alive() or (self.failed and not self.ready.exception()):
            raise RuntimeError("Browser teardown not confirmed.")


# Local to the synchronous serve thread. Never publish a capability in
# brain arguments, environment, context or prompt.
_worker = ContextVar("browser_worker", default=None)


def supervised(home):
    worker = _worker.get()
    return worker is not None and worker.home == home


@contextmanager
def browser_run(home, run_id):
    if supervised(home):
        with _worker.get().run(run_id):
            yield
    else:
        yield


class BrowserWorker:
    """Own one broker under WorkerLock. Never fall back to a per-run window."""
    def __init__(self, home):
        self.home = home
        self.host = None
        self.teardown_failed = False

    def __enter__(self):
        self.token = _worker.set(self)
        return self

    def __exit__(self, *_):
        _worker.reset(self.token)
        self.close()

    def close(self):
        if self.host:
            self.host.close()
            self.host = None

    @contextmanager
    def run(self, run_id):
        if self.host is None and not browser_available():
            yield
            return
        bound = False
        try:
            try:
                if self.host is None:
                    self.host = BrowserHost(self.home, None)
                self.host.control("bind", run_id)
                bound = True
            except Exception:
                # The brain still runs. Without a rendezvous supervised
                # browser tools report unavailable; never replay a call.
                self.close()
            yield
        finally:
            if bound:
                try:
                    self.host.control("revoke")
                except Exception:
                    # Do not replace the brain result (or exception): failing
                    # a finished turn would replay its already acted-on inputs.
                    try:
                        self.close()
                    except Exception:
                        self.teardown_failed = True
                    try:
                        with Store(self.home) as store:
                            store.audit_note("browser.revoke_failed", run_id,
                                             {"closed": not self.teardown_failed})
                    except Exception:
                        try:
                            print("synthetics: browser revoke failed; audit unavailable", file=sys.stderr)
                        except Exception:
                            pass
            elif self.host:
                self.close()
