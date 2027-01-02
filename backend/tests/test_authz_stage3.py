"""Stage 3 tests for role-based API authorization, customer data isolation, and job ownership."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend import dashboard_auth
from backend.agents import agent_orchestrator
from backend.agents.agent_orchestrator import AgentRunResult, run_agent_orchestrator
from backend.auth.models import AuthenticatedUser
from backend.main import app
from backend.services import customer_service


# ---------------------------------------------------------------------------
# In-memory fake DB for customer_service Stage 3 isolation tests
# ---------------------------------------------------------------------------


@dataclass
class FakeOrder:
    order_id: int
    customer_id: int
    order_date: str
    status: str
    total_amount: float


@dataclass
class FakePayment:
    payment_id: int
    order_id: int
    payment_method: str
    amount: float
    payment_status: str
    transaction_date: str


@dataclass
class FakeTicket:
    ticket_id: int
    customer_id: int
    order_id: int | None
    issue_type: str
    priority: str
    status: str
    created_at: str
    resolved_at: str | None
    days_unresolved: int


class FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> "FakeResult":
        return self

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def first(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class FakeCustomerDatabase:
    def __init__(self) -> None:
        self.orders = [
            FakeOrder(101, 1, "2026-10-01 10:00:00", "pending", 1500.00),
            FakeOrder(102, 1, "2026-10-02 11:00:00", "completed", 2500.00),
            FakeOrder(201, 2, "2026-10-03 12:00:00", "pending", 9999.00),
        ]
        self.payments = [
            FakePayment(1001, 101, "UPI", 1500.00, "failed", "2026-10-01 10:00:00"),
            FakePayment(1002, 102, "Credit Card", 2500.00, "success", "2026-10-02 11:00:00"),
            FakePayment(2001, 201, "UPI", 9999.00, "failed", "2026-10-03 12:00:00"),
        ]
        self.tickets = [
            FakeTicket(501, 1, 101, "Payment Failure", "High", "open", "2026-10-01 12:00:00", None, 5),
            FakeTicket(502, 1, 102, "Late Delivery", "Low", "resolved", "2026-10-02 12:00:00", "2026-10-04 12:00:00", 2),
            FakeTicket(601, 2, 201, "Payment Failure", "Critical", "open", "2026-10-03 13:00:00", None, 3),
        ]
        self.recorded_set_configs: list[tuple[str, bool]] = []

    def engine(self):
        db = self

        class FakeTx:
            def __init__(self, conn) -> None:
                self._conn = conn

            def __enter__(self):
                self._conn.in_tx = True
                return self

            def __exit__(self, exc_type, exc, tb):
                self._conn.current_customer_id = None
                self._conn.in_tx = False
                return False

        class FakeConnection:
            def __init__(self) -> None:
                self.current_customer_id: int | None = None
                self.in_tx: bool = False

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                self.current_customer_id = None
                return False

            def begin(self):
                return FakeTx(self)

            def execute(self, query, params: dict[str, Any] | None = None):
                sql = str(query)
                params = params or {}

                if "set_config('app.current_customer_id'" in sql:
                    assert self.in_tx is True
                    db.recorded_set_configs.append((str(params["cid"]), True))
                    self.current_customer_id = int(params["cid"])
                    return FakeResult([])

                # Verify RLS context matches query parameter on the same connection
                cid = self.current_customer_id
                assert cid is not None and cid == params.get("customer_id")

                if "FROM public.orders o" in sql and "FROM public.payments" not in sql:
                    order_id = params.get("order_id")
                    rows = [
                        {
                            "order_id": o.order_id,
                            "order_date": o.order_date,
                            "status": o.status,
                            "total_amount": o.total_amount,
                        }
                        for o in db.orders
                        if o.customer_id == cid and (order_id is None or o.order_id == order_id)
                    ]
                    return FakeResult(rows)

                if "FROM public.payments p" in sql:
                    order_by_id = {o.order_id: o for o in db.orders if o.customer_id == cid}
                    payment_id = params.get("payment_id")
                    order_id = params.get("order_id")
                    status_filter = (params.get("payment_status") or "").lower()
                    rows = [
                        {
                            "payment_id": p.payment_id,
                            "order_id": p.order_id,
                            "payment_method": p.payment_method,
                            "amount": p.amount,
                            "payment_status": p.payment_status,
                            "transaction_date": p.transaction_date,
                        }
                        for p in db.payments
                        if p.order_id in order_by_id
                        and (payment_id is None or p.payment_id == payment_id)
                        and (order_id is None or p.order_id == order_id)
                        and (not status_filter or p.payment_status.lower() == status_filter)
                    ]
                    return FakeResult(rows)

                if "FROM public.support_tickets st" in sql:
                    only_open_payment = bool(params.get("only_open_payment"))
                    issue_type = params.get("issue_type") or ""
                    status_f = params.get("status") or ""
                    priority_f = params.get("priority") or ""
                    pay_by_order = {p.order_id: p.payment_status for p in db.payments}
                    rows = [
                        {
                            "ticket_id": t.ticket_id,
                            "order_id": t.order_id,
                            "issue_type": t.issue_type,
                            "priority": t.priority,
                            "status": t.status,
                            "created_at": t.created_at,
                            "resolved_at": t.resolved_at,
                            "days_unresolved": t.days_unresolved,
                            "payment_status": pay_by_order.get(t.order_id) if t.order_id else None,
                        }
                        for t in db.tickets
                        if t.customer_id == cid
                        and (not only_open_payment or (t.status == "open" and t.issue_type == "Payment Failure"))
                        and (not issue_type or t.issue_type == issue_type)
                        and (not status_f or t.status == status_f)
                        and (not priority_f or t.priority == priority_f)
                    ]
                    return FakeResult(rows)

                if "COUNT(*) AS total_tickets" in sql:
                    cust_tickets = [t for t in db.tickets if t.customer_id == cid]
                    return FakeResult([
                        {
                            "total_tickets": len(cust_tickets),
                            "unresolved_tickets": sum(1 for t in cust_tickets if t.status == "open"),
                            "resolved_tickets": sum(1 for t in cust_tickets if t.status == "resolved"),
                        }
                    ])

                if "GROUP BY priority" in sql:
                    cust_tickets = [t for t in db.tickets if t.customer_id == cid]
                    counts: dict[str, int] = {}
                    for t in cust_tickets:
                        counts[t.priority] = counts.get(t.priority, 0) + 1
                    return FakeResult([{"priority": k, "ticket_count": v} for k, v in counts.items()])

                if "GROUP BY issue_type" in sql:
                    cust_tickets = [t for t in db.tickets if t.customer_id == cid]
                    counts_i: dict[str, int] = {}
                    for t in cust_tickets:
                        counts_i[t.issue_type] = counts_i.get(t.issue_type, 0) + 1
                    return FakeResult([{"issue_type": k, "ticket_count": v} for k, v in counts_i.items()])

                raise AssertionError(f"Unexpected SQL in FakeCustomerDatabase: {sql}")

        class FakeEngine:
            def connect(self):
                return FakeConnection()

        return FakeEngine()


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------


ADMIN_USER = AuthenticatedUser(user_id=1, email="admin@example.com", role="ADMIN", customer_id=None)
CUSTOMER_1 = AuthenticatedUser(user_id=10, email="cust1@example.com", role="CUSTOMER", customer_id=1)
CUSTOMER_2 = AuthenticatedUser(user_id=20, email="cust2@example.com", role="CUSTOMER", customer_id=2)


@pytest.fixture
def auth_as(monkeypatch):
    state: dict[str, AuthenticatedUser | None] = {"user": None}

    def fake_get_authenticated_user(request):
        user = state["user"]
        request.state.user = user
        request.state._nexus_auth_resolved = True
        return user

    monkeypatch.setattr("backend.main.get_authenticated_user", fake_get_authenticated_user)
    monkeypatch.setattr("backend.dashboard_auth.get_authenticated_user", fake_get_authenticated_user)
    monkeypatch.setattr("backend.main.authenticated", lambda req: fake_get_authenticated_user(req) is not None)

    def _set_user(user: AuthenticatedUser | None):
        state["user"] = user

    return _set_user


@pytest.fixture
def fake_customer_db(monkeypatch):
    db = FakeCustomerDatabase()
    monkeypatch.setattr(customer_service, "engine", db.engine())
    return db


# ---------------------------------------------------------------------------
# 1. Role-based API authorization (ADMIN vs CUSTOMER vs Unauthenticated)
# ---------------------------------------------------------------------------


def test_admin_can_access_global_analytics_observability_and_all_three_agents(auth_as, monkeypatch):
    auth_as(ADMIN_USER)
    monkeypatch.setattr(
        "backend.services.business_service.get_monthly_sales_data",
        lambda: {"status": "success", "total_months": 1, "data": []},
    )
    monkeypatch.setattr(
        "backend.services.customer_service.get_unresolved_payment_complaints",
        lambda: {"status": "success", "total_unresolved_payment_complaints": 2, "data": [{"ticket_id": 501}, {"ticket_id": 601}]},
    )
    monkeypatch.setattr(
        "backend.services.customer_service.get_complaint_summary",
        lambda: {"status": "success", "summary": {"total_tickets": 3}},
    )

    with TestClient(app) as client:
        assert client.get("/api/v1/business/monthly-sales").status_code == 200
        assert client.get("/health/observability").status_code == 200
        assert client.get("/api/v1/customers/unresolved-payment-complaints").json()["total_unresolved_payment_complaints"] == 2
        assert client.get("/api/v1/customers/complaint-summary").json()["summary"]["total_tickets"] == 3
        # /me/* endpoints require CUSTOMER role with customer_id
        assert client.get("/api/v1/customers/me/orders").status_code == 403

    # Admin can invoke all three agents + multi-agent collaboration via orchestrator
    async def run_all():
        async def fake_bi(q): return "BI evidence"
        async def fake_do(q): return "DevOps evidence"
        async def fake_co(q): return "CO evidence"
        monkeypatch.setattr(
            agent_orchestrator,
            "_RUNNERS",
            {
                "business_intelligence": fake_bi,
                "devops": fake_do,
                "customer_operations": fake_co,
            },
        )
        r_bi = await run_agent_orchestrator("Why did revenue drop?", user_context=ADMIN_USER)
        r_do = await run_agent_orchestrator("Investigate failed GitHub deployment.", user_context=ADMIN_USER)
        r_co = await run_agent_orchestrator("Find unresolved payment complaints.", user_context=ADMIN_USER)
        r_multi = await run_agent_orchestrator(
            "Correlate revenue, failed GitHub deployment and payment complaints together.",
            user_context=ADMIN_USER,
        )
        return r_bi, r_do, r_co, r_multi

    r_bi, r_do, r_co, r_multi = asyncio.run(run_all())
    assert (r_bi.status, r_bi.agent) == ("completed", "business_intelligence")
    assert (r_do.status, r_do.agent) == ("completed", "devops")
    assert (r_co.status, r_co.agent) == ("completed", "customer_operations")
    assert r_multi.status == "completed"
    assert set(r_multi.collaborating_agents) == {"business_intelligence", "devops", "customer_operations"}


def test_customer_denied_on_bi_devops_and_observability(auth_as, monkeypatch):
    auth_as(CUSTOMER_1)
    with TestClient(app) as client:
        for bi_path in (
            "/api/v1/business/monthly-sales",
            "/api/v1/business/revenue-comparison?from_month=2026-09&to_month=2026-10",
            "/api/v1/business/payment-failure-analysis",
            "/api/v1/business/product-revenue-analysis",
            "/api/v1/business/regional-revenue-analysis",
        ):
            assert client.get(bi_path).status_code == 403

        assert client.get("/health/observability").status_code == 403
        assert client.get("/api/v1/database/health").status_code == 403

    # Orchestrator blocks CUSTOMER from BI, DevOps, and multi-agent collaboration BEFORE running any runner
    called: list[str] = []

    async def should_not_run(q):
        called.append(q)
        return "SHOULD NOT RUN"

    async def run_denied():
        monkeypatch.setattr(
            agent_orchestrator,
            "_RUNNERS",
            {
                "business_intelligence": should_not_run,
                "devops": should_not_run,
                "customer_operations": should_not_run,
            },
        )
        res_bi = await run_agent_orchestrator("What was monthly sales revenue?", user_context=CUSTOMER_1)
        res_do = await run_agent_orchestrator("Investigate failed GitHub deployment.", user_context=CUSTOMER_1)
        res_multi = await run_agent_orchestrator(
            "Correlate revenue and unresolved payment complaints together.",
            user_context=CUSTOMER_1,
        )
        return res_bi, res_do, res_multi

    res_bi, res_do, res_multi = asyncio.run(run_denied())
    assert called == []
    for res in (res_bi, res_do, res_multi):
        assert res.status == "invalid"
        assert res.error_category == "permission_or_authentication"


def test_unauthenticated_access_rejected_across_protected_endpoints(auth_as):
    auth_as(None)
    with TestClient(app) as client:
        for path in (
            "/api/v1/customers/me/orders",
            "/api/v1/customers/me/payments",
            "/api/v1/customers/me/complaints",
            "/api/v1/customers/unresolved-payment-complaints",
            "/api/v1/customers/complaint-summary",
            "/api/v1/business/monthly-sales",
            "/health/observability",
            "/api/v1/database/health",
        ):
            assert client.get(path).status_code == 401
        assert client.post("/api/v1/agents/jobs", json={"question": "Find payment complaints"}).status_code == 401


# ---------------------------------------------------------------------------
# 2. Customer data isolation & cross-customer denial
# ---------------------------------------------------------------------------


def test_customer_access_own_records_and_cross_customer_denial(auth_as, fake_customer_db):
    with TestClient(app) as client:
        # Customer 1 sees only Customer 1's orders, payments, and complaints
        auth_as(CUSTOMER_1)

        orders_resp = client.get("/api/v1/customers/me/orders")
        assert orders_resp.status_code == 200
        assert [o["order_id"] for o in orders_resp.json()["data"]] == [101, 102]

        # Trying to fetch Customer 2's order_id=201 returns empty list (no cross-customer leak)
        foreign_order = client.get("/api/v1/customers/me/orders?order_id=201")
        assert foreign_order.status_code == 200
        assert foreign_order.json()["data"] == []

        payments_resp = client.get("/api/v1/customers/me/payments")
        assert payments_resp.status_code == 200
        assert [p["payment_id"] for p in payments_resp.json()["data"]] == [1001, 1002]

        # Trying to fetch Customer 2's payment_id=2001 returns empty list
        foreign_payment = client.get("/api/v1/customers/me/payments?payment_id=2001")
        assert foreign_payment.status_code == 200
        assert foreign_payment.json()["data"] == []

        complaints_resp = client.get("/api/v1/customers/me/complaints")
        assert complaints_resp.status_code == 200
        assert [t["ticket_id"] for t in complaints_resp.json()["data"]] == [501, 502]

        unresolved_resp = client.get("/api/v1/customers/unresolved-payment-complaints")
        assert unresolved_resp.status_code == 200
        assert [t["ticket_id"] for t in unresolved_resp.json()["data"]] == [501]

        summary_resp = client.get("/api/v1/customers/complaint-summary")
        assert summary_resp.status_code == 200
        assert summary_resp.json()["summary"] == {
            "total_tickets": 2,
            "unresolved_tickets": 1,
            "resolved_tickets": 1,
        }

        # Customer 2 sees only Customer 2's records
        auth_as(CUSTOMER_2)
        c2_orders = client.get("/api/v1/customers/me/orders").json()["data"]
        c2_payments = client.get("/api/v1/customers/me/payments").json()["data"]
        c2_complaints = client.get("/api/v1/customers/me/complaints").json()["data"]
        assert [o["order_id"] for o in c2_orders] == [201]
        assert [p["payment_id"] for p in c2_payments] == [2001]
        assert [t["ticket_id"] for t in c2_complaints] == [601]

    # Verify transaction-local set_config('app.current_customer_id', ..., true) ran every time
    assert ("1", True) in fake_customer_db.recorded_set_configs
    assert ("2", True) in fake_customer_db.recorded_set_configs


# ---------------------------------------------------------------------------
# 3. Agent job ownership & cross-user job IDOR denial
# ---------------------------------------------------------------------------


def test_agent_job_ownership_and_cross_user_404(auth_as, monkeypatch):
    async def fake_runner(question):
        await asyncio.sleep(0.02)
        return "customer scoped placeholder"

    monkeypatch.setattr(
        agent_orchestrator,
        "_RUNNERS",
        {
            "business_intelligence": fake_runner,
            "devops": fake_runner,
            "customer_operations": fake_runner,
        },
    )

    with TestClient(app) as client:
        # Customer 1 submits a Customer Operations job
        auth_as(CUSTOMER_1)
        submit_resp = client.post(
            "/api/v1/agents/jobs",
            json={"question": "Find unresolved payment complaints"},
        )
        assert submit_resp.status_code == 202
        job_id = submit_resp.json()["job_id"]

        # Customer 1 can read own job
        own_get = client.get(f"/api/v1/agents/jobs/{job_id}")
        assert own_get.status_code == 200
        assert "owner_user_id" not in own_get.json()

        # Customer 2 gets 404 on GET and DELETE (cannot enumerate or cancel Customer 1's job)
        auth_as(CUSTOMER_2)
        assert client.get(f"/api/v1/agents/jobs/{job_id}").status_code == 404
        assert client.delete(f"/api/v1/agents/jobs/{job_id}").status_code == 404

        # Admin retains authorized global job access
        auth_as(ADMIN_USER)
        assert client.get(f"/api/v1/agents/jobs/{job_id}").status_code == 200

        # Customer 1 can cancel own job (or get 404 if already finished; submit a fresh slow job to test cancel)
        auth_as(CUSTOMER_1)
        started = asyncio.Event()

        async def slow_runner(question):
            started.set()
            await asyncio.sleep(5)
            return "done"

        monkeypatch.setattr(
            agent_orchestrator,
            "_RUNNERS",
            {**agent_orchestrator._RUNNERS, "customer_operations": slow_runner},
        )
        slow_resp = client.post(
            "/api/v1/agents/jobs",
            json={"question": "Find unresolved payment complaints"},
        )
        slow_job_id = slow_resp.json()["job_id"]
        assert client.delete(f"/api/v1/agents/jobs/{slow_job_id}").status_code == 200


# ---------------------------------------------------------------------------
# 4. Missing/invalid customer identity & identity injection rejection
# ---------------------------------------------------------------------------


def test_missing_or_invalid_customer_identity_fails_closed(monkeypatch):
    # Invalid customer_id values in customer_service must fail closed
    for bad_id in (0, -1, True, False, None, "1"):
        with pytest.raises(ValueError):
            customer_service.get_customer_orders(bad_id)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            customer_service.get_customer_payments(bad_id)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            customer_service.get_customer_complaints(bad_id)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            customer_service.get_customer_complaint_summary(bad_id)  # type: ignore[arg-type]

    # Tampered AuthenticatedUser-like object with CUSTOMER role & customer_id=None fails closed in orchestrator
    bad_user = type("TamperedUser", (), {"user_id": 99, "email": "x@example.com", "role": "CUSTOMER", "customer_id": None})()
    res = asyncio.run(run_agent_orchestrator("Find unresolved payment complaints", user_context=bad_user))  # type: ignore[arg-type]
    assert res.status == "invalid"
    assert res.error_category == "permission_or_authentication"


def test_rejects_client_supplied_identity_injection_in_body_and_query(auth_as):
    auth_as(CUSTOMER_1)
    with TestClient(app) as client:
        # Body injection on /api/v1/agents/jobs
        for injected in (
            {"customer_id": 2},
            {"user_id": 1},
            {"role": "ADMIN"},
            {"email": "admin@example.com"},
        ):
            resp = client.post(
                "/api/v1/agents/jobs",
                json={"question": "Find payment complaints", **injected},
            )
            assert resp.status_code == 422

        # Query-string injection on /api/v1/customers/* and /api/v1/agents/jobs
        for param in ("customer_id=2", "user_id=1", "role=ADMIN", "email=other@example.com"):
            assert client.get(f"/api/v1/customers/me/orders?{param}").status_code == 422
            assert client.get(f"/api/v1/customers/me/payments?{param}").status_code == 422
            assert client.get(f"/api/v1/customers/me/complaints?{param}").status_code == 422
            assert client.get(f"/api/v1/customers/unresolved-payment-complaints?{param}").status_code == 422
            assert client.get(f"/api/v1/customers/complaint-summary?{param}").status_code == 422
            assert client.post(f"/api/v1/agents/jobs?{param}", json={"question": "Find payment complaints"}).status_code == 422
