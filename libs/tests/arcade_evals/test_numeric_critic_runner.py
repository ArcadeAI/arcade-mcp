import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arcade_evals import EvalSuite, ExpectedMCPToolCall, NumericCritic

pytestmark = pytest.mark.evals


@pytest.mark.asyncio
@pytest.mark.parametrize("nonfinite", ["NaN", "Infinity", "1e400"])
async def test_nonfinite_numeric_argument_does_not_abort_suite(nonfinite: str) -> None:
    suite = EvalSuite(name="Search", system_message="Use search to find results.")
    suite.add_tool_definitions([
        {
            "name": "Search",
            "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer"}}},
        }
    ])
    for name in ("nonfinite argument", "finite argument"):
        suite.add_case(
            name=name,
            user_message="Find five results.",
            expected_tool_calls=[ExpectedMCPToolCall("Search", {"limit": 5})],
            critics=[NumericCritic(critic_field="limit", weight=1.0, value_range=(1.0, 10.0))],
        )

    responses = []
    for limit in (nonfinite, "5"):
        function = SimpleNamespace(name="Search", arguments=json.dumps({"limit": limit}))
        message = SimpleNamespace(tool_calls=[SimpleNamespace(function=function)])
        responses.append(SimpleNamespace(choices=[SimpleNamespace(message=message)]))
    create = AsyncMock(side_effect=responses)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    cases = (await suite.run(client, "gpt-4o"))["cases"]
    invalid, valid = (case["evaluation"] for case in cases)

    assert (invalid.score, invalid.passed) == (0.5, False)
    assert invalid.results[-1]["match"] is False
    assert invalid.results[-1]["score"] == 0.0
    assert (valid.score, valid.passed) == (1.0, True)
