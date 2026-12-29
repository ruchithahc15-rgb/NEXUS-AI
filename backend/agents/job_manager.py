"""Bounded background execution for long-running orchestrator requests."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any

from backend.agents.agent_orchestrator import (
    AgentRunResult,
    ConversationMemory,
    run_agent_orchestrator,
    validate_question,
)
from backend.cache import TTLCache
from backend.observability import emit, fingerprint, new_trace_id
from backend.settings import runtime_settings


@dataclass(frozen=True)
class JobStatus:
    job_id: str
    status: str
    question_id: str
    result: dict[str, Any] | None = None
    error_category: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "question_id": self.question_id,
            "result": self.result,
            "error_category": self.error_category,
        }


class AgentJobManager:
    """Owns tasks, bounds concurrency and expires completed job records."""

    def __init__(self, *, max_concurrency: int | None = None) -> None:
        limit = max_concurrency or runtime_settings.NEXUS_AGENT_MAX_CONCURRENCY
        if limit < 1:
            raise ValueError("max_concurrency must be positive")
        self._semaphore = asyncio.Semaphore(limit)
        self._jobs = TTLCache[JobStatus](
            ttl_seconds=runtime_settings.NEXUS_JOB_CACHE_TTL_SECONDS,
            max_entries=runtime_settings.NEXUS_JOB_CACHE_MAX_ENTRIES,
        )
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    async def submit(self, question: str, memory: ConversationMemory | None = None) -> str:
        error = validate_question(question)
        if error:
            raise ValueError(error)
        if self._closed:
            raise RuntimeError("Agent job manager is shut down")
        job_id = uuid.uuid4().hex
        self._jobs.set(job_id, JobStatus(job_id, "queued", fingerprint(question)))
        task = asyncio.create_task(self._run(job_id, question, memory), name=f"nexus-agent-{job_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job_id

    def get(self, job_id: str) -> JobStatus | None:
        return self._jobs.get(job_id)

    async def cancel(self, job_id: str) -> bool:
        for task in tuple(self._tasks):
            if task.get_name() == f"nexus-agent-{job_id}":
                task.cancel()
                return True
        return False

    async def _run(self, job_id: str, question: str, memory: ConversationMemory | None) -> None:
        trace_id = new_trace_id()
        self._jobs.set(job_id, JobStatus(job_id, "running", fingerprint(question)))
        emit("agent.job.started", trace_id=trace_id, job_id=job_id, question_id=fingerprint(question))
        try:
            async with self._semaphore:
                result = await run_agent_orchestrator(question, memory)
            status = result.status
            self._jobs.set(job_id, JobStatus(job_id, status, fingerprint(question), result.as_dict()))
            emit("agent.job.completed", trace_id=trace_id, job_id=job_id, status=status)
        except asyncio.CancelledError:
            self._jobs.set(job_id, JobStatus(job_id, "cancelled", fingerprint(question)))
            emit("agent.job.cancelled", trace_id=trace_id, job_id=job_id)
            raise
        except Exception as error:
            self._jobs.set(job_id, JobStatus(job_id, "failed", fingerprint(question), error_category=type(error).__name__))
            emit("agent.job.failed", trace_id=trace_id, job_id=job_id, error=type(error).__name__)

    async def shutdown(self) -> None:
        self._closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._jobs.clear()

