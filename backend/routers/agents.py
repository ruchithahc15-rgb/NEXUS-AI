"""HTTP endpoints for bounded background agent jobs."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from backend.agents.job_manager import AgentJobManager


router = APIRouter(prefix="/api/v1/agents", tags=["Agents"])


class AgentJobRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4000)


def _manager(request: Request) -> AgentJobManager:
    manager = getattr(request.app.state, "agent_jobs", None)
    if manager is None:
        manager = AgentJobManager()
        request.app.state.agent_jobs = manager
    return manager


@router.post("/jobs", status_code=status.HTTP_202_ACCEPTED)
async def submit_agent_job(payload: AgentJobRequest, request: Request):
    try:
        job_id = await _manager(request).submit(payload.question)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"job_id": job_id, "status": "queued"}


@router.get("/jobs/{job_id}")
async def get_agent_job(job_id: str, request: Request):
    result = _manager(request).get(job_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Agent job not found or expired")
    return result.as_dict()

