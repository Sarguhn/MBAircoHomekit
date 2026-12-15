"""Entry point: ``python -m airco.main``.

Runs the manager (module connections + polling), the HomeKit bridge and the
web UI on a single asyncio loop / single process, so there is exactly one
owner of each aircon module's connection and write lock.
"""

from __future__ import annotations

import asyncio
import logging

import uvicorn

from .config import DATA_DIR, load_config
from .discovery import KnownModules, PassiveWatcher
from .history import HistoryStore
from .homekit import HomeKitBridge
from .manager import AircoManager
from .web import create_app

LOGGER = logging.getLogger(__name__)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    config = load_config()
    if not config.units:
        LOGGER.warning("no units configured yet — open the web UI to scan for and add devices")

    known = KnownModules()
    watcher = PassiveWatcher(known)
    manager = AircoManager(config, history=HistoryStore(DATA_DIR / "history.db"))
    homekit = HomeKitBridge(config, manager)
    app = create_app(manager, homekit, known=known)

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=config.web_host,
            port=config.web_port,
            log_level="info",
            access_log=False,
            lifespan="off",
        )
    )

    async def run() -> None:
        loop = asyncio.get_running_loop()
        await manager.start(loop)
        homekit.build(loop)
        await watcher.start()
        try:
            await homekit.start()
            LOGGER.info(
                "web UI on http://%s:%d — HomeKit pin %s, paired=%s",
                config.web_host,
                config.web_port,
                homekit.pin,
                homekit.paired,
            )
            await server.serve()
        finally:
            await watcher.stop()
            await homekit.stop()
            await manager.stop()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()