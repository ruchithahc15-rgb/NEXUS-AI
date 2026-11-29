import json
import logging
import os
import re

from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

# Load credentials from the project .env file
load_dotenv()

mcp_db_password = os.getenv("NEXUS_MCP_DB_PASSWORD")

if not mcp_db_password:
    raise RuntimeError(
        "NEXUS_MCP_DB_PASSWORD is not configured."
    )

# Use read-only credentials inside the MCP server process
os.environ["NEXUS_DB_PASSWORD"] = mcp_db_password
os.environ["NEXUS_DB_USERNAME"] = "nexus_mcp_reader"

from backend.services import business_service
from backend.services import customer_service

mcp = MCPServer("NEXUS PostgreSQL Server")

@mcp.tool()
def check_database_connection() -> str:
    """Check whether the NEXUS PostgreSQL database is reachable."""
    from database.config import engine

    try:
        with engine.connect() as connection:
            result = connection.exec_driver_sql(
                "SELECT current_database()"
            )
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
    return execute_service(
        business_service.get_monthly_sales_data
    )


@mcp.tool()
def get_revenue_comparison(
    from_month: str,
    to_month: str
) -> str:
    """Compare revenue, orders, failed payments and average order value."""

    if not valid_month(from_month) or not valid_month(to_month):
        raise ToolError("Invalid month. Use YYYY-MM format.")

    if from_month > to_month:
        raise ToolError(
            "from_month cannot be later than to_month."
        )

    return execute_service(
        business_service.get_revenue_comparison,
        from_month,
        to_month
    )


@mcp.tool()
def get_payment_failure_analysis(month: str) -> str:
    """Analyze payment success and failure by payment method."""

    if not valid_month(month):
        raise ToolError("Invalid month. Use YYYY-MM format.")

    return execute_service(
        business_service.get_payment_failure_analysis,
        month
    )


@mcp.tool()
def get_product_revenue_analysis(
    from_month: str,
    to_month: str
) -> str:
    """Compare product and category revenue between two months."""

    if not valid_month(from_month) or not valid_month(to_month):
        raise ToolError("Invalid month. Use YYYY-MM format.")

    if from_month > to_month:
        raise ToolError(
            "from_month cannot be later than to_month."
        )

    return execute_service(
        business_service.get_product_revenue_analysis,
        from_month,
        to_month
    )


@mcp.tool()
def get_regional_revenue_analysis(
    from_month: str,
    to_month: str
) -> str:
    """Compare sales and revenue across regions."""

    if not valid_month(from_month) or not valid_month(to_month):
        raise ToolError("Invalid month. Use YYYY-MM format.")

    if from_month > to_month:
        raise ToolError(
            "from_month cannot be later than to_month."
        )

    return execute_service(
        business_service.get_regional_revenue_analysis,
        from_month,
        to_month
    )


@mcp.tool()
def get_unresolved_payment_complaints() -> str:
    """Retrieve customers with unresolved payment-related complaints."""
    return execute_service(
        customer_service.get_unresolved_payment_complaints
    )


@mcp.tool()
def get_complaint_summary() -> str:
    """Retrieve complaint summaries by status, priority and issue type."""
    return execute_service(
        customer_service.get_complaint_summary
    )


def valid_month(month: str) -> bool:
    """Validate YYYY-MM month format."""
    return bool(
        re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month)
    )

def execute_service(service_function, *args):
    """Execute a business service with safe MCP error handling."""

    try:
        result = service_function(*args)
        return json.dumps(result, default=str)

    except (LookupError, ValueError) as error:
        raise ToolError(
            "No matching data was found or the supplied values are invalid."
        ) from error

    except Exception as error:
        logging.exception(
            "PostgreSQL MCP service execution failed"
        )

        raise ToolError(
            "Database operation failed. Please try again later."
        ) from error


if __name__ == "__main__":
    mcp.run()
