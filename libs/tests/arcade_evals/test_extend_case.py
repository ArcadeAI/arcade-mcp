from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arcade_evals import EvalSuite, ExpectedMCPToolCall

pytestmark = pytest.mark.evals


@pytest.mark.asyncio
async def test_extended_case_can_expect_an_answer_without_a_tool_call() -> None:
    suite = EvalSuite(name="Search", system_message="Search only when needed.")
    suite.add_tool_definitions([{"name": "Search", "inputSchema": {"type": "object"}}])
    suite.add_case(
        name="Look up information",
        user_message="Find cat shelters.",
        expected_tool_calls=[ExpectedMCPToolCall("Search")],
    )
    suite.extend_case(
        name="New search still needs the tool",
        user_message="Now find dog shelters.",
    )
    suite.extend_case(
        name="Explain results without a tool",
        user_message="Explain the previous results.",
        expected_tool_calls=[],
    )

    search = SimpleNamespace(function=SimpleNamespace(name="Search", arguments="{}"))
    found = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[search]))])
    answered = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[]))])
    create = AsyncMock(side_effect=[found, found, answered])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    cases = (await suite.run(client, "gpt-4o"))["cases"]

    assert cases[0]["evaluation"].passed
    assert cases[1]["evaluation"].passed
    assert cases[1]["expected_tool_calls"] == [{"name": "Search", "args": {}}]
    assert cases[2]["expected_tool_calls"] == []
    assert cases[2]["evaluation"].passed
