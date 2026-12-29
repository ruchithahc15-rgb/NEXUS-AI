# NEXUS-AI

NEXUS-AI is an enterprise operations and decision-intelligence platform. Its agents gather evidence from business systems through read-only Model Context Protocol (MCP) tools, then use a configured chat-model provider to explain the findings.

## Objectives and agents

| Agent | Use case | Main evidence sources |
| --- | --- | --- |
| Business Intelligence | Explain sales, revenue, product, regional and payment-failure changes. | PostgreSQL MCP and Stripe Mock MCP |
| DevOps | Investigate failed GitHub Actions deployments and correlate them with Jira and Slack evidence. | GitHub, Jira and Slack MCP |
| Customer Operations | Investigate unresolved payment complaints and reconcile complaint records with payment records. | PostgreSQL MCP and Stripe Mock MCP |

The DevOps evidence sequence is GitHub Actions, Jira, Slack, then final LLM synthesis. Customer Operations deterministically retrieves PostgreSQL complaints, looks up eligible Stripe Mock records, reconciles the results and supplies authoritative aggregates to final synthesis.

The unified `run_agent_orchestrator(question)` entry point validates input,
routes by explicit operational intent, delegates to one existing agent runner,
and returns a structured status: `completed`, `failed`, `timed_out`, `invalid`
or `needs_clarification`.

Level 6 intelligence adds conservative multi-domain intent analysis, optional
multi-agent collaboration, caller-owned conversation memory, implementation
source references, evidence verification and uncertainty metadata. Retrieval is
dependency-free and reference-based; it does not invent facts or replace live
MCP evidence.

## Technology stack

- Python, FastAPI and SQLAlchemy
- LangGraph and LangChain chat/tool abstractions
- Model Context Protocol (MCP) over stdio and streamable HTTP
- PostgreSQL and Stripe Mock MCP
- Official GitHub MCP through Docker in Ubuntu WSL
- Atlassian Rovo MCP and Slack hosted MCP
- Google Gemini, OpenAI and Anthropic chat providers

## Architecture

`backend/main.py` creates the FastAPI app and registers the business and customer routers. Agent modules in `backend/agents/` build LangGraph state graphs with an LLM node and a LangGraph `ToolNode`; tool calls return to the LLM node until the model produces a final response.

`MCPClientManager` owns MCP sessions and cleanup. `load_agent_tools()` discovers each connected server's actual tools and adapts them to LangChain tools. The LLM fallback layer binds discovered tools before invocation.

The high-level workflow and integration details are described below.

## MCP integrations

- PostgreSQL MCP launches `backend.mcp_servers.postgres_server` as a local stdio process and exposes read-only business analysis and unresolved payment complaint tools.
- Stripe Mock MCP launches `backend.mcp_servers.stripe_mock_server` as a local stdio process and exposes read-only payment, support-ticket and analysis tools.
- GitHub MCP is launched by `connect_github()` as `wsl.exe -d Ubuntu -- docker run -i --rm ... ghcr.io/github/github-mcp-server:latest`, using the project `.env.github` file. The DevOps code discovers registered tool schemas before using Actions tools.
- Jira uses the Atlassian Rovo MCP streamable-HTTP endpoint with OAuth and a local callback on `127.0.0.1:8766`.
- Slack uses the hosted MCP endpoint with Slack OAuth and a local callback on `localhost:8765`.

All agent integrations are intended to be read-only. The agents do not trigger GitHub workflows, modify repositories, write Jira issues, send Slack messages, refund or modify payments, or update support tickets.

## LLM providers and fallback

`backend/llm/llm_config.py` loads the repository `.env` independently of the current working directory. Provider priority comes from `LLM_PROVIDERS`; the default is Google. Supported providers are Google Gemini, OpenAI and Anthropic. The configured API keys are `GOOGLE_API_KEY`, `OPENAI_API_KEY` and `ANTHROPIC_API_KEY`. Model settings are `GOOGLE_MODEL`, `GOOGLE_MODELS`, `OPENAI_MODEL` and `ANTHROPIC_MODEL`; `GOOGLE_MODELS` accepts a comma-separated ordered list and retains `GOOGLE_MODEL` compatibility.

`invoke_with_fallback()` and `ainvoke_with_fallback()` bind tools and try configured providers in order. Gemini models are tried in configured order before moving to the next provider. Provider availability, rate-limit and authentication failures are summarized safely without printing credentials; unrelated application or tool-definition errors are not silently treated as provider fallback conditions.

## Installation and environment

Use a Python virtual environment and install the dependencies used by the repository (FastAPI, Uvicorn, SQLAlchemy/PostgreSQL support, MCP, LangChain, LangGraph, provider integrations, Pydantic Settings and pytest). This repository does not currently include a `requirements.txt` or `pyproject.toml`, so the dependency lock/install source should be supplied by the project owner.

Create a project-root `.env` containing the database and LLM configuration needed for the selected workflows. The code reads `NEXUS_DB_PASSWORD` for application database settings and `NEXUS_MCP_DB_PASSWORD` for local MCP servers. Set only the provider keys and model/provider settings required for the selected LLM fallback chain. Never commit `.env` or print its values.

