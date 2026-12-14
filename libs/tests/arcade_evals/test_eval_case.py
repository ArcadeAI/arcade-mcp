import pytest
from arcade_evals import EvalSuite, ExpectedMCPToolCall, NumericCritic

pytestmark = pytest.mark.evals


def test_invalid_numeric_tool_argument_counts_as_a_critic_miss() -> None:
    suite = EvalSuite(name="Search", system_message="Use search to find results.")
    suite.add_tool_definitions([
        {
            "name": "Search",
            "inputSchema": {
                "type": "object",
                "properties": {"limit": {"type": "integer"}},
            },
        }
    ])
    suite.add_case(
        name="Limit search results",
        user_message="Find five results.",
        expected_tool_calls=[ExpectedMCPToolCall("Search", {"limit": 5})],
        critics=[NumericCritic(critic_field="limit", weight=1.0, value_range=(1.0, 10.0))],
    )

    result = suite.cases[0].evaluate([("Search", {"limit": "all"})])

    assert result.score == 0.5
    assert not result.passed
    assert result.results[-1]["score"] == 0.0
    assert result.results[-1]["weight"] == 1.0
    assert suite.cases[0].evaluate([("Search", {"limit": 5})]).score == 1.0


def test_numeric_critic_only_scores_calls_expecting_its_field() -> None:
    suite = EvalSuite(name="Search", system_message="Use the appropriate tools.")
    suite.add_case(
        name="Search and status",
        user_message="Find five results and check the service status.",
        expected_tool_calls=[
            ExpectedMCPToolCall("Search", {"limit": 5}),
            ExpectedMCPToolCall("Status", {}),
        ],
        critics=[NumericCritic(critic_field="limit", weight=1.0, value_range=(1.0, 10.0))],
    )
    case = suite.cases[0]

    result = case.evaluate([("Status", {}), ("Search", {"limit": 5})])
    assert result.score == 1.0
    assert result.passed
    assert sum(item["field"] == "limit" for item in result.results) == 1

    missing = case.evaluate([("Status", {}), ("Search", {})])
    assert missing.score == pytest.approx(2 / 3)
    assert not missing.passed
