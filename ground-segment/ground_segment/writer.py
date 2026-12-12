"""One active scheduler per database. The dedicated PG session owns the lock."""

import asyncio
import os
import socket
from pathlib import Path

import psycopg

from .log import log_event


class Writer:
    def __init__(self, settings):
        self.settings = settings
        self.handle = None
        self.id = f"{os.getenv('CONTAINER_APP_REVISION', 'local')}/{socket.gethostname()}/{os.getpid()}"

    def acquire(self):
        if self.handle is not None:
            return self.valid()
        if self.settings.is_postgres:
            conn = psycopg.connect(
                self.settings.database_url, autocommit=True, connect_timeout=4
            )
            try:
                if conn.execute(
                    "SELECT pg_try_advisory_lock(hashtext('buttons-action-writer'))"
                ).fetchone()[0]:
                    self.handle = conn
                    return True
            finally:
                if self.handle is None:
                    conn.close()
            return False
        import fcntl

        file = Path(str(Path(self.settings.db_path).resolve()) + ".writer").open("a")  # noqa: SIM115 - held until close()
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            file.close()
            return False
        self.handle = file
        return True

    def valid(self):
        if not self.handle or self.handle.closed:
            return False
        if self.settings.is_postgres:
            try:
                return self.handle.execute("SELECT 1").fetchone() == (1,)
            except psycopg.Error:
                return False
        return True

    def close(self):
        if self.handle:
            self.handle.close()
            self.handle = None

    def status(self):
        return {"holder": self.valid(), "writer_id": self.id}

    async def run(self, control, worker, stop, pollers=()):
        while not stop.is_set():
            tasks = []
            try:
                if self.acquire():
                    tasks.append(asyncio.create_task(control.run_forever(stop)))
                    for poll in pollers:
                        tasks.append(asyncio.create_task(poll()))
                    if worker:
                        tasks.append(asyncio.create_task(worker.run()))
                    while (
                        not stop.is_set()
                        and self.valid()
                        and not any(t.done() for t in tasks)
                    ):
                        await asyncio.sleep(1)
            except (psycopg.Error, OSError) as exc:
                log_event(
                    "writer", "unavailable", level="error", error=type(exc).__name__
                )
            finally:
                for task in tasks:
                    task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                self.close()
                for result in results:
                    if isinstance(result, Exception):
                        log_event(
                            "writer",
                            "task_failed",
                            level="error",
                            error=type(result).__name__,
                        )
            await asyncio.sleep(5)
