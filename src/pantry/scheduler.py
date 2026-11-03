from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, TypeVar

T = TypeVar("T")

from pantry.telemetry import AdmissionGateTracker, TokenMetricsTracker


@dataclass
class _Waiter:
    priority: str
    enqueued_at: float
    event: asyncio.Event
    modality: str
    job_id: str
    model: str
    description: str
    cancelled: bool = False


@dataclass
class Scheduler:
    """Per-modality serialization with interactive-over-batch preference.

    Waiters are ordered so ``interactive`` jobs acquire the modality slot before
    ``batch`` jobs that arrived earlier. Running work is not preempted mid-flight;
    batch simply yields the next slot to interactive waiters.
    """

    _locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    _conds: dict[str, asyncio.Condition] = field(default_factory=dict)
    _waiters: dict[str, list[_Waiter]] = field(default_factory=dict)
    _busy: dict[str, bool] = field(default_factory=dict)
    _active_jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    _queued_jobs: list[dict[str, Any]] = field(default_factory=list)
    active_requests: int = 0
    queued_requests: int = 0
    max_concurrency: int = field(
        default_factory=lambda: int(os.environ.get("PANTRY_MAX_CONCURRENCY", "4"))
    )

    def _get_lock(self, modality: str = "text") -> asyncio.Lock:
        key = (modality or "text").lower().strip()
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    def _get_cond(self, modality: str) -> asyncio.Condition:
        key = (modality or "text").lower().strip()
        if key not in self._conds:
            self._conds[key] = asyncio.Condition()
        return self._conds[key]

    def _normalize_priority(self, priority: str) -> str:
        p = (priority or "interactive").lower().strip()
        return p if p in {"interactive", "batch"} else "interactive"

    def _waiter_sort_key(self, w: _Waiter) -> tuple[int, float]:
        # interactive first, then FIFO within priority class
        rank = 0 if w.priority == "interactive" else 1
        return (rank, w.enqueued_at)

    def get_queue_stats(self) -> dict[str, Any]:
        now = time.time()
        return {
            "active": self.active_requests,
            "queued": self.queued_requests,
            "max_concurrency": self.max_concurrency,
            "active_jobs": [
                {
                    "job_id": j["job_id"],
                    "modality": j.get("modality", "text"),
                    "priority": j.get("priority", "interactive"),
                    "model": j.get("model", ""),
                    "description": j.get("description", ""),
                    "elapsed_seconds": round(now - j.get("started_at", now), 1),
                }
                for j in self._active_jobs.values()
            ],
            "queued_jobs": [
                {
                    "job_id": j["job_id"],
                    "modality": j.get("modality", "text"),
                    "priority": j.get("priority", "interactive"),
                    "model": j.get("model", ""),
                    "description": j.get("description", ""),
                    "wait_seconds": round(now - j.get("queued_at", now), 1),
                }
                for j in self._queued_jobs
            ],
        }

    def _enqueue_waiter(
        self,
        *,
        priority: str,
        modality: str,
        model: str,
        description: str,
    ) -> tuple[_Waiter, dict[str, Any]]:
        p = self._normalize_priority(priority)
        mod = (modality or "text").lower().strip()
        job_id = f"job-{uuid.uuid4().hex[:6]}"
        t_queued = time.time()
        job_info = {
            "job_id": job_id,
            "modality": mod,
            "priority": p,
            "model": model,
            "description": description,
            "queued_at": t_queued,
        }
        self._queued_jobs.append(job_info)
        self.queued_requests += 1

        if self.queued_requests > self.max_concurrency:
            AdmissionGateTracker.get().record_trip(
                f"Queue depth ({self.queued_requests}) exceeded max concurrency ({self.max_concurrency})",
                queue_size=self.queued_requests,
            )

        waiter = _Waiter(
            priority=p,
            enqueued_at=t_queued,
            event=asyncio.Event(),
            modality=mod,
            job_id=job_id,
            model=model,
            description=description,
        )
        waiters = self._waiters.setdefault(mod, [])
        waiters.append(waiter)
        waiters.sort(key=self._waiter_sort_key)
        return waiter, job_info

    def _drop_queued(self, job_info: dict[str, Any]) -> None:
        if job_info in self._queued_jobs:
            self._queued_jobs.remove(job_info)
        self.queued_requests = max(0, self.queued_requests - 1)

    def _activate(self, job_info: dict[str, Any], t_queued: float) -> float:
        self._drop_queued(job_info)
        t_started = time.time()
        queue_wait_ms = max(0.1, round((t_started - t_queued) * 1000.0, 2))
        job_info["started_at"] = t_started
        job_info["queue_wait_ms"] = queue_wait_ms
        self._active_jobs[job_info["job_id"]] = job_info
        self.active_requests += 1
        return queue_wait_ms

    def _finish(
        self,
        *,
        job_id: str,
        model: str,
        t_queued: float,
        t_started: float,
        queue_wait_ms: float,
    ) -> None:
        t_finished = time.time()
        exec_ms = max(0.1, round((t_finished - t_started) * 1000.0, 2))
        total_ms = max(0.1, round((t_finished - t_queued) * 1000.0, 2))
        TokenMetricsTracker.get().record_latency(
            queue_wait_ms=queue_wait_ms,
            execution_ms=exec_ms,
            total_ms=total_ms,
            model=model,
        )
        gate = AdmissionGateTracker.get()
        if gate.is_tripped and self.queued_requests == 0:
            gate.record_recovery()
        self._active_jobs.pop(job_id, None)
        self.active_requests = max(0, self.active_requests - 1)

    async def _acquire(self, waiter: _Waiter, job_info: dict[str, Any]) -> float:
        mod = waiter.modality
        cond = self._get_cond(mod)
        async with cond:
            self._maybe_grant_locked(mod)
            while not waiter.event.is_set() and not waiter.cancelled:
                await cond.wait()

        if waiter.cancelled:
            self._drop_queued(job_info)
            raise asyncio.CancelledError()

        return self._activate(job_info, waiter.enqueued_at)

    async def _release(self, modality: str) -> None:
        cond = self._get_cond(modality)
        async with cond:
            self._busy[modality] = False
            self._maybe_grant_locked(modality)
            cond.notify_all()

    def _maybe_grant_locked(self, modality: str) -> None:
        """Grant the modality slot to the highest-priority waiting job (caller holds cond)."""
        if self._busy.get(modality):
            return
        waiters = self._waiters.get(modality) or []
        waiters.sort(key=self._waiter_sort_key)
        while waiters:
            nxt = waiters[0]
            if nxt.cancelled:
                waiters.pop(0)
                continue
            waiters.pop(0)
            self._busy[modality] = True
            nxt.event.set()
            return

    async def run(
        self,
        priority: str,
        fn: Callable[[], Awaitable[T]],
        modality: str = "text",
        model: str = "",
        description: str = "",
    ) -> T:
        waiter, job_info = self._enqueue_waiter(
            priority=priority,
            modality=modality,
            model=model,
            description=description,
        )
        granted = False
        queue_wait_ms = 0.0
        t_started = 0.0
        try:
            queue_wait_ms = await self._acquire(waiter, job_info)
            granted = True
            t_started = float(job_info["started_at"])
            return await fn()
        finally:
            if granted:
                self._finish(
                    job_id=job_info["job_id"],
                    model=model,
                    t_queued=waiter.enqueued_at,
                    t_started=t_started,
                    queue_wait_ms=queue_wait_ms,
                )
                await self._release(waiter.modality)
            elif job_info in self._queued_jobs:
                self._drop_queued(job_info)
                # Cancelled before grant: remove from waiters list
                waiters = self._waiters.get(waiter.modality) or []
                if waiter in waiters:
                    waiters.remove(waiter)

    @asynccontextmanager
    async def hold(
        self,
        priority: str = "interactive",
        modality: str = "text",
        model: str = "",
        description: str = "",
    ) -> AsyncIterator[str]:
        """Hold the single-flight slot for a streaming response in the given modality."""
        waiter, job_info = self._enqueue_waiter(
            priority=priority,
            modality=modality,
            model=model,
            description=description,
        )
        granted = False
        queue_wait_ms = 0.0
        t_started = 0.0
        try:
            queue_wait_ms = await self._acquire(waiter, job_info)
            granted = True
            t_started = float(job_info["started_at"])
            yield job_info["job_id"]
        finally:
            if granted:
                self._finish(
                    job_id=job_info["job_id"],
                    model=model,
                    t_queued=waiter.enqueued_at,
                    t_started=t_started,
                    queue_wait_ms=queue_wait_ms,
                )
                await self._release(waiter.modality)
            elif job_info in self._queued_jobs:
                self._drop_queued(job_info)
                waiters = self._waiters.get(waiter.modality) or []
                if waiter in waiters:
                    waiters.remove(waiter)
