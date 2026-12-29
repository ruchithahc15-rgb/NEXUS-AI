import pytest

from backend.agents.business_intelligence_agent import (
    run_business_intelligence_agent,
)

@pytest.mark.skip(
    reason="requires live PostgreSQL/Stripe MCP and LLM services; run as an explicit integration test"
)
@pytest.mark.anyio
@pytest.mark.parametrize("question", [
    "What was our total revenue in September 2026?",
    "Compare sales between September and October 2026.",
    "Which product category generated the most revenue in September 2026?",
    "Which region generated the most revenue in September 2026?",
    "How did payment failures change between September and October 2026?",
])
async def test_business_intelligence_agent(question):
    result = await run_business_intelligence_agent(question)

    assert result

    if isinstance(result, list):
        answer = " ".join(
            item.get("text", "")
            for item in result
            if isinstance(item, dict)
        )
    else:
        answer = str(result)

    assert len(answer) > 20
