"""assistant-worker process: python -m app.worker. Only the entry point lives
here, so the Worker module is imported once (by bootstrap), never run twice."""

import asyncio
import logging
import signal

from ..bootstrap import WorkerContainer
from ..config import get_settings

log = logging.getLogger("app.worker")


async def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    container = await WorkerContainer.open(get_settings())
    log.info("worker %s consuming", container.worker.worker_id)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await container.close()


if __name__ == "__main__":
    asyncio.run(_main())
