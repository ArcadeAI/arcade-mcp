from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arcade_evals import BinaryCritic, EvalRubric, EvalSuite, ExpectedMCPToolCall

pytestmark = pytest.mark.evals


@pytest.mark.asyncio
async def test_extend_case_inherits_previous_case_rubric_when_omitted() -> None:
    suite = EvalSuite(name="Search", system_message="Find places.")
    suite.add_tool_definitions([
        {
            "name": "Search",
            "inputSchema": {"type": "object", "properties": {"city": {"type": "string"}}},
        }
    ])
    suite.add_case(
        "Original",
        "Find Paris.",
        expected_tool_calls=[ExpectedMCPToolCall("Search", {"city": "Paris"})],
        critics=[BinaryCritic(critic_field="city", weight=0.5)],
        rubric=EvalRubric(fail_threshold=0.6),
    )
    suite.extend_case("Inherited rubric", "Find Paris again.")
    suite.extend_case(
        "Explicit rubric", "Find Paris once more.", rubric=EvalRubric(fail_threshold=0.9)
    )
    tool_call = SimpleNamespace(
        function=SimpleNamespace(name="Search", arguments='{"city":"Lyon"}')
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[tool_call]))]
    )
    client = AsyncMock()
    client.chat.completions.create.return_value = response

    results = (await suite.run(client, "gpt-4o"))["cases"]

    assert [result["evaluation"].score for result in results] == pytest.approx([2 / 3] * 3)
    assert [result["evaluation"].passed for result in results] == [True, True, False]
