"""Single-container supervisor running the WebSocket ingestor, 1 s control loop, and HTTP /status server."""

from __future__ import annotations

import asyncio

import uvicorn

from .api import create_app
from .client import SpaceRaceClient
from .config import load_settings
from .control_loop import ControlLoop, ControlLoopRuntimeState
from .db import GroundStore
from .ingestor import IngestorRuntimeState, StreamIngestor
from .log import log_event
from .market_poller import MarketPoller, MarketPollerRuntimeState


async def run_supervisor() -> None:
    settings = load_settings()
    store = GroundStore(database_url=settings.database_url, db_path=settings.db_path)
    client = SpaceRaceClient(settings=settings)

    ingestor_state = IngestorRuntimeState()
    control_state = ControlLoopRuntimeState()

    ingestor = StreamIngestor(settings=settings, store=store, client=client, runtime=ingestor_state)
    control_loop = ControlLoop(settings=settings, store=store, client=client, runtime=control_state)
    market_state = MarketPollerRuntimeState()
    market_poller = MarketPoller(settings=settings, store=store, client=client, runtime=market_state)
    app = create_app(
        settings=settings,
        store=store,
        ingestor_state=ingestor_state,
        control_state=control_state,
        market_state=market_state,
    )

    log_event(
        "supervisor",
        "starting",
        storage_backend=store.backend_name,
        has_credentials=settings.has_spacerace_credentials,
        host=settings.host,
        port=settings.port,
    )

    stop_event = asyncio.Event()
    uvicorn_cfg = uvicorn.Config(
        app=app,
        host=settings.host,
        port=settings.port,
        log_level="warning",
        access_log=False,
    )
    http_server = uvicorn.Server(uvicorn_cfg)

    ingestor_task = asyncio.create_task(ingestor.run_forever(stop_event))
    control_task = asyncio.create_task(control_loop.run_forever(stop_event))
    market_task = asyncio.create_task(market_poller.run_forever(stop_event))

    try:
        await http_server.serve()
    finally:
        stop_event.set()
        ingestor_task.cancel()
        control_task.cancel()
        market_task.cancel()
        await asyncio.gather(ingestor_task, control_task, market_task, return_exceptions=True)
        await client.aclose()
        store.close()
        log_event("supervisor", "stopped")


def main() -> None:
    asyncio.run(run_supervisor())


if __name__ == "__main__":
    main()
