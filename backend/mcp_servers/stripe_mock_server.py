import json
import logging
import os

from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import text

from backend.auth.scope_token import ScopeTokenError, verify_scope_token


# --------------------------------------------------
# 1. DATABASE & SCOPE CONFIGURATION
# --------------------------------------------------

load_dotenv(override=False)

_MCP_MODE = (os.getenv("NEXUS_MCP_MODE", "admin") or "admin").strip().casefold()
if _MCP_MODE not in {"admin", "customer"}:
    raise RuntimeError(f"Unsupported NEXUS_MCP_MODE: {_MCP_MODE!r}")

if _MCP_MODE == "customer":
    _customer_db_password = os.getenv("NEXUS_CUSTOMER_MCP_DB_PASSWORD")
    if not _customer_db_password:
        raise RuntimeError("NEXUS_CUSTOMER_MCP_DB_PASSWORD is not configured.")
    verify_scope_token(os.getenv("NEXUS_MCP_SCOPE_TOKEN"), expected_role="CUSTOMER")
    os.environ["NEXUS_DB_PASSWORD"] = _customer_db_password
    os.environ["NEXUS_DB_USERNAME"] = (
        os.getenv("NEXUS_CUSTOMER_MCP_DB_USERNAME", "nexus_customer_reader").strip()
        or "nexus_customer_reader"
    )
else:
    _mcp_db_password = os.getenv("NEXUS_MCP_DB_PASSWORD")
    if not _mcp_db_password:
        raise RuntimeError("NEXUS_MCP_DB_PASSWORD is not configured.")
    _raw_admin_token = os.getenv("NEXUS_MCP_SCOPE_TOKEN")
    if _raw_admin_token:
        verify_scope_token(_raw_admin_token, expected_role="ADMIN")
    os.environ["NEXUS_DB_PASSWORD"] = _mcp_db_password
    os.environ["NEXUS_DB_USERNAME"] = "nexus_mcp_reader"


# --------------------------------------------------
# 2. MCP SERVER
# --------------------------------------------------

mcp = MCPServer("NEXUS Mock Stripe Server")


# --------------------------------------------------
# 3. DATABASE QUERY & SCOPE HELPERS
# --------------------------------------------------

def _require_scoped_customer_id() -> int:
    """Re-verify the signed scope token on every customer tool call (fail-closed)."""
    if _MCP_MODE != "customer":
        raise ToolError("Customer-scoped tool is not available in this mode.")
    try:
        identity = verify_scope_token(
            os.getenv("NEXUS_MCP_SCOPE_TOKEN"),
            expected_role="CUSTOMER",
        )
    except ScopeTokenError as error:
        raise ToolError("Customer authorization scope is invalid or expired.") from error
    if identity.customer_id is None or identity.customer_id <= 0:
        raise ToolError("Customer authorization scope is missing customer_id.")
    return identity.customer_id


def execute_query(query, parameters=None):
    """Execute a read-only PostgreSQL query."""
    from database.config import engine

    try:
        with engine.connect() as connection:
            result = connection.execute(text(query), parameters or {})
            return [dict(row) for row in result.mappings().all()]
    except Exception as error:
        logging.exception("Mock Stripe database query failed")
        raise ToolError(
            "Payment data retrieval failed. Please try again later."
        ) from error


def execute_scoped_customer_query(query, parameters=None):
    """Execute a customer-scoped query with transaction-local RLS identity."""
    from database.config import engine

    customer_id = _require_scoped_customer_id()
    params = dict(parameters or {})
    params["customer_id"] = customer_id

    try:
        with engine.connect() as connection:
            with connection.begin():
                connection.execute(
                    text("SELECT set_config('app.current_customer_id', :cid, true)"),
                    {"cid": str(customer_id)},
                )
                result = connection.execute(text(query), params)
                return [dict(row) for row in result.mappings().all()]
    except ToolError:
        raise
    except Exception as error:
        logging.exception("Scoped Mock Stripe database query failed")
        raise ToolError(
            "Payment data retrieval failed. Please try again later."
        ) from error


def serialize_result(result):
    """Convert results into JSON."""
    return json.dumps(result, default=str)


