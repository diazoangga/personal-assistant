"""In-process background worker pool + scheduler.

Generalizes the single-purpose daemon into a set of named, scheduled workers. Each
run is a first-class job on the EventHub (so it shows in the dashboard's live
activity), wrapped in a 'worker' trace span, and recorded in worker_runs — so
nothing runs "dark". Chosen over Celery/Redis because this is a single-user local
backend (see redesign plan §9.5).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from ..adapters.api import events
from ..observability.tracer import TraceContext, set_trace_context, trace_step

logger = logging.getLogger(__name__)


@dataclass
class WorkerSpec:
    """A registered worker: a coroutine factory and how often to run it."""

    fn: Callable[[], Awaitable[str]]  # returns a short summary string
    interval_seconds: float


class WorkerManager:
    """Registers, schedules, and runs background workers."""

    def __init__(self, store: Any, hub: Any, workers: dict[str, WorkerSpec], tick_seconds: float = 30.0):
        self.store = store
        self.hub = hub
        self.workers = workers
        self.tick_seconds = tick_seconds
        self.running = False
        # Stagger first runs slightly rather than firing everything at boot.
        self._last_run: dict[str, float] = {name: time.monotonic() for name in workers}

    async def run_worker(self, name: str) -> str:
        """Run one worker now as a tracked job. Returns the job_id."""
        if name not in self.workers:
            raise KeyError(f"unknown worker: {name}")
        spec = self.workers[name]
        rec = self.hub.create(f"worker:{name}")
        job_id = rec.job_id

        # Bind trace context so the worker's spans stream + persist like any job.
        set_trace_context(TraceContext(job_id=job_id, session_id=None, hub=self.hub, store=self.store))
        await self.hub.emit(job_id, events.started(job_id, f"worker:{name}"))
        run_id = await self.store.start_worker_run(name, job_id=job_id)

        try:
            async with trace_step("worker", name):
                detail = await spec.fn()
            detail = detail or f"{name} complete"
            await self.store.finish_worker_run(run_id, "ok", detail)
            await self.hub.emit(job_id, events.message(job_id, detail))
            await self.hub.emit(job_id, events.result(job_id, True, {"detail": detail}))
        except Exception as exc:  # a worker failure must not kill the loop
            logger.warning("worker %s failed: %s", name, exc, exc_info=True)
            await self.store.finish_worker_run(run_id, "error", str(exc))
            await self.hub.emit(job_id, events.error(job_id, str(exc)))
            await self.hub.emit(job_id, events.result(job_id, False, {"error": str(exc)}))
        finally:
            await self.hub.finish(job_id)
        return job_id

    async def run(self) -> None:
        """Scheduler loop: fire each worker when its interval elapses."""
        self.running = True
        logger.info("WorkerManager started with workers: %s", ", ".join(self.workers))
        while self.running:
            now = time.monotonic()
            for name, spec in self.workers.items():
                if now - self._last_run.get(name, 0) >= spec.interval_seconds:
                    self._last_run[name] = now
                    try:
                        await self.run_worker(name)
                    except Exception:
                        logger.warning("scheduled worker %s errored", name, exc_info=True)
            await asyncio.sleep(self.tick_seconds)
