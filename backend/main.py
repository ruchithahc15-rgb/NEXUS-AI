from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from sqlalchemy import text
from contextlib import asynccontextmanager
from posixpath import normpath

from database.config import engine
from backend.routers.business import router as business_router
from backend.routers.customers import router as customers_router
from backend.routers.agents import router as agents_router
from backend.agents.job_manager import AgentJobManager
from backend.observability import health_snapshot
from backend.dashboard_auth import (
    router as auth_router,
    authenticated,
    get_authenticated_user,
    require_admin,
)


@asynccontextmanager
async def lifespan(application: FastAPI):
    application.state.agent_jobs = AgentJobManager()
    try:
        yield
    finally:
        await application.state.agent_jobs.shutdown()


app = FastAPI(
    title="NEXUS AI",
    description="Enterprise AI Operations & Decision Intelligence Platform",
    version="1.0.0",
    lifespan=lifespan,
)


# Register API routers
app.include_router(business_router)
app.include_router(customers_router)
app.include_router(agents_router)
app.include_router(auth_router)


@app.middleware("http")
async def protect_dashboard(request: Request, call_next):
    path = normpath(request.url.path)
    protected_page = path in ("/dashboard", "/dashboard/index.html")
    protected_api = path.startswith("/api/") or path == "/health/observability"
    if protected_page or protected_api:
        get_authenticated_user(request)
        if not authenticated(request):
            if protected_page:
                return RedirectResponse("/dashboard/login.html", status_code=303)
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
    response = await call_next(request)
    if protected_page or protected_api or path.startswith("/auth/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "Cookie"
    return response
app.mount(
    "/dashboard",
    StaticFiles(directory=Path(__file__).resolve().parents[1] / "frontend", html=True, check_dir=False),
    name="dashboard",
)


@app.get("/")
def root():
    return {
        "application": "NEXUS AI",
        "message": "NEXUS AI Backend is running!",
        "status": "operational"
    }


@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "service": "NEXUS AI Backend"
    }


@app.get("/health/observability", dependencies=[Depends(require_admin)])
def observability_health():
    """Return redacted in-process execution metrics and service health."""
    return health_snapshot()


@app.get("/api/v1/database/health", dependencies=[Depends(require_admin)])
def database_health():
    try:
        with engine.connect() as connection:
            result = connection.execute(
                text("SELECT current_database()")
            )
            database_name = result.scalar()

        return {
            "status": "connected",
            "database": database_name,
            "message": "NEXUS AI successfully connected to PostgreSQL"
        }

    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Database connection failed"
        )
