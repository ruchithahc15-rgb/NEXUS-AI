import json
import logging
import os
import re

from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from backend.auth.scope_token import ScopeTokenError, verify_scope_token


# Load credentials from the project .env file only when not already supplied
# by the parent MCPClientManager allowlisted subprocess environment.
load_dotenv(override=False)

_MCP_MODE = (os.getenv("NEXUS_MCP_MODE", "admin") or "admin").strip().casefold()
if _MCP_MODE not in {"admin", "customer"}:
    raise RuntimeError(f"Unsupported NEXUS_MCP_MODE: {_MCP_MODE!r}")

if _MCP_MODE == "customer":
    _customer_db_password = os.getenv("NEXUS_CUSTOMER_MCP_DB_PASSWORD")
    if not _customer_db_password:
        raise RuntimeError("NEXUS_CUSTOMER_MCP_DB_PASSWORD is not configured.")
    _STARTUP_IDENTITY = verify_scope_token(
        os.getenv("NEXUS_MCP_SCOPE_TOKEN"),
        expected_role="CUSTOMER",
    )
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
    _STARTUP_IDENTITY = None
    os.environ["NEXUS_DB_PASSWORD"] = _mcp_db_password
    os.environ["NEXUS_DB_USERNAME"] = "nexus_mcp_reader"

from backend.services import business_service  # noqa: E402
from backend.services import customer_service  # noqa: E402

mcp = MCPServer("NEXUS PostgreSQL Server")


def _require_scoped_customer_id() -> int:
    """Re-verify the signed scope token on every tool call (fail-closed)."""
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


def valid_month(month: str) -> bool:
    """Validate YYYY-MM month format."""
    return bool(re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month))


def execute_service(service_function, *args, **kwargs):
    """Execute a service function with safe MCP error handling."""
    try:
        result = service_function(*args, **kwargs)
        return json.dumps(result, default=str)
    except ToolError:
        raise
    except (LookupError, ValueError) as error:
        raise ToolError(
            "No matching data was found or the supplied values are invalid."
        ) from error
    except Exception as error:
        logging.exception("PostgreSQL MCP service execution failed")
        raise ToolError(
            "Database operation failed. Please try again later."
        ) from error


if _MCP_MODE == "admin":

    @mcp.tool()
    def check_database_connection() -> str:
        """Check whether the NEXUS PostgreSQL database is reachable."""
        from database.config import engine

        try:
            with engine.connect() as connection:
                result = connection.exec_driver_sql("SELECT current_database()")
                database_name = result.scalar()
            return f"Connected successfully to database: {database_name}"
        except Exception as error:
            logging.exception("Database connection check failed")
            raise ToolError(
                "Database connection failed. Please try again later."
            ) from error

    @mcp.tool()
    def get_monthly_sales() -> str:
        """Retrieve monthly sales and revenue data."""
        return execute_service(business_service.get_monthly_sales_data)

    @mcp.tool()
    def get_revenue_comparison(from_month: str, to_month: str) -> str:
        """Compare revenue, orders, failed payments and average order value."""
        if not valid_month(from_month) or not valid_month(to_month):
            raise ToolError("Invalid month. Use YYYY-MM format.")
        if from_month > to_month:
            raise ToolError("from_month cannot be later than to_month.")
        return execute_service(
            business_service.get_revenue_comparison, from_month, to_month
        )

    @mcp.tool()
    def get_payment_failure_analysis(month: str) -> str:
        """Analyze payment success and failure by payment method."""
        if not valid_month(month):
            raise ToolError("Invalid month. Use YYYY-MM format.")
        return execute_service(business_service.get_payment_failure_analysis, month)

    @mcp.tool()
    def get_product_revenue_analysis(from_month: str, to_month: str) -> str:
        """Compare product and category revenue between two months."""
        if not valid_month(from_month) or not valid_month(to_month):
            raise ToolError("Invalid month. Use YYYY-MM format.")
        if from_month > to_month:
            raise ToolError("from_month cannot be later than to_month.")
        return execute_service(
            business_service.get_product_revenue_analysis, from_month, to_month
        )

    @mcp.tool()
    def get_regional_revenue_analysis(from_month: str, to_month: str) -> str:
        """Compare sales and revenue across regions."""
        if not valid_month(from_month) or not valid_month(to_month):
            raise ToolError("Invalid month. Use YYYY-MM format.")
        if from_month > to_month:
            raise ToolError("from_month cannot be later than to_month.")
        return execute_service(
            business_service.get_regional_revenue_analysis, from_month, to_month
        )

    @mcp.tool()
    def get_unresolved_payment_complaints() -> str:
        """Retrieve customers with unresolved payment-related complaints."""
        return execute_service(customer_service.get_unresolved_payment_complaints)

    @mcp.tool()
    def get_complaint_summary() -> str:
        """Retrieve complaint summaries by status, priority and issue type."""
        return execute_service(customer_service.get_complaint_summary)

else:

    @mcp.tool()
    def get_my_orders(order_id: int = 0, limit: int = 50) -> str:
        """Retrieve orders belonging strictly to the authenticated customer."""
        customer_id = _require_scoped_customer_id()
        if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id < 0:
            raise ToolError("Invalid order_id.")
        return execute_service(
            customer_service.get_customer_orders,
            customer_id,
            order_id=order_id if order_id > 0 else None,
            limit=limit,
        )

    @mcp.tool()
    def get_my_payments(
        payment_id: int = 0,
        order_id: int = 0,
        payment_status: str = "",
        limit: int = 50,
    ) -> str:
        """Retrieve payments belonging strictly to the authenticated customer."""
        customer_id = _require_scoped_customer_id()
        if isinstance(payment_id, bool) or not isinstance(payment_id, int) or payment_id < 0:
            raise ToolError("Invalid payment_id.")
        if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id < 0:
            raise ToolError("Invalid order_id.")
        return execute_service(
            customer_service.get_customer_payments,
            customer_id,
            payment_id=payment_id if payment_id > 0 else None,
            order_id=order_id if order_id > 0 else None,
            payment_status=payment_status,
            limit=limit,
        )

    @mcp.tool()
    def get_my_unresolved_payment_complaints() -> str:
        """Retrieve unresolved payment complaints for the authenticated customer."""
        customer_id = _require_scoped_customer_id()
        return execute_service(
            customer_service.get_customer_complaints,
            customer_id,
            only_open_payment=True,
            limit=200,
        )

    @mcp.tool()
    def get_my_complaints(
        issue_type: str = "",
        status: str = "",
        priority: str = "",
        limit: int = 50,
    ) -> str:
        """Retrieve support complaints belonging strictly to the authenticated customer."""
        customer_id = _require_scoped_customer_id()
        return execute_service(
            customer_service.get_customer_complaints,
            customer_id,
            issue_type=issue_type,
            status=status,
            priority=priority,
            limit=limit,
        )

    @mcp.tool()
    def get_my_complaint_summary() -> str:
        """Retrieve complaint summary counts for the authenticated customer."""
        customer_id = _require_scoped_customer_id()
        return execute_service(
            customer_service.get_customer_complaint_summary,
            customer_id,
        )


if __name__ == "__main__":
    mcp.run()
