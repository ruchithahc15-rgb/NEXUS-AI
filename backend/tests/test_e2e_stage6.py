"""Stage 6 end-to-end tests (in-process with fake DB & mocked agent runners).

Covers the full authenticated lifecycle without executing Stage 1 SQL on live
PostgreSQL or calling live external LLMs:
  login -> /auth/me -> customer data isolation -> agent job submission ->
  role-based routing -> cross-customer job 404 -> session expiry & logout,
  plus generate_data.py reseed safety protection.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import dashboard_auth
from backend.agents import agent_orchestrator
from backend.auth.models import AuthenticatedUser
from backend.main import app
from backend.services import auth_service, customer_service
from backend.settings import runtime_settings
from backend.tests.test_auth_stage2 import FakeAuthDatabase
from backend.tests.test_authz_stage3 import FakeCustomerDatabase
from database.seed.generate_data import assert_safe_to_reseed


@pytest.fixture
def e2e_env(monkeypatch):
    auth_db = FakeAuthDatabase()
    cust_db = FakeCustomerDatabase()

    auth_db.add_user(
        user_id=1,
        email="admin@example.com",
        password="admin-e2e-password-123",
        role="ADMIN",
        customer_id=None,
    )
    auth_db.add_user(
        user_id=10,
        email="cust1@example.com",
        password="cust1-e2e-password-123",
        role="CUSTOMER",
        customer_id=1,
    )
    auth_db.add_user(
        user_id=20,
        email="cust2@example.com",
        password="cust2-e2e-password-123",
        role="CUSTOMER",
        customer_id=2,
    )

    monkeypatch.setattr(auth_service, "engine", auth_db.engine())
    monkeypatch.setattr(customer_service, "engine", cust_db.engine())
    dashboard_auth.reset_login_rate_limits()
    for key in ("NEXUS_LOGIN_USER", "NEXUS_LOGIN_PASSWORD_HASH", "NEXUS_SESSION_SECRET"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(runtime_settings, "NEXUS_ENV", "testing")
    monkeypatch.setattr(runtime_settings, "NEXUS_COOKIE_SECURE", None)
    yield auth_db, cust_db
    dashboard_auth.reset_login_rate_limits()


def _wait_for_job(client: TestClient, job_id: str) -> dict[str, Any]:
    for _ in range(50):
        resp = client.get(f"/api/v1/agents/jobs/{job_id}")
        assert resp.status_code == 200
        body = resp.json()
        if body["status"] not in ("queued", "running"):
            return body
    raise AssertionError(f"Job {job_id} did not complete in time")


def test_e2e_customer_login_isolation_routing_job_ownership_and_expiry(e2e_env, monkeypatch):
    auth_db, _ = e2e_env
    seen_contexts: list[tuple[str, AuthenticatedUser | None]] = []

    async def fake_co(question: str, *, user_context: AuthenticatedUser | None = None):
        seen_contexts.append(("customer_operations", user_context))
        return f"Customer {user_context.customer_id if user_context else None} payment 1001 failed."

    async def fake_bi(question: str, *, user_context: AuthenticatedUser | None = None):
        seen_contexts.append(("business_intelligence", user_context))
        return "Global BI"

    monkeypatch.setattr(
        agent_orchestrator,
        "_RUNNERS",
        {
            "customer_operations": fake_co,
            "business_intelligence": fake_bi,
            "devops": fake_bi,
        },
    )

    with TestClient(app) as client_c1, TestClient(app) as client_c2:
        # Unauthenticated dashboard/API fails closed
        assert client_c1.get("/dashboard/", follow_redirects=False).status_code == 303
        assert client_c1.get("/auth/me").status_code == 401
        assert client_c1.get("/api/v1/customers/me/orders").status_code == 401

        # Customer 1 logs in via email/password
        login_1 = client_c1.post(
            "/auth/login",
            json={"email": "cust1@example.com", "password": "cust1-e2e-password-123"},
        )
        assert login_1.status_code == 200
        me_1 = client_c1.get("/auth/me")
        assert me_1.status_code == 200
        assert me_1.json() == {
            "user_id": 10,
            "email": "cust1@example.com",
            "role": "CUSTOMER",
            "customer_id": 1,
        }

        # Customer 1 sees only own records; foreign IDs return empty; BI/observability return 403
        assert [o["order_id"] for o in client_c1.get("/api/v1/customers/me/orders").json()["data"]] == [101, 102]
        assert client_c1.get("/api/v1/customers/me/orders?order_id=201").json()["data"] == []
        assert [p["payment_id"] for p in client_c1.get("/api/v1/customers/me/payments").json()["data"]] == [1001, 1002]
        assert [t["ticket_id"] for t in client_c1.get("/api/v1/customers/me/complaints").json()["data"]] == [501, 502]
        assert client_c1.get("/api/v1/business/monthly-sales").status_code == 403
        assert client_c1.get("/health/observability").status_code == 403

        # Customer 1 submits a payment question -> routed to customer_operations with CUSTOMER_1 context
        job_resp = client_c1.post(
            "/api/v1/agents/jobs",
            json={"question": "Why did my payment fail?"},
        )
        assert job_resp.status_code == 202
        job_id = job_resp.json()["job_id"]
        finished = _wait_for_job(client_c1, job_id)
        assert finished["status"] == "completed"
        assert finished["result"]["agent"] == "customer_operations"
        assert "Customer 1 payment 1001 failed." in finished["result"]["message"]
        assert seen_contexts[-1][0] == "customer_operations"
        assert seen_contexts[-1][1].customer_id == 1

        # Customer 1 attempting BI prompt is denied without running BI
        bi_job = client_c1.post(
            "/api/v1/agents/jobs",
            json={"question": "What was company revenue?"},
        )
        assert bi_job.status_code == 202
        bi_finished = _wait_for_job(client_c1, bi_job.json()["job_id"])
        assert bi_finished["status"] == "invalid"
        assert bi_finished["result"]["error_category"] == "permission_or_authentication"
        assert all(agent != "business_intelligence" for agent, _ in seen_contexts)

        # Customer 2 logs in and CANNOT view or cancel Customer 1's job (404)
        assert client_c2.post(
            "/auth/login",
            json={"email": "cust2@example.com", "password": "cust2-e2e-password-123"},
        ).status_code == 200
        assert client_c2.get(f"/api/v1/agents/jobs/{job_id}").status_code == 404
        assert client_c2.delete(f"/api/v1/agents/jobs/{job_id}").status_code == 404

        # Session expiry for Customer 1 immediately yields 401
        raw_c1_cookie = client_c1.cookies.get(dashboard_auth.COOKIE)
        c1_hash = auth_service.hash_session_token(raw_c1_cookie)
        auth_db.sessions[c1_hash].expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert client_c1.get("/auth/me").status_code == 401
        assert client_c1.get("/api/v1/customers/me/orders").status_code == 401

        # Customer 2 logout revokes session immediately
        assert client_c2.post("/auth/logout").status_code == 200
        assert client_c2.get("/auth/me").status_code == 401


def test_e2e_admin_login_retains_full_analytics_observability_and_agents(e2e_env, monkeypatch):
    monkeypatch.setattr(
        "backend.services.business_service.get_monthly_sales_data",
        lambda: {"status": "success", "total_months": 1, "data": [{"month": "2026-10"}]},
    )

    async def fake_runner(question: str, *, user_context: AuthenticatedUser | None = None):
        return f"Admin result for {user_context.role if user_context else None}"

    monkeypatch.setattr(
        agent_orchestrator,
        "_RUNNERS",
        {
            "customer_operations": fake_runner,
            "business_intelligence": fake_runner,
            "devops": fake_runner,
        },
    )

    with TestClient(app) as admin_client:
        assert admin_client.post(
            "/auth/login",
            json={"email": "admin@example.com", "password": "admin-e2e-password-123"},
        ).status_code == 200
        assert admin_client.get("/auth/me").json()["role"] == "ADMIN"
        assert admin_client.get("/api/v1/business/monthly-sales").status_code == 200
        assert admin_client.get("/health/observability").status_code == 200

        job = admin_client.post(
            "/api/v1/agents/jobs",
            json={"question": "Correlate revenue, failed GitHub deployment and payment complaints together."},
        )
        assert job.status_code == 202
        finished = _wait_for_job(admin_client, job.json()["job_id"])
        assert finished["status"] == "completed"
        assert set(finished["result"]["collaborating_agents"]) == {
            "business_intelligence",
            "devops",
            "customer_operations",
        }


def test_generate_data_reseed_guard_protects_provisioned_users(monkeypatch):
    class FakeScalar:
        def __init__(self, val):
            self._val = val

        def scalar(self):
            return self._val

    class FakeConn:
        def __init__(self, users_regclass, user_count):
            self.users_regclass = users_regclass
            self.user_count = user_count

        def execute(self, stmt):
            sql = str(stmt)
            if "to_regclass" in sql:
                return FakeScalar(self.users_regclass)
            if "COUNT(*) FROM public.users" in sql:
                return FakeScalar(self.user_count)
            raise AssertionError(sql)

    monkeypatch.delenv("NEXUS_ALLOW_DESTRUCTIVE_RESEED", raising=False)
    # Safe when users table does not exist or has 0 rows
    assert_safe_to_reseed(FakeConn(None, 0))
    assert_safe_to_reseed(FakeConn("public.users", 0))

    # Blocks TRUNCATE when users has provisioned rows
    with pytest.raises(RuntimeError, match="Refusing to truncate customers"):
        assert_safe_to_reseed(FakeConn("public.users", 3))
