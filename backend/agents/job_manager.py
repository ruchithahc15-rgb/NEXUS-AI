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
from backend.auth.models import AuthenticatedUser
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
    owner_user_id: int | None = None
    owner_role: str | None = None
    owner_customer_id: int | None = None

    def as_dict(self) -> dict[str, Any]:
        # Intentionally exclude internal owner metadata from API responses.
        return {
            "job_id": self.job_id,
            "status": self.status,
            "question_id": self.question_id,
            "result": self.result,
            "error_category": self.error_category,
        }


def _can_access_job(job: JobStatus, requester: AuthenticatedUser | None) -> bool:
    if requester is None:
        return True
    if requester.role == "ADMIN":
        return True
    if requester.role == "CUSTOMER":
        return (
            requester.user_id > 0
            and job.owner_user_id is not None
            and job.owner_user_id == requester.user_id
        )
    return False


class AgentJobManager:
    """Owns tasks, bounds concurrency, enforces ownership and expires records."""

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

    def _status_record(
        self,
        job_id: str,
        status: str,
        question_id: str,
        *,
        owner: AuthenticatedUser | None,
        result: dict[str, Any] | None = None,
        error_category: str | None = None,
    ) -> JobStatus:
        return JobStatus(
            job_id=job_id,
            status=status,
            question_id=question_id,
            result=result,
            error_category=error_category,
            owner_user_id=owner.user_id if owner is not None else None,
            owner_role=owner.role if owner is not None else None,
            owner_customer_id=owner.customer_id if owner is not None else None,
        )

    async def submit(
        self,
        question: str,
        memory: ConversationMemory | None = None,
        *,
        owner: AuthenticatedUser | None = None,
    ) -> str:
        error = validate_question(question)
        if error:
            raise ValueError(error)
        if self._closed:
            raise RuntimeError("Agent job manager is shut down")
        job_id = uuid.uuid4().hex
        question_id = fingerprint(question)
        self._jobs.set(job_id, self._status_record(job_id, "queued", question_id, owner=owner))
        task = asyncio.create_task(
            self._run(job_id, question, memory, owner),
            name=f"nexus-agent-{job_id}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job_id

    def get(
        self,
        job_id: str,
        *,
        requester: AuthenticatedUser | None = None,
    ) -> JobStatus | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if not _can_access_job(job, requester):
            return None
        return job

    async def cancel(
        self,
        job_id: str,
        *,
        requester: AuthenticatedUser | None = None,
    ) -> bool:
        job = self._jobs.get(job_id)
        if job is None or not _can_access_job(job, requester):
            return False
        for task in tuple(self._tasks):
            if task.get_name() == f"nexus-agent-{job_id}":
                task.cancel()
                return True
        return False

    async def _run(
        self,
        job_id: str,
        question: str,
        memory: ConversationMemory | None,
        owner: AuthenticatedUser | None,
    ) -> None:
        trace_id = new_trace_id()
        question_id = fingerprint(question)
        self._jobs.set(job_id, self._status_record(job_id, "running", question_id, owner=owner))
        emit("agent.job.started", trace_id=trace_id, job_id=job_id, question_id=question_id)
        try:
            async with self._semaphore:
                if owner is not None:
                    result = await run_agent_orchestrator(question, memory, user_context=owner)
                else:
                    result = await run_agent_orchestrator(question, memory)
            status = result.status
            self._jobs.set(
                job_id,
                self._status_record(
                    job_id, status, question_id, owner=owner, result=result.as_dict()
                ),
            )
            emit("agent.job.completed", trace_id=trace_id, job_id=job_id, status=status)
        except asyncio.CancelledError:
            self._jobs.set(job_id, self._status_record(job_id, "cancelled", question_id, owner=owner))
            emit("agent.job.cancelled", trace_id=trace_id, job_id=job_id)
            raise
        except Exception as error:
            self._jobs.set(
                job_id,
                self._status_record(
                    job_id, "failed", question_id, owner=owner, error_category=type(error).__name__
                ),
            )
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
