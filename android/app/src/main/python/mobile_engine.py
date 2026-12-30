"""Run the shared ASGI application in Android's process without a listening socket."""

import asyncio
import logging
import os
import threading
from concurrent.futures import CancelledError, Future
from pathlib import Path

import httpx


_ready = Future()
_requests = {}
_requests_lock = threading.Lock()
_logger = logging.getLogger(__name__)


async def _serve():
    from app import app

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="https://appassets.androidplatform.net"
    ) as client:
        _ready.set_result((asyncio.get_running_loop(), client))
        await asyncio.Future()


def _run():
    try:
        asyncio.run(_serve())
    except Exception as error:
        _logger.exception("Embedded search engine stopped")
        if not _ready.done():
            _ready.set_exception(error)


def start(data_dir, user_agent):
    directory = Path(data_dir) / "flight-engine"
    directory.mkdir(parents=True, exist_ok=True)
    os.environ["FLIGHT_FINDER_DATA_DIR"] = str(directory)
    os.environ["FLIGHT_FINDER_EMBEDDED"] = "1"
    os.environ["FLIGHT_FINDER_WEBVIEW_UA"] = user_agent
    threading.Thread(target=_run, name="flight-engine", daemon=True).start()


def submit(request_id, path, method, payload, key, receiver):
    loop, client = _ready.result(timeout=11)

    async def dispatch():
        headers = {"Accept": "application/json"}
        if key:
            headers["Idempotency-Key"] = key
        if method == "POST":
            headers["Content-Type"] = "application/json"
        response = await asyncio.wait_for(
            client.request(method, path, headers=headers, content=payload.encode("utf-8")),
            timeout=11,
        )
        return response.status_code, response.text

    def deliver(future):
        with _requests_lock:
            _requests.pop(request_id, None)
        try:
            status, body = future.result()
        except CancelledError:
            return
        except TimeoutError:
            status, body = 0, "Il motore di ricerca impiega troppo tempo a rispondere."
        except Exception:
            _logger.exception("Embedded request failed")
            status, body = 0, "Il motore di ricerca ha riscontrato un errore."
        receiver.deliver(request_id, status, body)

    future = asyncio.run_coroutine_threadsafe(dispatch(), loop)
    with _requests_lock:
        _requests[request_id] = future
    future.add_done_callback(deliver)


def cancel(request_id):
    with _requests_lock:
        future = _requests.get(request_id)
    if future is not None:
        future.cancel()
