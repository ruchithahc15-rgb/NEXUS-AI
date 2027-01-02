
from contextlib import contextmanager
from typing import Any

from sqlalchemy import text

from database.config import engine


def _require_positive_customer_id(customer_id: Any) -> int:
    if not isinstance(customer_id, int) or isinstance(customer_id, bool) or customer_id <= 0:
        raise ValueError("A positive integer customer_id is required")
    return customer_id


def _validate_limit(limit: Any) -> int:
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        raise ValueError("limit must be an integer between 1 and 200")
    return limit


@contextmanager
def _scoped_customer_connection(customer_id: int):
    """Open a transaction with transaction-local app.current_customer_id set.

    Guarantees customer queries and the RLS identity setting execute on the
    same database connection and inside the same transaction.
    """
    cid = _require_positive_customer_id(customer_id)
    with engine.connect() as connection:
        with connection.begin():
            connection.execute(
                text("SELECT set_config('app.current_customer_id', :cid, true)"),
                {"cid": str(cid)},
            )
            yield connection, cid


# 1. Retrieve Unresolved Payment Complaints
def get_unresolved_payment_complaints():
    query = text("""
        SELECT
            st.ticket_id,
            st.customer_id,
            c.full_name AS customer_name,
            c.email,
            st.order_id,
            st.issue_type,
            st.priority,
            st.status,
            st.created_at,
            CURRENT_DATE - st.created_at::date AS days_unresolved,
            p.payment_status

        FROM support_tickets st

        JOIN customers c
            ON st.customer_id = c.customer_id

        LEFT JOIN payments p
            ON st.order_id = p.order_id

        WHERE st.status = 'open'
          AND st.issue_type = 'Payment Failure'

        ORDER BY st.created_at ASC
    """)

    with engine.connect() as connection:
        result = connection.execute(query)
        records = result.mappings().all()

    return {
        "status": "success",
        "total_unresolved_payment_complaints": len(records),
        "data": [
            {
                "ticket_id": row["ticket_id"],
                "customer_id": row["customer_id"],
                "customer_name": row["customer_name"],
                "email": row["email"],
                "order_id": row["order_id"],
                "issue_type": row["issue_type"],
                "priority": row["priority"],
                "status": row["status"],
                "created_at": str(row["created_at"]),
                "days_unresolved": row["days_unresolved"],
                "payment_status": row["payment_status"]
            }
            for row in records
        ]
    }


# 2. Customer Complaint Summary
def get_complaint_summary():
    with engine.connect() as connection:

        # Overall ticket summary
        summary_result = connection.execute(text("""
            SELECT
                COUNT(*) AS total_tickets,
                COUNT(*) FILTER (
                    WHERE status = 'open'
                ) AS unresolved_tickets,
                COUNT(*) FILTER (
                    WHERE status = 'resolved'
                ) AS resolved_tickets
            FROM support_tickets
        """))

        summary = summary_result.mappings().first()

        # Tickets grouped by priority
        priority_result = connection.execute(text("""
            SELECT
                priority,
                COUNT(*) AS ticket_count
            FROM support_tickets
            GROUP BY priority
            ORDER BY
                CASE priority
                    WHEN 'Critical' THEN 1
                    WHEN 'High' THEN 2
                    WHEN 'Medium' THEN 3
                    WHEN 'Low' THEN 4
                END
        """))

        priorities = priority_result.mappings().all()

        # Tickets grouped by issue type
        issue_result = connection.execute(text("""
            SELECT
                issue_type,
                COUNT(*) AS ticket_count
            FROM support_tickets
            GROUP BY issue_type
            ORDER BY ticket_count DESC
        """))

        issues = issue_result.mappings().all()

    return {
        "status": "success",
        "summary": {
            "total_tickets": summary["total_tickets"],
            "unresolved_tickets": summary["unresolved_tickets"],
            "resolved_tickets": summary["resolved_tickets"]
        },
        "by_priority": [
            {
                "priority": row["priority"],
                "ticket_count": row["ticket_count"]
            }
            for row in priorities
        ],
        "by_issue_type": [
            {
                "issue_type": row["issue_type"],
                "ticket_count": row["ticket_count"]
            }
            for row in issues
        ]
    }


