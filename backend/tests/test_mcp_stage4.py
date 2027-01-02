"""Stage 4 security tests for signed scope tokens, MCP isolation, and tool adapter hardening."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from backend.agents.mcp_tool_adapter import (
    FORBIDDEN_LLM_IDENTITY_ARGS,
    load_agent_tools,
)
from backend.auth.models import AuthenticatedUser
from backend.auth.scope_token import (
    ScopeTokenError,
    mint_scope_token,
    verify_scope_token,
)
from backend.mcp_servers.client_manager import MCPClientManager
from scripts.provision_user import provision_user_account


TEST_SCOPE_SECRET = "stage4-test-scope-secret-at-least-32-chars!"
CUSTOMER_1 = AuthenticatedUser(user_id=10, email="c1@example.com", role="CUSTOMER", customer_id=1)
CUSTOMER_2 = AuthenticatedUser(user_id=20, email="c2@example.com", role="CUSTOMER", customer_id=2)
ADMIN_1 = AuthenticatedUser(user_id=1, email="admin@example.com", role="ADMIN", customer_id=None)


# ---------------------------------------------------------------------------
# 1. Signed Scope Token Tests
# ---------------------------------------------------------------------------


def test_scope_token_mint_verify_and_fail_closed_checks():
    now = 1_800_000_000
    token = mint_scope_token(CUSTOMER_1, ttl_seconds=120, secret=TEST_SCOPE_SECRET, now=now)
    identity = verify_scope_token(
        token, expected_role="CUSTOMER", secret=TEST_SCOPE_SECRET, now=now + 10
    )
    assert identity.user_id == 10
    assert identity.role == "CUSTOMER"
    assert identity.customer_id == 1

    admin_token = mint_scope_token(ADMIN_1, ttl_seconds=120, secret=TEST_SCOPE_SECRET, now=now)
    admin_id = verify_scope_token(
        admin_token, expected_role="ADMIN", secret=TEST_SCOPE_SECRET, now=now + 10
    )
    assert admin_id.role == "ADMIN"
    assert admin_id.customer_id is None

    # Expired token fails closed
    with pytest.raises(ScopeTokenError, match="expired"):
        verify_scope_token(token, expected_role="CUSTOMER", secret=TEST_SCOPE_SECRET, now=now + 120)

    # Wrong role fails closed
    with pytest.raises(ScopeTokenError, match="not authorized"):
        verify_scope_token(token, expected_role="ADMIN", secret=TEST_SCOPE_SECRET, now=now + 10)

    # Tampered signature or payload fails closed
    parts = token.split(".")
    tampered_mac = parts[0] + "." + parts[1] + "." + ("0" * 64)
    with pytest.raises(ScopeTokenError, match="signature"):
        verify_scope_token(tampered_mac, secret=TEST_SCOPE_SECRET, now=now + 10)

    tampered_payload = parts[0] + "." + parts[1][:-1] + ("A" if parts[1][-1] != "A" else "B") + "." + parts[2]
    with pytest.raises(ScopeTokenError):
        verify_scope_token(tampered_payload, secret=TEST_SCOPE_SECRET, now=now + 10)

    # Missing/short secret or missing token fails closed
    with pytest.raises(ScopeTokenError):
        verify_scope_token(None, secret=TEST_SCOPE_SECRET)
    with pytest.raises(ScopeTokenError):
        verify_scope_token("", secret=TEST_SCOPE_SECRET)
    with pytest.raises(ScopeTokenError):
        mint_scope_token(CUSTOMER_1, secret="too-short")


# ---------------------------------------------------------------------------
# 2. MCP Subprocess Environment Isolation Tests
# ---------------------------------------------------------------------------


def test_mcp_subprocess_env_is_strictly_allowlisted(monkeypatch):
    monkeypatch.setenv("NEXUS_DB_PASSWORD", "super-secret-owner-pw")
    monkeypatch.setenv("NEXUS_SESSION_SECRET", "super-secret-session-signing-key-32")
    monkeypatch.setenv("GOOGLE_API_KEY", "secret-google-key")
    monkeypatch.setenv("OPENAI_API_KEY", "secret-openai-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret-anthropic-key")
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "secret-gh-pat")
    monkeypatch.setenv("NEXUS_MCP_DB_PASSWORD", "admin-reader-pw")
    monkeypatch.setenv("NEXUS_CUSTOMER_MCP_DB_PASSWORD", "customer-reader-pw")
    monkeypatch.setenv("NEXUS_MCP_SCOPE_SECRET", TEST_SCOPE_SECRET)

    root = MCPClientManager._build_mcp_subprocess_env.__globals__["Path"](__file__).resolve().parents[2]
    token = mint_scope_token(CUSTOMER_1, secret=TEST_SCOPE_SECRET)

    cust_env = MCPClientManager._build_mcp_subprocess_env(
        root, scope_token=token, customer_scoped=True
    )
    assert cust_env["NEXUS_MCP_MODE"] == "customer"
    assert cust_env["NEXUS_MCP_SCOPE_TOKEN"] == token
    assert cust_env["NEXUS_CUSTOMER_MCP_DB_USERNAME"] == "nexus_customer_reader"
    assert cust_env["NEXUS_CUSTOMER_MCP_DB_PASSWORD"] == "customer-reader-pw"
    for forbidden in (
        "NEXUS_DB_PASSWORD",
        "NEXUS_MCP_DB_PASSWORD",
        "NEXUS_SESSION_SECRET",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GITHUB_PERSONAL_ACCESS_TOKEN",
    ):
        assert forbidden not in cust_env

    # Customer-scoped mode fails closed without scope_token or password
    with pytest.raises(PermissionError):
        MCPClientManager._build_mcp_subprocess_env(root, scope_token=None, customer_scoped=True)
    monkeypatch.delenv("NEXUS_CUSTOMER_MCP_DB_PASSWORD", raising=False)
    monkeypatch.setattr(MCPClientManager, "_read_env_file", staticmethod(lambda *a, **k: None))
    with pytest.raises(RuntimeError, match="NEXUS_CUSTOMER_MCP_DB_PASSWORD"):
        MCPClientManager._build_mcp_subprocess_env(root, scope_token=token, customer_scoped=True)

    # Admin mode preserves admin reader without leaking owner password or LLM keys
    admin_env = MCPClientManager._build_mcp_subprocess_env(root, customer_scoped=False)
    assert admin_env["NEXUS_MCP_MODE"] == "admin"
    assert admin_env["NEXUS_MCP_DB_PASSWORD"] == "admin-reader-pw"
    assert "NEXUS_DB_PASSWORD" not in admin_env
    assert "NEXUS_SESSION_SECRET" not in admin_env
    assert "GOOGLE_API_KEY" not in admin_env


# ---------------------------------------------------------------------------
# 3. Customer-Scoped PostgreSQL & Stripe Mock MCP Server Tests
# ---------------------------------------------------------------------------


def _load_server_module(module_name: str, monkeypatch, env_vars: dict[str, str]):
    for key in (
        "NEXUS_MCP_MODE",
        "NEXUS_MCP_SCOPE_TOKEN",
        "NEXUS_MCP_SCOPE_SECRET",
        "NEXUS_MCP_DB_PASSWORD",
        "NEXUS_CUSTOMER_MCP_DB_PASSWORD",
        "NEXUS_CUSTOMER_MCP_DB_USERNAME",
        "NEXUS_DB_USERNAME",
        "NEXUS_DB_PASSWORD",
    ):
        monkeypatch.delenv(key, raising=False)
    for k, v in env_vars.items():
        monkeypatch.setenv(k, v)
    # Prevent load_dotenv() from re-injecting host .env values during isolated tests
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    sys.modules.pop(module_name, None)
    return importlib.import_module(module_name)


def test_postgres_server_customer_vs_admin_modes_and_isolation(monkeypatch):
    token_c1 = mint_scope_token(CUSTOMER_1, secret=TEST_SCOPE_SECRET)
    mod = _load_server_module(
        "backend.mcp_servers.postgres_server",
        monkeypatch,
        {
            "NEXUS_MCP_MODE": "customer",
            "NEXUS_MCP_SCOPE_TOKEN": token_c1,
            "NEXUS_MCP_SCOPE_SECRET": TEST_SCOPE_SECRET,
            "NEXUS_CUSTOMER_MCP_DB_PASSWORD": "cust-pw",
        },
    )

    tools = asyncio.run(mod.mcp.list_tools())
    tool_names = {t.name for t in tools}
    assert tool_names == {
        "get_my_orders",
        "get_my_payments",
        "get_my_unresolved_payment_complaints",
        "get_my_complaints",
        "get_my_complaint_summary",
    }
    # Global BI tools must NOT exist in customer mode
    assert "get_monthly_sales" not in tool_names
    assert "get_revenue_comparison" not in tool_names
    assert "get_unresolved_payment_complaints" not in tool_names

    # No customer tool exposes customer_id/user_id/email in its schema
    for t in tools:
        props = set(t.input_schema.get("properties", {}).keys())
        assert props.isdisjoint({"customer_id", "user_id", "email", "customer_email", "role"})

    # Verify customer_service is called with token's customer_id=1 and cross-customer returns empty
    captured: list[tuple[str, int, Any]] = []

    def fake_get_orders(cid, *, order_id=None, limit=50):
        captured.append(("orders", cid, order_id))
        all_orders = {1: [{"order_id": 101}], 2: [{"order_id": 201}]}
        rows = [r for r in all_orders.get(cid, []) if order_id is None or r["order_id"] == order_id]
        return {"status": "success", "total_orders": len(rows), "data": rows}

    monkeypatch.setattr(mod.customer_service, "get_customer_orders", fake_get_orders)

    own = json.loads(mod.get_my_orders())
    assert own["data"] == [{"order_id": 101}]
    foreign = json.loads(mod.get_my_orders(order_id=201))
    assert foreign["data"] == []
    assert captured == [("orders", 1, None), ("orders", 1, 201)]

    # Tampered token on runtime call fails closed
    monkeypatch.setenv("NEXUS_MCP_SCOPE_TOKEN", token_c1[:-1] + ("A" if token_c1[-1] != "A" else "B"))
    with pytest.raises(ToolError, match="invalid or expired"):
        mod.get_my_orders()

    # Admin mode preserves all 8 read-only tools
    admin_mod = _load_server_module(
        "backend.mcp_servers.postgres_server",
        monkeypatch,
        {
            "NEXUS_MCP_MODE": "admin",
            "NEXUS_MCP_DB_PASSWORD": "admin-pw",
        },
    )
    admin_tools = {t.name for t in asyncio.run(admin_mod.mcp.list_tools())}
    assert {
        "check_database_connection",
        "get_monthly_sales",
        "get_revenue_comparison",
        "get_payment_failure_analysis",
        "get_product_revenue_analysis",
        "get_regional_revenue_analysis",
        "get_unresolved_payment_complaints",
        "get_complaint_summary",
    }.issubset(admin_tools)


def test_postgres_server_fails_closed_on_invalid_startup_scope(monkeypatch):
    with pytest.raises(ScopeTokenError):
        _load_server_module(
            "backend.mcp_servers.postgres_server",
            monkeypatch,
            {
                "NEXUS_MCP_MODE": "customer",
                "NEXUS_MCP_SCOPE_TOKEN": "invalid.token.value",
                "NEXUS_MCP_SCOPE_SECRET": TEST_SCOPE_SECRET,
                "NEXUS_CUSTOMER_MCP_DB_PASSWORD": "cust-pw",
            },
        )
    admin_token = mint_scope_token(ADMIN_1, secret=TEST_SCOPE_SECRET)
    with pytest.raises(ScopeTokenError):
        _load_server_module(
            "backend.mcp_servers.postgres_server",
            monkeypatch,
            {
                "NEXUS_MCP_MODE": "customer",
                "NEXUS_MCP_SCOPE_TOKEN": admin_token,
                "NEXUS_MCP_SCOPE_SECRET": TEST_SCOPE_SECRET,
                "NEXUS_CUSTOMER_MCP_DB_PASSWORD": "cust-pw",
            },
        )


def test_stripe_mock_server_customer_scoping_and_rls_context(monkeypatch):
    token_c1 = mint_scope_token(CUSTOMER_1, secret=TEST_SCOPE_SECRET)
    mod = _load_server_module(
        "backend.mcp_servers.stripe_mock_server",
        monkeypatch,
        {
            "NEXUS_MCP_MODE": "customer",
            "NEXUS_MCP_SCOPE_TOKEN": token_c1,
            "NEXUS_MCP_SCOPE_SECRET": TEST_SCOPE_SECRET,
            "NEXUS_CUSTOMER_MCP_DB_PASSWORD": "cust-pw",
        },
    )

    tools = {t.name for t in asyncio.run(mod.mcp.list_tools())}
    assert tools == {
        "get_payment_records",
        "get_payment_details",
        "get_support_tickets",
        "get_payment_related_complaints",
    }
    assert "get_payment_summary" not in tools
    assert "get_payment_failure_analysis" not in tools
    assert "get_payment_issue_overview" not in tools

    # Fake DB verifying set_config('app.current_customer_id', '1', true) + SQL customer_id filter
    executed: list[tuple[str, dict[str, Any]]] = []

    class FakeMappings:
        def __init__(self, rows):
            self._rows = rows

        def mappings(self):
            return self

        def all(self):
            return self._rows

    class FakeTx:
        def __init__(self, conn):
            self.conn = conn

        def __enter__(self):
            self.conn.in_tx = True
            return self

        def __exit__(self, exc_type, exc, tb):
            self.conn.in_tx = False
            self.conn.cid = None
            return False

    class FakeConn:
        def __init__(self):
            self.in_tx = False
            self.cid = None

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def begin(self):
            return FakeTx(self)

        def execute(self, stmt, params=None):
            sql = str(stmt)
            params = dict(params or {})
            executed.append((sql, params))
            if "set_config('app.current_customer_id'" in sql:
                assert self.in_tx is True
                self.cid = int(params["cid"])
                return FakeMappings([])
            assert self.cid == 1 and params.get("customer_id") == 1
            if params.get("order_id") == 201:
                return FakeMappings([])  # Foreign order_id belongs to Customer 2 -> empty
            return FakeMappings([{"payment_id": 1001, "order_id": 101, "payment_status": "failed"}])

    fake_engine = SimpleNamespace(connect=lambda: FakeConn())
    import database.config as db_config
    monkeypatch.setattr(db_config, "engine", fake_engine)

    own = json.loads(mod.get_payment_details(order_id=101))
    assert own == [{"payment_id": 1001, "order_id": 101, "payment_status": "failed"}]
    foreign = json.loads(mod.get_payment_details(order_id=201))
    assert foreign == []
    assert any("set_config('app.current_customer_id'" in sql for sql, _ in executed)

    # Expired token fails closed on runtime call
    expired = mint_scope_token(CUSTOMER_1, ttl_seconds=1, secret=TEST_SCOPE_SECRET, now=int(time.time()) - 10)
    monkeypatch.setenv("NEXUS_MCP_SCOPE_TOKEN", expired)
    with pytest.raises(ToolError, match="invalid or expired"):
        mod.get_payment_details(order_id=101)

    # Admin mode preserves all 7 existing tools
    admin_mod = _load_server_module(
        "backend.mcp_servers.stripe_mock_server",
        monkeypatch,
        {
            "NEXUS_MCP_MODE": "admin",
            "NEXUS_MCP_DB_PASSWORD": "admin-pw",
        },
    )
    admin_tools = {t.name for t in asyncio.run(admin_mod.mcp.list_tools())}
    assert {
        "get_payment_records",
        "get_payment_details",
        "get_payment_summary",
        "get_payment_failure_analysis",
        "get_support_tickets",
        "get_payment_related_complaints",
        "get_payment_issue_overview",
    }.issubset(admin_tools)


# ---------------------------------------------------------------------------
# 4. mcp_tool_adapter.py Prompt-Injection Hardening Tests
# ---------------------------------------------------------------------------


def test_mcp_tool_adapter_hides_and_blocks_llm_identity_arguments(monkeypatch):
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "backend.agents.mcp_tool_adapter.emit",
        lambda event, **fields: events.append((event, fields)),
    )

    fake_session = SimpleNamespace(
        list_tools=AsyncMock(
            return_value=SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="get_my_orders",
                        description="Scoped order lookup",
                        input_schema={
                            "type": "object",
                            "properties": {
                                "customer_id": {"type": "integer"},
                                "email": {"type": "string"},
                                "order_id": {"type": "integer"},
                            },
                        },
                    )
                ]
            )
        ),
        call_tool=AsyncMock(
            return_value=SimpleNamespace(isError=False, is_error=False, structured_content=[], content=[])
        ),
    )
    manager = SimpleNamespace(sessions={"postgres": fake_session})

    tools = asyncio.run(
        load_agent_tools(manager, ["postgres"], forbidden_args=FORBIDDEN_LLM_IDENTITY_ARGS)
    )
    assert len(tools) == 1
    tool = tools[0]

    # Forbidden identity args are removed from the LLM-visible Pydantic schema
    schema_fields = set(tool.args_schema.model_fields.keys())
    assert schema_fields == {"order_id"}

    # Even if forced directly into coroutine, forbidden args raise ValueError and never hit MCP
    with pytest.raises(ValueError, match="Identity parameters"):
        asyncio.run(tool.coroutine(customer_id=2, order_id=101))
    with pytest.raises(ValueError, match="Identity parameters"):
        asyncio.run(tool.coroutine(Customer_ID=2))
    fake_session.call_tool.assert_not_awaited()
    assert any(event == "mcp.identity_arg_blocked" for event, _ in events)
    assert "customer_id=2" not in repr(events)

    # Normal allowed arg succeeds
    asyncio.run(tool.coroutine(order_id=101))
    fake_session.call_tool.assert_awaited_once_with("get_my_orders", {"order_id": 101})


# ---------------------------------------------------------------------------
# 5. Controlled Account Provisioning CLI Tests (Fake DB)
# ---------------------------------------------------------------------------


def test_provision_user_account_enforces_explicit_customer_mapping():
    customers = {1: {"customer_id": 1, "full_name": "Customer One", "email": "customer1@example.com"}}
    users: dict[int, dict[str, Any]] = {}
    next_id = [1]

    class FakeResult:
        def __init__(self, row):
            self._row = row

        def mappings(self):
            return self

        def first(self):
            return self._row

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, stmt, params=None):
            sql = str(stmt)
            params = params or {}
            if "FROM public.customers" in sql:
                return FakeResult(customers.get(params["customer_id"]))
            if "FROM public.users" in sql and "customer_id = :customer_id" in sql:
                for u in users.values():
                    if u["customer_id"] == params["customer_id"]:
                        return FakeResult({"user_id": u["user_id"]})
                return FakeResult(None)
            if "FROM public.users" in sql:
                for u in users.values():
                    if u["email"] == params["email"]:
                        return FakeResult({"user_id": u["user_id"]})
                return FakeResult(None)
            if "INSERT INTO public.users" in sql:
                uid = next_id[0]
                next_id[0] += 1
                row = {
                    "user_id": uid,
                    "email": params["email"],
                    "password_hash": params["password_hash"],
                    "role": params["role"],
                    "customer_id": params["customer_id"],
                }
                users[uid] = row
                return FakeResult(row)
            raise AssertionError(f"Unexpected SQL: {sql}")

    fake_engine = SimpleNamespace(begin=lambda: FakeConn())

    # Valid customer provisioning
    c_user = provision_user_account(
        email="Customer1@example.com",
        password="very-strong-password-123",
        role="CUSTOMER",
        customer_id=1,
        db_engine=fake_engine,
    )
    assert c_user.role == "CUSTOMER"
    assert c_user.customer_id == 1
    assert c_user.email == "customer1@example.com"

    # Duplicate customer_id mapping blocked
    with pytest.raises(ValueError, match="already mapped"):
        provision_user_account(
            email="other@example.com",
            password="very-strong-password-123",
            role="CUSTOMER",
            customer_id=1,
            allow_email_mismatch=True,
            db_engine=fake_engine,
        )

    # Nonexistent customer_id blocked
    with pytest.raises(LookupError, match="does not exist"):
        provision_user_account(
            email="nobody@example.com",
            password="very-strong-password-123",
            role="CUSTOMER",
            customer_id=999,
            db_engine=fake_engine,
        )

    # Admin with customer_id blocked; valid admin succeeds
    with pytest.raises(ValueError, match="must not be linked"):
        provision_user_account(
            email="admin@example.com",
            password="very-strong-password-123",
            role="ADMIN",
            customer_id=1,
            db_engine=fake_engine,
        )
    a_user = provision_user_account(
        email="admin@example.com",
        password="very-strong-password-123",
        role="ADMIN",
        db_engine=fake_engine,
    )
    assert a_user.role == "ADMIN"
    assert a_user.customer_id is None
