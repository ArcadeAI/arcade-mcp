import json
from typing import Any

import httpx
import pytest
from arcade_evals import EvalSuite
from arcade_evals._evalsuite._openai_schema import convert_to_strict_mode_schema
from arcade_evals._evalsuite._tool_registry import EvalSuiteToolRegistry
from jsonschema import Draft202012Validator
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

pytestmark = pytest.mark.evals


class SearchFilter(BaseModel):
    category: str
    minimum_count: int | None = None


class SearchInput(BaseModel):
    query: str
    filters: list[SearchFilter]


def test_described_reference_keeps_annotations_outside_ref() -> None:
    class Query(BaseModel):
        primary: SearchFilter = Field(description="Primary filter")

    parameters = convert_to_strict_mode_schema(Query.model_json_schema())
    primary = parameters["properties"]["primary"]
    assert "allOf" not in primary and "$ref" not in primary
    assert primary["description"] == "Primary filter"
    assert primary["anyOf"] == [{"$ref": "#/$defs/SearchFilter"}]
    validator = Draft202012Validator(parameters)
    validator.validate({"primary": {"category": "pets", "minimum_count": None}})
    assert not validator.is_valid({"primary": None})


def test_optional_reference_accepts_null_and_restores_default() -> None:
    class Query(BaseModel):
        primary: SearchFilter
        fallback: SearchFilter = Field(
            default=SearchFilter(category="pets"), description="Fallback filter"
        )

    registry = EvalSuiteToolRegistry()
    registry.add_tool({"name": "Search", "inputSchema": Query.model_json_schema()})
    parameters = registry.list_tools_for_model()[0]["function"]["parameters"]
    fallback = parameters["properties"]["fallback"]
    assert "allOf" not in fallback and "$ref" not in fallback
    assert fallback["description"] == "Fallback filter"
    assert fallback["anyOf"] == [{"$ref": "#/$defs/SearchFilter"}, {"type": "null"}]
    validator = Draft202012Validator(parameters)
    primary = {"category": "food", "minimum_count": None}
    args = {"primary": primary, "fallback": None}
    validator.validate(args)
    validator.validate({"primary": primary, "fallback": primary})
    assert not validator.is_valid({"primary": primary})
    assert not validator.is_valid({"primary": None, "fallback": primary})
    assert registry.normalize_args("Search", args)["fallback"] == {
        "category": "pets",
        "minimum_count": None,
    }


def test_single_reference_all_of_matches_direct_reference() -> None:
    # Exercise both Pydantic representations regardless of the installed version.
    ref = {"$ref": "#/$defs/SearchFilter"}

    def parameters_for(reference: dict[str, Any]) -> dict[str, Any]:
        return convert_to_strict_mode_schema({
            "type": "object",
            "$defs": {"SearchFilter": SearchFilter.model_json_schema()},
            "properties": {
                "primary": {**reference, "description": "Primary filter"},
                "fallback": {**reference, "default": {"category": "pets"}},
            },
            "required": ["primary"],
        })

    parameters = parameters_for({"allOf": [ref]})
    assert parameters == parameters_for(ref)
    Draft202012Validator(parameters).validate({
        "primary": {"category": "food", "minimum_count": None},
        "fallback": None,
    })


def test_defaulted_reference_union_accepts_null_once() -> None:
    class Query(BaseModel):
        fallback: SearchFilter | str = "all"
        nullable: SearchFilter | None = None

    parameters = convert_to_strict_mode_schema(Query.model_json_schema())
    validator = Draft202012Validator(parameters)
    validator.validate({"fallback": None, "nullable": None})
    validator.validate({"fallback": "all", "nullable": None})
    assert not validator.is_valid({"fallback": 1, "nullable": None})
    assert parameters["properties"]["nullable"]["anyOf"].count({"type": "null"}) == 1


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
