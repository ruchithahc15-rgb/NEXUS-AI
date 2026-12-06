
import json
import logging
import os

from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import text


# --------------------------------------------------
# 1. DATABASE CONFIGURATION
# --------------------------------------------------

load_dotenv()

mcp_db_password = os.getenv("NEXUS_MCP_DB_PASSWORD")

if not mcp_db_password:
    raise RuntimeError(
        "NEXUS_MCP_DB_PASSWORD is not configured."
    )

# Use the read-only PostgreSQL account
os.environ["NEXUS_DB_PASSWORD"] = mcp_db_password
os.environ["NEXUS_DB_USERNAME"] = "nexus_mcp_reader"


# --------------------------------------------------
# 2. MCP SERVER
# --------------------------------------------------

mcp = MCPServer("NEXUS Mock Stripe Server")


# --------------------------------------------------
# 3. DATABASE QUERY HELPER
# --------------------------------------------------

def execute_query(query, parameters=None):
    """Execute a read-only PostgreSQL query."""

    from database.config import engine

    try:
        with engine.connect() as connection:
            result = connection.execute(
                text(query),
                parameters or {}
            )

            return [
                dict(row)
                for row in result.mappings().all()
            ]

    except Exception as error:
        logging.exception(
            "Mock Stripe database query failed"
        )

        raise ToolError(
            "Payment data retrieval failed. Please try again later."
        ) from error


def serialize_result(result):
    """Convert results into JSON."""

    return json.dumps(result, default=str)


def validate_limit(limit):
    """Validate result limits."""

    if not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ToolError(
            "Limit must be between 1 and 200."
        )


# --------------------------------------------------
# 4. PAYMENT RECORDS
# --------------------------------------------------

@mcp.tool()
def get_payment_records(
    payment_status: str = "",
    payment_method: str = "",
    limit: int = 50
) -> str:
    """Retrieve payment records with optional filters."""

    validate_limit(limit)

    query = """
        SELECT
            payment_id,
            order_id,
            payment_method,
            amount,
            payment_status,
            transaction_date
        FROM payments
        WHERE (:payment_status = ''
               OR payment_status = :payment_status)
          AND (:payment_method = ''
               OR payment_method = :payment_method)
        ORDER BY transaction_date DESC
        LIMIT :limit
    """

    result = execute_query(
        query,
        {
            "payment_status": payment_status,
            "payment_method": payment_method,
            "limit": limit
        }
    )

    return serialize_result(result)


# --------------------------------------------------
# 5. PAYMENT DETAILS
# --------------------------------------------------

@mcp.tool()
def get_payment_details(
    payment_id: int = 0,
    order_id: int = 0
) -> str:
    """Retrieve payment details using a payment ID or order ID."""

    if payment_id <= 0 and order_id <= 0:
        raise ToolError(
            "Provide a valid payment ID or order ID."
        )

    if payment_id > 0 and order_id > 0:
        raise ToolError(
            "Provide either payment ID or order ID, not both."
        )

    query = """
        SELECT
            payment_id,
            order_id,
            payment_method,
            amount,
            payment_status,
            transaction_date
        FROM payments
        WHERE (:payment_id = 0 OR payment_id = :payment_id)
          AND (:order_id = 0 OR order_id = :order_id)
        ORDER BY transaction_date DESC
    """

    result = execute_query(
        query,
        {
            "payment_id": payment_id,
            "order_id": order_id
        }
    )

    return serialize_result(result)


# --------------------------------------------------
# 6. PAYMENT SUMMARY
# --------------------------------------------------

@mcp.tool()
def get_payment_summary() -> str:
    """Get payment counts and amounts grouped by payment status."""

    query = """
        SELECT
            payment_status,
            COUNT(*) AS total_payments,
            SUM(amount) AS total_amount,
            AVG(amount) AS average_amount
        FROM payments
        GROUP BY payment_status
        ORDER BY total_payments DESC
    """

    result = execute_query(query)

    return serialize_result(result)


# --------------------------------------------------
# 7. PAYMENT FAILURE ANALYSIS
# --------------------------------------------------

@mcp.tool()
def get_payment_failure_analysis() -> str:
    """Analyze failed payments by payment method."""

    query = """
        SELECT
            payment_method,
            COUNT(*) AS failed_payment_count,
            SUM(amount) AS failed_amount
        FROM payments
        WHERE LOWER(payment_status) = 'failed'
        GROUP BY payment_method
        ORDER BY failed_payment_count DESC
    """

    result = execute_query(query)

    return serialize_result(result)


# --------------------------------------------------
# 8. SUPPORT TICKETS
# --------------------------------------------------

@mcp.tool()
def get_support_tickets(
    issue_type: str = "",
    status: str = "",
    priority: str = "",
    limit: int = 50
) -> str:
    """Retrieve support tickets across all issue types."""

    validate_limit(limit)

    query = """
        SELECT
            ticket_id,
            customer_id,
            order_id,
            issue_type,
            priority,
            status,
            created_at,
            resolved_at
        FROM support_tickets
        WHERE (:issue_type = ''
               OR issue_type = :issue_type)
          AND (:status = ''
               OR status = :status)
          AND (:priority = ''
               OR priority = :priority)
        ORDER BY created_at DESC
        LIMIT :limit
    """

    result = execute_query(
        query,
        {
            "issue_type": issue_type,
            "status": status,
            "priority": priority,
            "limit": limit
        }
    )

    return serialize_result(result)


# --------------------------------------------------
# 9. PAYMENT-RELATED COMPLAINTS
# --------------------------------------------------

@mcp.tool()
def get_payment_related_complaints(
    limit: int = 50
) -> str:
    """
    Retrieve payment-related support tickets,
    including tickets linked to failed payments.
    """

    validate_limit(limit)

    query = """
        SELECT
            st.ticket_id,
            st.customer_id,
            st.order_id,
            st.issue_type,
            st.priority,
            st.status,
            st.created_at,
            st.resolved_at
        FROM support_tickets st
        WHERE
            LOWER(COALESCE(st.issue_type, ''))
                LIKE '%payment%'
            OR EXISTS (
                SELECT 1
                FROM payments p
                WHERE p.order_id = st.order_id
                  AND LOWER(p.payment_status) = 'failed'
            )
        ORDER BY st.created_at DESC
        LIMIT :limit
    """

    result = execute_query(
        query,
        {"limit": limit}
    )

    return serialize_result(result)


# --------------------------------------------------
# 10. COMBINED PAYMENT AND SUPPORT OVERVIEW
# --------------------------------------------------

@mcp.tool()
def get_payment_issue_overview() -> str:
    """
    Get a combined overview of payment statuses
    and support ticket issues.
    """

    payment_query = """
        SELECT
            payment_status,
            COUNT(*) AS total_payments,
            SUM(amount) AS total_amount
        FROM payments
        GROUP BY payment_status
        ORDER BY total_payments DESC
    """

    ticket_query = """
        SELECT
            issue_type,
            status,
            COUNT(*) AS total_tickets
        FROM support_tickets
        GROUP BY issue_type, status
        ORDER BY issue_type, status
    """

    payment_summary = execute_query(payment_query)
    ticket_summary = execute_query(ticket_query)

    overview = {
        "payment_summary": payment_summary,
        "support_ticket_summary": ticket_summary
    }

    return serialize_result(overview)


# --------------------------------------------------
# 11. START MCP SERVER
# --------------------------------------------------

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    mcp.run()
