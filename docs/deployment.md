# Deployment and operations

## Runtime profiles

Runtime behavior is selected with `NEXUS_ENV`: `development`, `testing`, or
`production`. Environment variables override the defaults in
`backend/settings.py`. Secrets must be supplied by the deployment environment
or a secret manager; `.env` files are ignored by Git and excluded from the
container build context.

## Local development

With Docker and Compose available:

```powershell
$env:NEXUS_DB_PASSWORD = "use-a-local-secret"
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

The development override enables source mounting and reload. Do not use it for
production.

## Production baseline

`Dockerfile` runs the API as a non-root user. `docker-compose.yml` starts the
API and PostgreSQL on a private Compose network, waits for PostgreSQL health,
uses a named database volume, and exposes only the API port. Supply secrets
through the deployment platform rather than committing them or putting them in
the image.

Validate configuration without starting services:

```powershell
$env:NEXUS_DB_PASSWORD = "use-a-local-secret"
docker compose config
```

The Compose file does not start external GitHub, Jira, Slack, PostgreSQL MCP or
Stripe Mock MCP servers. Configure those services separately when an agent
workflow requires them.

## Background jobs and scaling

`POST /api/v1/agents/jobs` queues an orchestrator request and returns a job ID;
`GET /api/v1/agents/jobs/{job_id}` returns its status and result. The manager
has bounded concurrency, cancellation, TTL expiration and shutdown cleanup.
`NEXUS_AGENT_MAX_CONCURRENCY`, `NEXUS_JOB_CACHE_TTL_SECONDS` and
`NEXUS_JOB_CACHE_MAX_ENTRIES` control these limits. Use an external queue and
durable result store before running multiple API replicas; the built-in job
manager is process-local.

## Database performance

The SQLAlchemy engine uses `pool_pre_ping`, configurable pool size, overflow,
checkout timeout and connection recycling. Configure `NEXUS_DB_HOST`,
`NEXUS_DB_PORT`, `NEXUS_DB_NAME`, `NEXUS_DB_USERNAME`,
`NEXUS_DB_POOL_SIZE`, `NEXUS_DB_MAX_OVERFLOW`, `NEXUS_DB_POOL_TIMEOUT` and
`NEXUS_DB_POOL_RECYCLE` per environment.

## Backup, recovery and rollback

Back up the PostgreSQL volume with the platform's managed backup facility or a
logical dump before upgrades. A typical logical backup/restore sequence is:

```powershell
docker compose exec -T postgres pg_dump -U postgres -d nexus_ai > backup.sql
Get-Content backup.sql | docker compose exec -T postgres psql -U postgres -d nexus_ai
```

Test restores in an isolated database before using them for recovery. Roll back
by deploying the previous image tag and compatible application configuration;
do not delete the database volume during rollback. The repository does not
claim that a backup, restore or deployment has been executed by CI.

## CI/CD

`.github/workflows/ci.yml` runs dependency checks, the backend test suite,
configuration validation and `git diff --check`. It does not deploy or invoke
external MCP/OAuth services. A production pipeline should add an approved
registry, image signing, secret-manager integration, migration review and a
manual deployment gate.

## Health and troubleshooting

- `/health` checks API liveness.
- `/api/v1/database/health` checks a database query.
- `/health/observability` reports in-process aggregate metrics only; it does not
  prove third-party service health.
- Check container logs and sanitized observability events using the deployment
  platform. Never enable secret or request-body logging.
