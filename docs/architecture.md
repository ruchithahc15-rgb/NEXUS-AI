# NEXUS-AI Architecture

## 1. System architecture overview

NEXUS-AI combines a FastAPI application, three LangGraph agents, MCP-backed
business-system tools, and an LLM provider fallback layer. The application is
created in `backend/main.py`; agent execution is exposed through Python entry
points, while the FastAPI routers expose business and customer data endpoints.

```mermaid
flowchart TD
    U[User question or API client] --> A[LangGraph agent]
    A --> L[LLM fallback layer]
    A --> T[LangGraph ToolNode]
    T --> X[MCP tool adapter]
    X --> M[MCPClientManager]
    M --> P[PostgreSQL MCP]
    M --> S[Stripe Mock MCP]
    M --> G[GitHub MCP]
    M --> J[Jira MCP]
    M --> K[Slack MCP]
    L --> R[Google Gemini]
    L --> O[OpenAI]
    L --> H[Anthropic]
    R --> F[Final evidence-grounded response]
    O --> F
    H --> F
```

## 2. AI agents and responsibilities

### Business Intelligence

`run_business_intelligence_agent(question)` investigates sales, revenue,
product, regional and payment-failure questions. It connects to PostgreSQL and
Stripe Mock MCP and lets the LLM select relevant read-only analysis tools.

### DevOps

`run_devops_agent(question)` investigates failed GitHub Actions deployments for
an explicitly named or configured repository. Its evidence phases run in order:
GitHub Actions discovery and failure inspection, Jira correlation, Slack
correlation, and final synthesis. Jira issues remain candidates unless the
returned evidence supports a meaningful relationship.

### Customer Operations

`run_customer_operations_agent(question)` investigates unresolved
payment-related complaints. For payment complaints, the agent deterministically
retrieves PostgreSQL complaint records, looks up eligible Stripe Mock payment
records, reconciles identifiers and statuses, calculates authoritative
aggregates, and passes the evidence to final LLM synthesis.

### Unified orchestrator

`backend/agents/agent_orchestrator.py` provides
`run_agent_orchestrator(question)`. It validates input, scores explicit domain
terms, routes to exactly one existing public runner, and returns an
`AgentRunResult` containing status, selected agent, matched terms, result
message and a sanitized error category. Unsupported or equally matched intent
returns `needs_clarification` without creating an MCP session. Each request
keeps local state, so concurrent requests do not share managers or evidence.

`backend/agents/agent_intelligence.py` provides Level 6 intent analysis. It
recognizes weighted domain terms, distinguishes single, multi-agent,
ambiguous and unsupported requests, and returns stable collaboration order.
Questions that explicitly correlate domains run the selected existing agents
concurrently. A failed collaborator is preserved as a partial result rather
than converted into unsupported findings.

Conversation memory is explicit and caller-owned through `ConversationMemory`;
there is no global cross-user state. It retains a bounded number of question,
agent and summary turns and can resolve a follow-up using the previous agent.

The Level 6 retrieval helper provides implementation source references for the
relevant MCP integration. This is a lightweight RAG-style catalog, not a
claim-producing knowledge base: live agent evidence remains authoritative.
Before a result is returned, evidence verification marks incomplete, empty,
malformed or unavailable evidence with uncertainty metadata. Structured
`AgentRunResult` fields preserve status, collaborating agents, source
references, verification state and uncertainty.

## 3. LangGraph workflow and orchestration

The agents use a typed message state with LangGraph's `add_messages` reducer.
The common tool-calling graph is:

```mermaid
flowchart LR
    START --> AGENT[Agent / LLM node]
    AGENT -->|response has tool calls| TOOLS[ToolNode]
    TOOLS --> AGENT
    AGENT -->|no tool calls| END[Final response]
```

`ainvoke_with_fallback()` receives the current messages and discovered tools.
When the LLM requests a tool, `ToolNode` executes the MCP-backed LangChain
tool and returns the result to the agent node. Agent `finally` blocks disconnect
the MCP manager after graph execution.

The DevOps graph adds a deterministic investigation phase before final
synthesis. The Customer Operations graph adds deterministic complaint/Stripe
reconciliation for payment-complaint questions before the normal tool loop.

All three public runners use the shared execution helper. Graph construction
and invocation share one overall deadline; each adapted MCP tool call has its
own deadline. Cancellation propagates to the caller while manager cleanup
runs. Timeout values are configurable with `NEXUS_AGENT_TIMEOUT_SECONDS`,
`NEXUS_MCP_TOOL_TIMEOUT_SECONDS` and `NEXUS_AGENT_CLEANUP_TIMEOUT_SECONDS`.

## 4. MCP client manager

`backend/mcp_servers/client_manager.py` defines `MCPClientManager`. It owns an
`AsyncExitStack`, stores active sessions, discovers tools with `list_tools()`
and invokes tools with `call_tool()`. `disconnect()` closes the stack and clears
sessions. Agent connection loaders also disconnect on partial connection
failure.

Local PostgreSQL and Stripe Mock servers are launched with Python stdio
parameters. GitHub is launched through WSL/Docker. Jira and Slack use
streamable HTTP clients and OAuth flows. `backend/agents/mcp_tool_adapter.py`
converts discovered MCP tool schemas into LangChain `StructuredTool` objects,
preserving structured content and valid empty results.

## 5. MCP integrations

### PostgreSQL

`backend/mcp_servers/postgres_server.py` provides read-only database health,
sales, revenue, product, regional, payment-failure and complaint tools. The
Customer Operations agent uses `get_unresolved_payment_complaints` as its
authoritative complaint source.

