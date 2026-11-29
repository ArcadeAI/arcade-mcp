import asyncio
from unittest.mock import AsyncMock

import pytest
from arcade_evals import EvalSuite

pytestmark = pytest.mark.evals


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["run", "run_comparative", "capture"])
async def test_eval_operations_reject_zero_concurrency(mode: str) -> None:
    suite = EvalSuite(name="Search", system_message="Find matching results.", max_concurrent=0)
    tools = [{"name": "search", "inputSchema": {"type": "object", "properties": {}}}]
    if mode == "run_comparative":
        suite.add_tool_definitions(tools, track="A")
        suite.add_tool_definitions(tools, track="B")
        case = suite.add_comparative_case(name="Search", user_message="Find local results.")
        case.for_track("A", expected_tool_calls=[])
        case.for_track("B", expected_tool_calls=[])
    else:
        suite.add_tool_definitions(tools)
        suite.add_case(name="Search", user_message="Find local results.", expected_tool_calls=[])
    client = AsyncMock()

    with pytest.raises(ValueError, match="max_concurrent must be >= 1"):
        await asyncio.wait_for(getattr(suite, mode)(client, "gpt-4o"), timeout=0.1)

    client.chat.completions.create.assert_not_awaited()