For DevOps, set `GITHUB_OWNER` and `GITHUB_REPO` in `.env` for the default repository. An explicitly named repository in the question can override those defaults. The GitHub MCP launcher also requires the project-root `.env.github` file in the format expected by the official GitHub MCP image. Slack requires `SLACK_CLIENT_ID` and `SLACK_CLIENT_SECRET`; `SLACK_USER_SCOPES` is optional. Jira and Slack authorization require browser OAuth and their local callback ports to be available.

## Running the application

From the repository root:

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.main:app --reload
```

Implemented HTTP routes include `/`, `/health`, `/api/v1/database/health`, the `/api/v1/business/*` analysis routes and `/api/v1/customers/*` complaint routes. Agent execution is exposed by Python functions rather than an agent-specific FastAPI route.

Run an agent directly from PowerShell with its public entry point:

```powershell
@'
import asyncio
from backend.agents.business_intelligence_agent import run_business_intelligence_agent
print(asyncio.run(run_business_intelligence_agent("Compare sales between September and October 2026.")))
'@ | .\.venv\Scripts\python.exe -

@'
import asyncio
from backend.agents.devops_agent import run_devops_agent
print(asyncio.run(run_devops_agent("Investigate the latest failed deployment.")))
'@ | .\.venv\Scripts\python.exe -

@'
import asyncio
from backend.agents.customer_operations_agent import run_customer_operations_agent
print(asyncio.run(run_customer_operations_agent("Find unresolved payment-related complaints.")))
'@ | .\.venv\Scripts\python.exe -
```

Run the unified orchestrator:

```powershell
@'
import asyncio
from backend.agents.agent_orchestrator import run_agent_orchestrator
result = asyncio.run(run_agent_orchestrator("Investigate the latest failed GitHub deployment."))
print(result.as_dict())
'@ | .\.venv\Scripts\python.exe -
```

Unsupported or equally matched intent returns `needs_clarification` without
opening MCP connections.

The live, read-only GitHub Actions verification helper is `backend/mcp_servers/test_github_actions_live.py`; it uses the configured repository and only inspects Actions data.

## Testing

```powershell
.\.venv\Scripts\python.exe -m pytest backend -v
.\.venv\Scripts\python.exe -m pytest backend/agents/test_customer_operations_agent.py -v
.\.venv\Scripts\python.exe -m pytest backend/agents/test_devops_integrations.py backend/llm/test_llm_fallback.py -v
```

The latest verified project result is **124 passed, 5 skipped**. The five skipped tests are Business Intelligence live-integration tests that require live PostgreSQL/Stripe MCP and LLM services; they are intentionally skipped in the ordinary automated suite.

## Security considerations

- Keep `.env` and `.env.github` out of version control; never include credentials in logs or test output.
- Provider API keys are passed explicitly by the LLM factory and redacted from fallback error summaries.
- MCP sessions are disconnected in agent `finally` blocks, including partial connection failures.
- Use read-only MCP tools. The agents distinguish empty data, unavailable data, malformed responses and tool failures rather than presenting an error as factual absence.
- Limit customer and payment evidence to what is necessary for the investigation.

## Observability and operations

Level 7 observability is dependency-free and configurable with
`NEXUS_OBSERVABILITY_ENABLED` (`true` by default). Agent, orchestrator, LLM and
MCP events are emitted as structured JSON through the
`nexus_ai.observability` logger. Events contain trace IDs, component names,
latencies, statuses and sanitized error categories; prompts, customer records,
API keys and tokens are not logged.

In-process counters track execution count, success/failure/timeout totals,
latency, and LLM token metadata when a provider returns it. The redacted
operational snapshot is available at `GET /health/observability`. A degraded
status indicates recorded failures; it does not claim unavailable external
services are healthy.

Response-quality evaluation is a conservative offline signal that marks empty,
short, incomplete or uncertainty-containing responses. It is not a factual
truth detector and does not replace evidence verification.

## Deployment and scalability

`Dockerfile` and `docker-compose.yml` provide a non-root API container with a
health check and a PostgreSQL service. Use `docker-compose.dev.yml` only for
local development. Runtime profiles are selected with `NEXUS_ENV` values of
`development`, `testing` or `production`; deployment secrets are supplied by
the environment or a secret manager.

The API supports bounded background orchestrator jobs through
`POST /api/v1/agents/jobs` and `GET /api/v1/agents/jobs/{job_id}`. Job records
are process-local, bounded by concurrency and TTL, and cleaned up on shutdown;
multiple replicas require an external queue and durable result store. Database
pooling is configurable through the `NEXUS_DB_*` settings documented in
[`docs/deployment.md`](docs/deployment.md).

The CI workflow runs dependency checks, backend tests, Compose configuration
validation and diff hygiene. It does not deploy or claim live MCP/OAuth
validation. See [`docs/deployment.md`](docs/deployment.md) for backup,
rollback and recovery procedures.