### GitHub

`connect_github()` launches the official image
`ghcr.io/github/github-mcp-server:latest` through:
`wsl.exe -d Ubuntu -- docker run -i --rm`. It passes the project
`.env.github` file to the container. The DevOps agent discovers the registered
Actions tool schemas before discovering workflows, retrieving runs, inspecting
failed run/job details and retrieving failed logs.

### Slack

`connect_slack()` uses Slack's hosted MCP endpoint with OAuth and the local
callback `http://localhost:8765/slack/callback`. DevOps Slack correlation uses
GitHub and Jira evidence. Authorized channel listing/history is independent of
public/message search success and is restricted to channels returned for the
authorized account.

### Jira

`connect_jira()` uses the Atlassian Rovo MCP endpoint with OAuth 2.1, PKCE and
dynamic client registration. Its callback is
`http://127.0.0.1:8766/jira/callback`. DevOps validates accessible Atlassian
resource records, builds bounded JQL from repository and GitHub failure
evidence, and parses issue keys, summaries, statuses and descriptions.

### Stripe Mock

`backend/mcp_servers/stripe_mock_server.py` provides read-only payment records,
payment details, payment summaries, failure analysis, support tickets,
payment-related complaints and payment issue overview tools. Customer
Operations uses the registered payment-details schema and preserves multiple
Stripe records for one complaint when present.

## 6. LLM provider and model fallback

`backend/llm/llm_config.py` loads the project `.env` independently of the
working directory. `LLM_PROVIDERS` defines provider priority. Google Gemini,
OpenAI and Anthropic are supported, with explicit provider API keys passed by
`llm_factory.py`. `GOOGLE_MODELS` is parsed as an ordered list and remains
compatible with `GOOGLE_MODEL`.

`invoke_with_fallback()` and `ainvoke_with_fallback()` bind tools before
invocation. Gemini models are attempted once each in configured order before
the next provider is tried. Rate limits, authentication failures and provider
availability errors can trigger the next configured attempt. Sanitized failure
summaries are retained; credentials are not included.

## 7. Data flow

1. An agent entry point creates an `MCPClientManager` and connects only to the
   servers required by that agent.
2. `load_agent_tools()` discovers MCP tools and their argument schemas.
3. The agent sends the user question, system instructions and available tools
   to the fallback LLM.
4. Tool calls are executed by `ToolNode` and their results return to the LLM.
5. DevOps and Customer Operations add deterministic evidence before final
   synthesis. Programmatically calculated Customer Operations aggregates are
   marked authoritative.
6. The final LLM explains only the returned evidence and reports unavailable
   data or tool errors separately.

## 8. Error handling and read-only restrictions

The MCP adapter distinguishes explicit MCP tool errors from valid empty
structured or text results. DevOps records missing tools, incompatible schemas,
permission errors, invalid queries, timeouts, rate limits and malformed
responses as sanitized evidence. Customer Operations distinguishes empty
PostgreSQL complaints from MCP exceptions and records missing Stripe records,
conflicting statuses, ambiguous relationships and lookup failures.

The integrations are investigation-only. The agents do not trigger GitHub
workflows, modify repositories, create or update Jira issues, send Slack
messages, issue refunds, modify payments or update support tickets.

## 9. Security considerations

- Keep `.env` and `.env.github` private and out of logs, fixtures and source
  control.
- API keys are supplied through environment configuration and passed explicitly
  to provider clients; fallback error messages are sanitized.
- OAuth tokens and complete MCP responses are not intended for diagnostic
  output.
- Repository selection is explicit or configuration-driven; the DevOps agent
  does not guess repository names.
- Customer and payment details should be limited to evidence necessary for the
  investigation.
- MCP sessions are closed in `finally` blocks, including partial connection
  failures.

## 10. Production observability

`backend/observability.py` is the shared Level 7 observability boundary. It
provides structured JSON events, trace IDs, a thread-safe in-process metrics
registry, redaction, response-quality signals and a health snapshot.
Observability is enabled by default and can be disabled with
`NEXUS_OBSERVABILITY_ENABLED=false`.

Instrumentation covers agent execution, orchestrator routing and collaboration,
MCP tool success/failure/timeout, LLM fallback outcomes and available token
metadata. Events record component names, timing, status and sanitized error
categories only. Prompts, tool payloads, customer data, tokens and credentials
are excluded.

`GET /health/observability` exposes only aggregate local counters and a
healthy/degraded summary. It cannot prove external GitHub, Jira, Slack,
database or provider availability. Troubleshooting should correlate a
structured event's `trace_id` with component events, then inspect status,
failure category and latency counters.

## 11. Deployment and scalability

The production baseline is a non-root `Dockerfile` plus Compose services for
the API and PostgreSQL. `NEXUS_ENV` selects development, testing or production
profiles, while database pool and runtime concurrency settings remain
environment-driven. PostgreSQL uses SQLAlchemy pre-ping, bounded pool size and
connection recycling.

Long-running requests can use the process-local background job manager through
the `/api/v1/agents/jobs` endpoints. It bounds concurrent orchestrator tasks,
supports cancellation, expires result records with a TTL cache and cancels
remaining tasks during application shutdown. It does not replace a durable
distributed queue or result store for multi-replica deployments.

CI runs dependency checks, the backend suite, Compose syntax validation and
diff hygiene. It does not deploy or start external OAuth-backed MCP servers.
Backup and rollback procedures are documented in `docs/deployment.md`.
