"""Single-container supervisor running the WebSocket ingestor, 1 s control loop, and HTTP /status server."""

from __future__ import annotations

import asyncio

import uvicorn

from .accept import poll_contracts
from .api import create_app
from .client import SpaceRaceClient
from .config import load_settings
from .control_loop import ControlLoop, ControlLoopRuntimeState
from .db import GroundStore
from .ingestor import IngestorRuntimeState, StreamIngestor
from .log import log_event
from .market import poll_market
from .orchestrator import configured
from .writer import Writer


async def run_supervisor() -> None:
    settings = load_settings()
    store = GroundStore(database_url=settings.database_url, db_path=settings.db_path)
    client = SpaceRaceClient(
        settings=settings, tick_fn=lambda: int(store.get_cursor()["last_tick"] or 0)
    )

    ingestor_state = IngestorRuntimeState()
    control_state = ControlLoopRuntimeState()

    ingestor = StreamIngestor(
        settings=settings, store=store, client=client, runtime=ingestor_state
    )
    control_loop = ControlLoop(
        settings=settings, store=store, client=client, runtime=control_state
    )
    app = create_app(
        settings=settings,
        store=store,
        ingestor_state=ingestor_state,
        control_state=control_state,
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
    writer = Writer(settings)
    app.state.writer = writer
    control_loop.writer = writer
    client.writer = writer
    worker = None
    tasks = [ingestor_task]
    pollers = []
    if settings.has_spacerace_credentials and settings.internal_api_key:
        pollers.append(lambda: poll_market(store, client))
        pollers.append(
            lambda: poll_contracts(
                store, client, lambda: store.get_cursor().get("company_id") or ""
            )
        )
    try:
        worker = configured(control_loop.missions, settings)
        if worker:
            control_loop.swarm_live = worker.live
            worker.writer = writer
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as exc:
        log_event("swarm", "disabled", level="error", error=type(exc).__name__)

    tasks.append(
        asyncio.create_task(writer.run(control_loop, worker, stop_event, pollers))
    )
    try:
        await http_server.serve()
    finally:
        stop_event.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.aclose()
        store.close()
        log_event("supervisor", "stopped")


def main() -> None:
    asyncio.run(run_supervisor())


if __name__ == "__main__":
    main()
