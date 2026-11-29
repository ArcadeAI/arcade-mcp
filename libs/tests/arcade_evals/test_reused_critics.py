from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arcade_evals import BinaryCritic, EvalSuite, ExpectedMCPToolCall, FuzzyWeight

pytestmark = pytest.mark.evals


@pytest.fixture
def search_suite() -> EvalSuite:
    suite = EvalSuite(name="Search", system_message="Find places.")
    suite.add_tool_definitions([
        {
            "name": "Search",
            "inputSchema": {
                "type": "object",
                "properties": {"city": {"type": "string"}, "country": {"type": "string"}},
            },
        }
    ])
    return suite


@pytest.mark.asyncio
async def test_reused_fuzzy_critic_keeps_its_relative_weight_in_each_case(
    search_suite: EvalSuite,
) -> None:
    city = BinaryCritic(critic_field="city", weight=FuzzyWeight.HIGH)
    country = BinaryCritic(critic_field="country", weight=FuzzyWeight.LOW)
    search_suite.add_case(
        name="Find the city",
        user_message="Find Paris.",
        expected_tool_calls=[ExpectedMCPToolCall("Search", {"city": "Paris"})],
        critics=[city],
    )
    search_suite.add_case(
        name="Find the city and country",
        user_message="Find Paris, France.",
        expected_tool_calls=[ExpectedMCPToolCall("Search", {"city": "Paris", "country": "France"})],
        critics=[city, country],
    )
    tool_call = SimpleNamespace(
        function=SimpleNamespace(name="Search", arguments='{"city":"Paris","country":"USA"}')
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[tool_call]))]
    )
    client = AsyncMock()
    client.chat.completions.create.return_value = response

    first, second = (await search_suite.run(client, "gpt-4o"))["cases"]

    assert second["evaluation"].score == pytest.approx((1 + 5 / 8) / 2)
    assert second["evaluation"].passed
    city_result = next(
        result for result in first["evaluation"].results if result["field"] == "city"
    )
    assert city_result["weight"] == 1.0
    assert city.weight is FuzzyWeight.HIGH
    assert country.weight is FuzzyWeight.LOW


def test_default_critics_do_not_modify_a_reusable_critic_list(search_suite: EvalSuite) -> None:
    template = [BinaryCritic(critic_field="city", weight=1.0)]
    expected = [ExpectedMCPToolCall("Search", {"city": "Paris", "country": "France"})]
    search_suite.add_case("City only", "Find Paris, France.", expected, critics=template)

    search_suite.add_case(
        "City and country",
        "Find Paris, France.",
        expected,
        critics=[*template, BinaryCritic(critic_field="country", weight=1.0)],
    )

    assert len(template) == 1
