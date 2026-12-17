from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from arcade_evals import EvalSuite

pytestmark = pytest.mark.evals


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["regular", "extended", "comparative"])
async def test_case_can_override_inherited_system_prompt_with_empty_string(mode: str) -> None:
    suite = EvalSuite(name="Search", system_message="Follow the suite's guidance.")
    tools = [{"name": "Search", "inputSchema": {"type": "object", "properties": {}}}]
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[]))])
    client = AsyncMock()
    create = client.chat.completions.create
    create.return_value = response

    if mode == "comparative":
        suite.add_tool_definitions(tools, track="Control")
        case = suite.add_comparative_case("Control", "Find places.", system_message="")
        case.for_track("Control", expected_tool_calls=[])
        cases = (await suite.run_comparative(client, "gpt-4o"))["Control"]["cases"]
    else:
        suite.add_tool_definitions(tools)
        if mode == "extended":
            suite.add_case("Original", "Find Paris.", [], system_message="Prefer Paris.")
            suite.extend_case("Control", "Find places.", system_message="")
        else:
            suite.add_case("Control", "Find places.", [], system_message="")
        cases = (await suite.run(client, "gpt-4o"))["cases"]

    assert cases[-1]["system_message"] == ""
    assert create.await_args.kwargs["messages"][0] == {"role": "system", "content": ""}
