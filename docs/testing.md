# NEXUS-AI Testing

## 1. Testing overview

NEXUS-AI uses pytest for automated tests. The suite combines mocked agent and
LLM tests with API tests and explicit MCP connection checks. Ordinary tests do
not require live OAuth, provider APIs or external MCP services unless a test is
specifically run as a live integration check.

## 2. Framework and dependencies

Tests use Python's standard mocking utilities, `pytest`, `pytest-asyncio`/
AnyIO support, FastAPI `TestClient`, LangChain message/tool objects, LangGraph
graphs and MCP result/session types. The project is run from its virtual
environment with the repository's installed FastAPI, MCP, LangChain,
LangGraph, provider and database dependencies.

## 3. Agent tests

- `backend/agents/test_business_intelligence_agent.py` contains five
  parameterized Business Intelligence live-integration scenarios. They are
  marked skipped because they require live PostgreSQL/Stripe MCP and LLM
  services.
- `backend/agents/test_devops_integrations.py` contains focused DevOps tests
  for repository selection, MCP structured/empty results, GitHub Actions
  investigation, Jira correlation, Slack evidence, ordered phase execution,
  final evidence delivery and read-only tool adaptation. External calls are
  mocked.
- `backend/agents/test_customer_operations_agent.py` contains Customer
  Operations tests for PostgreSQL-first complaint investigation, Stripe lookup,
  reconciliation, duplicate and ambiguous records, deterministic aggregates,
  final synthesis grounding and cleanup. External calls are mocked.
- `backend/agents/test_agent_orchestrator.py` covers routing, input validation,
  structured statuses, sanitized failures, timeout results, concurrent request
  isolation, cancellation, multi-agent collaboration, conversation memory,
  source-reference retrieval, evidence verification and partial results.
- `backend/agents/test_agent_execution_timeouts.py` covers shared deadlines,
  MCP call cancellation and cleanup after timeout or cancellation.

Run the agent modules individually:

```powershell
.\.venv\Scripts\python.exe -m pytest backend/agents/test_business_intelligence_agent.py -v
.\.venv\Scripts\python.exe -m pytest backend/agents/test_devops_integrations.py -v
.\.venv\Scripts\python.exe -m pytest backend/agents/test_customer_operations_agent.py -v
```

## 4. MCP integration and connection tests

The following modules exercise MCP client management, tool discovery and local
server clients:

- `backend/mcp_servers/test_client_manager.py`
- `backend/mcp_servers/test_all_mcp_connections.py`
- `backend/mcp_servers/test_postgres_client.py`
- `backend/mcp_servers/test_stripe_mock_client.py`
- `backend/mcp_servers/test_github_actions_live.py`
- `backend/agents/test_mcp_tool_adapter.py`

The GitHub Actions helper is a read-only live verification script and requires
Docker in Ubuntu WSL plus the configured GitHub MCP environment. Jira and Slack
connection checks require their OAuth services and callback ports. Run live
checks deliberately and never place credentials in output.

Run the connection/client modules explicitly with:

```powershell
.\.venv\Scripts\python.exe -m pytest backend/mcp_servers/test_client_manager.py -v
.\.venv\Scripts\python.exe -m pytest backend/mcp_servers/test_all_mcp_connections.py -v
.\.venv\Scripts\python.exe -m pytest backend/mcp_servers/test_postgres_client.py -v
.\.venv\Scripts\python.exe -m pytest backend/mcp_servers/test_stripe_mock_client.py -v
```

## 5. LLM fallback tests

`backend/llm/test_llm_fallback.py` covers provider ordering, synchronous and
asynchronous invocation, tool binding, retryable provider failures, Gemini
model-to-model fallback, provider fallback, safe failure summaries and
non-retryable application errors.

```powershell
.\.venv\Scripts\python.exe -m pytest backend/llm/test_llm_fallback.py -v
```

## 6. Backend API tests

`backend/tests/` uses FastAPI `TestClient` to cover health endpoints, business
routes, customer routes, request validation, service errors and exception
responses. Run all API tests with:

```powershell
.\.venv\Scripts\python.exe -m pytest backend/tests -v
```

`backend/test_observability.py` covers secret redaction, structured JSON event
shape, metrics aggregation, conservative response-quality signals and input
hardening. The health tests cover the FastAPI health surface; the
`/health/observability` endpoint returns only aggregate local metrics.

## 7. Full backend suite

From the repository root, run:

```powershell
.\.venv\Scripts\python.exe -m pytest backend -v
```

The latest verified result is:

```text
124 passed, 5 skipped in 4.93s
```

The five skipped tests are the Business Intelligence live-integration tests in
`backend/agents/test_business_intelligence_agent.py`. They require live
PostgreSQL and Stripe MCP services plus a live LLM provider, so they are not
part of the ordinary offline/backend verification run.

## Observability evaluation boundaries

Observability tests use mocks and local counters. Token counts are recorded only
when a provider response supplies usage metadata; no cost is inferred when it
does not. Quality evaluation checks response completeness and uncertainty
markers, not factual correctness. Live service health is never inferred from a
mocked test or an empty counter.

## Scalability and deployment tests

`backend/test_runtime_infrastructure.py` covers TTL expiration/invalidation,
bounded background job completion, cancellation and shutdown cleanup. CI also
validates dependency consistency and `docker compose config` without starting
external services. Load and stress tests should run against an isolated test
database and mocked MCP/LLM services before production rollout; no external
load test is claimed by this repository.

## Level 9 reliability and live checks

`backend/test_level9_reliability.py` covers deterministic three-agent
collaboration, concurrent request isolation, injected agent/MCP/LLM failures,
evidence verification, response-quality signals and input hardening. The
fixtures in `backend/testing/fixtures.py` are local and do not contain
credentials or production records.

The isolated live MCP suite is disabled by default. Run only the read-only
checks explicitly with:

```powershell
$env:NEXUS_RUN_LIVE_TESTS = "1"
.\.venv\Scripts\python.exe -m pytest backend/integration_tests/test_live_mcp_services.py -v
```

It checks tool discovery for PostgreSQL MCP and Stripe Mock MCP. GitHub, Jira
and Slack require their external runtime/OAuth prerequisites and are not
claimed live unless an explicit authenticated test succeeds. The ordinary
backend suite skips the live module so CI remains deterministic.
