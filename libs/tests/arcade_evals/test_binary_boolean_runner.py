import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arcade_evals import BinaryCritic, EvalSuite, ExpectedMCPToolCall

pytestmark = pytest.mark.evals


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expected", "prediction", "passed"),
    [
        (False, "false", True),
        (True, "false", False),
        (True, " TRUE ", True),
        (True, "unknown", False),
        (False, "0", True),
        (True, "1", True),
        (False, False, True),
        (True, True, True),
        (False, 0, True),
        (True, 1, True),
    ],
)
async def test_binary_critic_compares_boolean_tool_arguments_by_value(
    expected: bool, prediction: str | bool | int, passed: bool
) -> None:
    suite = EvalSuite(name="Notifications", system_message="Set the notification preference.")
    suite.add_tool_definitions([
        {
            "name": "SetNotifications",
            "inputSchema": {"type": "object", "properties": {"enabled": {"type": "boolean"}}},
        }
    ])
    suite.add_case(
        name="Change notifications",
        user_message="Change my notification preference.",
        expected_tool_calls=[ExpectedMCPToolCall("SetNotifications", {"enabled": expected})],
        critics=[BinaryCritic(critic_field="enabled", weight=1.0)],
    )
    call = SimpleNamespace(
        function=SimpleNamespace(
            name="SetNotifications", arguments=json.dumps({"enabled": prediction})
        )
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))]
    )
    create = AsyncMock(return_value=response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    result = (await suite.run(client, "gpt-4o"))["cases"][0]["evaluation"]

    assert result.passed is passed
    assert result.score == (1.0 if passed else 0.5)