# 3. Customer-Scoped Orders
def get_customer_orders(
    customer_id: int,
    *,
    order_id: int | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    safe_limit = _validate_limit(limit)
    if order_id is not None and (
        not isinstance(order_id, int) or isinstance(order_id, bool) or order_id <= 0
    ):
        raise ValueError("order_id must be a positive integer")

    query = text("""
        SELECT
            o.order_id,
            o.order_date,
            o.status,
            o.total_amount
        FROM public.orders o
        WHERE o.customer_id = :customer_id
          AND (:order_id IS NULL OR o.order_id = :order_id)
        ORDER BY o.order_date DESC, o.order_id DESC
        LIMIT :limit
    """)

    with _scoped_customer_connection(customer_id) as (connection, cid):
        records = connection.execute(
            query,
            {"customer_id": cid, "order_id": order_id, "limit": safe_limit},
        ).mappings().all()

    return {
        "status": "success",
        "total_orders": len(records),
        "data": [
            {
                "order_id": row["order_id"],
                "order_date": str(row["order_date"]),
                "status": row["status"],
                "total_amount": float(row["total_amount"]),
            }
            for row in records
        ],
    }


# 4. Customer-Scoped Payments
def get_customer_payments(
    customer_id: int,
    *,
    payment_id: int | None = None,
    order_id: int | None = None,
    payment_status: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    safe_limit = _validate_limit(limit)
    if payment_id is not None and (
        not isinstance(payment_id, int) or isinstance(payment_id, bool) or payment_id <= 0
    ):
        raise ValueError("payment_id must be a positive integer")
    if order_id is not None and (
        not isinstance(order_id, int) or isinstance(order_id, bool) or order_id <= 0
    ):
        raise ValueError("order_id must be a positive integer")
    status_filter = (payment_status or "").strip()

    query = text("""
        SELECT
            p.payment_id,
            p.order_id,
            p.payment_method,
            p.amount,
            p.payment_status,
            p.transaction_date
        FROM public.payments p
        JOIN public.orders o
            ON p.order_id = o.order_id
        WHERE o.customer_id = :customer_id
          AND (:payment_id IS NULL OR p.payment_id = :payment_id)
          AND (:order_id IS NULL OR p.order_id = :order_id)
          AND (:payment_status = '' OR LOWER(p.payment_status) = LOWER(:payment_status))
        ORDER BY p.transaction_date DESC, p.payment_id DESC
        LIMIT :limit
    """)

    with _scoped_customer_connection(customer_id) as (connection, cid):
        records = connection.execute(
            query,
            {
                "customer_id": cid,
                "payment_id": payment_id,
                "order_id": order_id,
                "payment_status": status_filter,
                "limit": safe_limit,
            },
        ).mappings().all()

    return {
        "status": "success",
        "total_payments": len(records),
        "data": [
            {
                "payment_id": row["payment_id"],
                "order_id": row["order_id"],
                "payment_method": row["payment_method"],
                "amount": float(row["amount"]),
                "payment_status": row["payment_status"],
                "transaction_date": str(row["transaction_date"]),
            }
            for row in records
        ],
    }


# 5. Customer-Scoped Support Complaints
def get_customer_complaints(
    customer_id: int,
    *,
    issue_type: str = "",
    status: str = "",
    priority: str = "",
    only_open_payment: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    safe_limit = _validate_limit(limit)
    issue_filter = (issue_type or "").strip()
    status_filter = (status or "").strip()
    priority_filter = (priority or "").strip()

    query = text("""
        SELECT
            st.ticket_id,
            st.order_id,
            st.issue_type,
            st.priority,
            st.status,
            st.created_at,
            st.resolved_at,
            CURRENT_DATE - st.created_at::date AS days_unresolved,
            p.payment_status
        FROM public.support_tickets st
        LEFT JOIN public.orders o
            ON st.order_id = o.order_id
           AND o.customer_id = :customer_id
        LEFT JOIN public.payments p
            ON o.order_id = p.order_id
        WHERE st.customer_id = :customer_id
          AND (:only_open_payment = FALSE OR (st.status = 'open' AND st.issue_type = 'Payment Failure'))
          AND (:issue_type = '' OR st.issue_type = :issue_type)
          AND (:status = '' OR st.status = :status)
          AND (:priority = '' OR st.priority = :priority)
        ORDER BY st.created_at DESC, st.ticket_id DESC
        LIMIT :limit
    """)

    with _scoped_customer_connection(customer_id) as (connection, cid):
        records = connection.execute(
            query,
            {
                "customer_id": cid,
                "only_open_payment": bool(only_open_payment),
                "issue_type": issue_filter,
                "status": status_filter,
                "priority": priority_filter,
                "limit": safe_limit,
            },
        ).mappings().all()

    return {
        "status": "success",
        "total_complaints": len(records),
        "data": [
            {
                "ticket_id": row["ticket_id"],
                "order_id": row["order_id"],
                "issue_type": row["issue_type"],
                "priority": row["priority"],
                "status": row["status"],
                "created_at": str(row["created_at"]),
                "resolved_at": str(row["resolved_at"]) if row["resolved_at"] is not None else None,
                "days_unresolved": row["days_unresolved"],
                "payment_status": row["payment_status"],
            }
            for row in records
        ],
    }


# 6. Customer-Scoped Complaint Summary
def get_customer_complaint_summary(customer_id: int) -> dict[str, Any]:
    with _scoped_customer_connection(customer_id) as (connection, cid):
        summary = connection.execute(
            text("""
                SELECT
                    COUNT(*) AS total_tickets,
                    COUNT(*) FILTER (WHERE status = 'open') AS unresolved_tickets,
                    COUNT(*) FILTER (WHERE status = 'resolved') AS resolved_tickets
                FROM public.support_tickets
                WHERE customer_id = :customer_id
            """),
            {"customer_id": cid},
        ).mappings().first()

        priorities = connection.execute(
            text("""
                SELECT priority, COUNT(*) AS ticket_count
                FROM public.support_tickets
                WHERE customer_id = :customer_id
                GROUP BY priority
                ORDER BY
                    CASE priority
                        WHEN 'Critical' THEN 1
                        WHEN 'High' THEN 2
                        WHEN 'Medium' THEN 3
                        WHEN 'Low' THEN 4
                    END
            """),
            {"customer_id": cid},
        ).mappings().all()

        issues = connection.execute(
            text("""
                SELECT issue_type, COUNT(*) AS ticket_count
                FROM public.support_tickets
                WHERE customer_id = :customer_id
                GROUP BY issue_type
                ORDER BY ticket_count DESC
            """),
            {"customer_id": cid},
        ).mappings().all()

    return {
        "status": "success",
        "summary": {
            "total_tickets": summary["total_tickets"],
            "unresolved_tickets": summary["unresolved_tickets"],
            "resolved_tickets": summary["resolved_tickets"],
        },
        "by_priority": [
            {"priority": row["priority"], "ticket_count": row["ticket_count"]}
            for row in priorities
        ],
        "by_issue_type": [
            {"issue_type": row["issue_type"], "ticket_count": row["ticket_count"]}
            for row in issues
        ],
    }
