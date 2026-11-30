import json

import httpx
import pytest
from arcade_evals import EvalSuite
from jsonschema import Draft202012Validator
from openai import AsyncOpenAI
from pydantic import BaseModel

pytestmark = pytest.mark.evals


class SearchFilter(BaseModel):
    category: str
    minimum_count: int | None = None


class SearchInput(BaseModel):
    query: str
    filters: list[SearchFilter]


@pytest.mark.asyncio
async def test_eval_suite_preserves_nested_tool_schema_definitions() -> None:
    input_schema = SearchInput.model_json_schema()
    suite = EvalSuite(name="Search", system_message="Use search for results.")
    suite.add_tool_definitions([{"name": "Search", "inputSchema": input_schema}])
    suite.add_case(name="Search example", user_message="Find results.", expected_tool_calls=[])

    args = {"query": "cats", "filters": [{"category": "pets", "minimum_count": None}]}

    def validate_request(request: httpx.Request) -> httpx.Response:
        tool = json.loads(request.content)["tools"][0]["function"]
        assert tool["strict"] is True
        parameters = tool["parameters"]
        validator = Draft202012Validator(parameters)
        validator.validate(args)
        assert not validator.is_valid({
            "query": "cats",
            "filters": [{"category": "pets", "minimum_count": None, "unknown": 1}],
        })
        assert not validator.is_valid({"query": "cats", "filters": [{"category": "pets"}]})
        return httpx.Response(200, json={"choices": [{"message": {"tool_calls": []}}]})

    async with AsyncOpenAI(
        api_key="test",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(validate_request)),
    ) as client:
        result = await suite.run(client, "gpt-4o")

    assert result["cases"][0]["evaluation"].passed
    assert input_schema["$defs"]["SearchFilter"]["required"] == ["category"]
