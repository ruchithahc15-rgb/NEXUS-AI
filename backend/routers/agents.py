"""HTTP endpoints for bounded background agent jobs with ownership enforcement."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from backend.agents.job_manager import AgentJobManager
from backend.auth.models import AuthenticatedUser
from backend.dashboard_auth import get_current_user, reject_identity_query_params


router = APIRouter(
    prefix="/api/v1/agents",
    tags=["Agents"],
    dependencies=[Depends(reject_identity_query_params)],
)


class AgentJobRequest(BaseModel):
    """Strict agent job payload. Rejects client-supplied identity fields."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=4000)


def _manager(request: Request) -> AgentJobManager:
    manager = getattr(request.app.state, "agent_jobs", None)
    if manager is None:
        manager = AgentJobManager()
        request.app.state.agent_jobs = manager
    return manager


@router.post("/jobs", status_code=status.HTTP_202_ACCEPTED)
async def submit_agent_job(
    payload: AgentJobRequest,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    try:
        job_id = await _manager(request).submit(payload.question, owner=user)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return {"job_id": job_id, "status": "queued"}


@router.get("/jobs/{job_id}")
async def get_agent_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    result = _manager(request).get(job_id, requester=user)
    if result is None:
        raise HTTPException(status_code=404, detail="Agent job not found or expired")
    return result.as_dict()


@router.delete("/jobs/{job_id}")
async def cancel_agent_job(
    job_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
):
    if not await _manager(request).cancel(job_id, requester=user):
        raise HTTPException(status_code=404, detail="Active agent job not found")
    return {"job_id": job_id, "status": "cancelling"}
