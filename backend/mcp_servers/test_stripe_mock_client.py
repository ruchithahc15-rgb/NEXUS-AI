
import asyncio
import json

from backend.mcp_servers.client_manager import MCPClientManager


def display_result(result):
    """Display MCP tool response content."""

    for item in result.content:
        if hasattr(item, "text"):
            try:
                data = json.loads(item.text)
                print(json.dumps(data, indent=2, default=str))
            except json.JSONDecodeError:
                print(item.text)


async def main():
    manager = MCPClientManager()

    try:
        print("\nConnecting to NEXUS Mock Stripe MCP Server...")

        await manager.connect_stripe_mock()

        print("Connected successfully!")

        # Retrieve payment records first
        print("\n1. Testing get_payment_records...")

        records = await manager.call_tool(
            "get_payment_records",
            {"limit": 3},
            server_name="stripe_mock"
        )

        display_result(records)

        # Extract a payment ID for the details test
        payment_id = None

        for item in records.content:
            if hasattr(item, "text"):
                data = json.loads(item.text)

                if data:
                    payment_id = data[0]["payment_id"]
                    break

        if payment_id is None:
            print("\nNo payment records found for details test.")
        else:
            print("\n2. Testing get_payment_details...")

            result = await manager.call_tool(
                "get_payment_details",
                {"payment_id": payment_id},
                server_name="stripe_mock"
            )
            display_result(result)

        tests = [
            (
                "get_payment_summary",
                {},
            ),
            (
                "get_payment_failure_analysis",
                {},
            ),
            (
                "get_support_tickets",
                {"limit": 3},
            ),
            (
                "get_payment_related_complaints",
                {"limit": 3},
            ),
            (
                "get_payment_issue_overview",
                {},
            ),
        ]

        for index, (tool_name, arguments) in enumerate(tests, start=3):
            print(f"\n{index}. Testing {tool_name}...")

            result = await manager.call_tool(
                tool_name,
                arguments,
                server_name="stripe_mock"
            )

            display_result(result)

        print("\nAll seven tool execution tests completed!")

    except Exception as error:
        print(f"\nTest failed: {error}")
        raise

    finally:
        await manager.disconnect()
        print("\nMCP connections closed.")


if __name__ == "__main__":
    asyncio.run(main())
