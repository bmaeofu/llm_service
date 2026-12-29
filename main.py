"""Run the internal gateway and LAN administrator in the same process."""

import asyncio
from contextlib import nullcontext
import os
from pathlib import Path
import signal

import uvicorn

from admin import create_admin
from config_store import Store
from service import app


class Listener(uvicorn.Server):
    # One signal handler shuts down both listeners; neither can own it alone.
    def capture_signals(self):
        return nullcontext()


async def serve(state: Path, private: Path):
    store = Store(state, private)
    app.state.store = store
    admin = create_admin(store, os.environ["LLM_ADMIN_PASSWORD"])
    shared = dict(host="0.0.0.0", access_log=False, proxy_headers=False, timeout_graceful_shutdown=15)
    servers = [
        Listener(uvicorn.Config(app, port=8643, **shared)),
        Listener(uvicorn.Config(admin, port=8644, **shared)),
    ]

    def stop(*_):
        for server in servers:
            server.should_exit = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    tasks = [asyncio.create_task(server.serve()) for server in servers]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop()
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    os.umask(0o077)
    asyncio.run(serve(Path("/state"), Path("/private")))