def validate_limit(limit):
    """Validate result limits."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ToolError("Limit must be between 1 and 200.")


# --------------------------------------------------
# 4. ADMIN MODE TOOLS (Unchanged global read-only access)
# --------------------------------------------------

if _MCP_MODE == "admin":

    @mcp.tool()
    def get_payment_records(
        payment_status: str = "",
        payment_method: str = "",
        limit: int = 50,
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
            WHERE (:payment_status = '' OR payment_status = :payment_status)
              AND (:payment_method = '' OR payment_method = :payment_method)
            ORDER BY transaction_date DESC
            LIMIT :limit
        """
        result = execute_query(
            query,
            {
                "payment_status": payment_status,
                "payment_method": payment_method,
                "limit": limit,
            },
        )
        return serialize_result(result)

    @mcp.tool()
    def get_payment_details(payment_id: int = 0, order_id: int = 0) -> str:
        """Retrieve payment details using a payment ID or order ID."""
        if payment_id <= 0 and order_id <= 0:
            raise ToolError("Provide a valid payment ID or order ID.")
        if payment_id > 0 and order_id > 0:
            raise ToolError("Provide either payment ID or order ID, not both.")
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
            {"payment_id": payment_id, "order_id": order_id},
        )
        return serialize_result(result)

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
        return serialize_result(execute_query(query))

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
        return serialize_result(execute_query(query))

    @mcp.tool()
    def get_support_tickets(
        issue_type: str = "",
        status: str = "",
        priority: str = "",
        limit: int = 50,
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
            WHERE (:issue_type = '' OR issue_type = :issue_type)
              AND (:status = '' OR status = :status)
              AND (:priority = '' OR priority = :priority)
            ORDER BY created_at DESC
            LIMIT :limit
        """
        result = execute_query(
            query,
            {
                "issue_type": issue_type,
                "status": status,
                "priority": priority,
                "limit": limit,
            },
        )
        return serialize_result(result)

    @mcp.tool()
    def get_payment_related_complaints(limit: int = 50) -> str:
        """Retrieve payment-related support tickets, including tickets linked to failed payments."""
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
                LOWER(COALESCE(st.issue_type, '')) LIKE '%payment%'
                OR EXISTS (
                    SELECT 1
                    FROM payments p
                    WHERE p.order_id = st.order_id
                      AND LOWER(p.payment_status) = 'failed'
                )
            ORDER BY st.created_at DESC
            LIMIT :limit
        """
        return serialize_result(execute_query(query, {"limit": limit}))

    @mcp.tool()
    def get_payment_issue_overview() -> str:
        """Get a combined overview of payment statuses and support ticket issues."""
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
        overview = {
            "payment_summary": execute_query(payment_query),
            "support_ticket_summary": execute_query(ticket_query),
        }
        return serialize_result(overview)

else:

    # --------------------------------------------------
    # 5. CUSTOMER MODE TOOLS (Strictly scoped + RLS)
    # --------------------------------------------------

    @mcp.tool()
    def get_payment_records(
        payment_status: str = "",
        payment_method: str = "",
        limit: int = 50,
    ) -> str:
        """Retrieve payment records belonging strictly to the authenticated customer."""
        validate_limit(limit)
        query = """
            SELECT
                p.payment_id,
                p.order_id,
                p.payment_method,
                p.amount,
                p.payment_status,
                p.transaction_date
            FROM public.payments p
            JOIN public.orders o
                ON o.order_id = p.order_id
            WHERE o.customer_id = :customer_id
              AND (:payment_status = '' OR LOWER(p.payment_status) = LOWER(:payment_status))
              AND (:payment_method = '' OR LOWER(p.payment_method) = LOWER(:payment_method))
            ORDER BY p.transaction_date DESC, p.payment_id DESC
            LIMIT :limit
        """
        result = execute_scoped_customer_query(
            query,
            {
                "payment_status": (payment_status or "").strip(),
                "payment_method": (payment_method or "").strip(),
                "limit": limit,
            },
        )
        return serialize_result(result)

    @mcp.tool()
    def get_payment_details(payment_id: int = 0, order_id: int = 0) -> str:
        """Retrieve payment details for the authenticated customer by payment or order ID."""
        if (
            isinstance(payment_id, bool)
            or not isinstance(payment_id, int)
            or isinstance(order_id, bool)
            or not isinstance(order_id, int)
        ):
            raise ToolError("Provide a valid integer payment ID or order ID.")
        if payment_id <= 0 and order_id <= 0:
            raise ToolError("Provide a valid payment ID or order ID.")
        if payment_id > 0 and order_id > 0:
            raise ToolError("Provide either payment ID or order ID, not both.")
        query = """
            SELECT
                p.payment_id,
                p.order_id,
                p.payment_method,
                p.amount,
                p.payment_status,
                p.transaction_date
            FROM public.payments p
            JOIN public.orders o
                ON o.order_id = p.order_id
            WHERE o.customer_id = :customer_id
              AND (:payment_id = 0 OR p.payment_id = :payment_id)
              AND (:order_id = 0 OR p.order_id = :order_id)
            ORDER BY p.transaction_date DESC, p.payment_id DESC
        """
        result = execute_scoped_customer_query(
            query,
            {"payment_id": payment_id, "order_id": order_id},
        )
        return serialize_result(result)

    @mcp.tool()
    def get_support_tickets(
        issue_type: str = "",
        status: str = "",
        priority: str = "",
        limit: int = 50,
    ) -> str:
        """Retrieve support tickets belonging strictly to the authenticated customer."""
        validate_limit(limit)
        query = """
            SELECT
                ticket_id,
                order_id,
                issue_type,
                priority,
                status,
                created_at,
                resolved_at
            FROM public.support_tickets
            WHERE customer_id = :customer_id
              AND (:issue_type = '' OR issue_type = :issue_type)
              AND (:status = '' OR status = :status)
              AND (:priority = '' OR priority = :priority)
            ORDER BY created_at DESC, ticket_id DESC
            LIMIT :limit
        """
        result = execute_scoped_customer_query(
            query,
            {
                "issue_type": (issue_type or "").strip(),
                "status": (status or "").strip(),
                "priority": (priority or "").strip(),
                "limit": limit,
            },
        )
        return serialize_result(result)

    @mcp.tool()
    def get_payment_related_complaints(limit: int = 50) -> str:
        """Retrieve payment-related support tickets belonging to the authenticated customer."""
        validate_limit(limit)
        query = """
            SELECT
                st.ticket_id,
                st.order_id,
                st.issue_type,
                st.priority,
                st.status,
                st.created_at,
                st.resolved_at
            FROM public.support_tickets st
            WHERE st.customer_id = :customer_id
              AND (
                  LOWER(COALESCE(st.issue_type, '')) LIKE '%payment%'
                  OR EXISTS (
                      SELECT 1
                      FROM public.payments p
                      JOIN public.orders o
                          ON o.order_id = p.order_id
                      WHERE p.order_id = st.order_id
                        AND o.customer_id = :customer_id
                        AND LOWER(p.payment_status) = 'failed'
                  )
              )
            ORDER BY st.created_at DESC, st.ticket_id DESC
            LIMIT :limit
        """
        return serialize_result(execute_scoped_customer_query(query, {"limit": limit}))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    mcp.run()
