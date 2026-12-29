from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from contextlib import asynccontextmanager

from database.config import engine
from backend.routers.business import router as business_router
from backend.routers.customers import router as customers_router
from backend.routers.agents import router as agents_router
from backend.agents.job_manager import AgentJobManager
from backend.observability import health_snapshot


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


@app.get("/health/observability")
def observability_health():
    """Return redacted in-process execution metrics and service health."""
    return health_snapshot()


@app.get("/api/v1/database/health")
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
