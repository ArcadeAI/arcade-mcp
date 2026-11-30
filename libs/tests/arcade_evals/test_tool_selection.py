from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arcade_evals import BinaryCritic, EvalSuite, ExpectedMCPToolCall

pytestmark = pytest.mark.evals


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("additional_expected", "predictions", "passed"),
    [
        ([], ["repository_create", "Repository-Status"], True),
        ([], ["repository_create", "Repository-Delete"], False),
        (
            ["Repository-Create"],
            ["repository_create", "Repository-Status", "repository_status"],
            False,
        ),
    ],
)
async def test_tool_selection_compares_normalized_names_with_multiplicity(
    additional_expected: list[str], predictions: list[str], passed: bool
) -> None:
    suite = EvalSuite(name="Repository tools", system_message="Use the appropriate tools.")
    names = ["Repository-Create", "repository_status"]
    schema = {"type": "object", "properties": {"branch": {"type": "string"}}}
    suite.add_tool_definitions([{"name": name, "inputSchema": schema} for name in names])
    suite.add_case(
        name="Create and check a branch",
        user_message="Create the repository and check the status of the main branch.",
        expected_tool_calls=[
            ExpectedMCPToolCall(name, {"branch": "main"}) for name in [*names, *additional_expected]
        ],
        critics=[BinaryCritic(critic_field="branch", weight=1.0)],
    )
    calls = [
        SimpleNamespace(function=SimpleNamespace(name=name, arguments='{"branch": "main"}'))
        for name in predictions
    ]
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=calls))])
    create = AsyncMock(return_value=response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    result = (await suite.run(client, "gpt-4o"))["cases"][0]["evaluation"]

    assert result.passed is passed
    assert result.score == (1.0 if passed else 0.0)
