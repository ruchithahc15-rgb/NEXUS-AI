# Dashboard

Start the existing FastAPI application with
`python -m uvicorn backend.main:app`. Open `/dashboard/` on the same origin.
The static HTML, CSS and JavaScript live in `frontend/` and require no
JavaScript build step.

The workspace submits questions to the background jobs API, polls for status
and displays the orchestrator's response, source references and uncertainty.
The metrics panel reads `/health/observability`, which describes the current
process. Agent results and jobs expire according to the backend job settings.

The dashboard requires the same backend integrations as direct API use.
Deploy behind an authenticated access-controlled gateway before exposing it
to users. The application does not currently provide user sessions or
per-user job authorization.
