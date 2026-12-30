"""A tool argument may share its name with a ToolExecutor parameter."""

from typing import Annotated

import pytest
from arcade_core.catalog import ToolCatalog
from arcade_core.executor import ToolExecutor
from arcade_core.schema import ToolContext
from arcade_tdk import tool


@tool
def answer(
    question: Annotated[str, "The question"],
    context: Annotated[str, "Background text for the question"] = "",
) -> Annotated[str, "The question and its background"]:
    """Answer a question from background text."""
    return f"{question}|{context}"


@tool
def count_inputs(inputs: Annotated[str, "Comma-separated inputs"]) -> Annotated[int, "How many"]:
    """Count comma-separated inputs."""
    return len(inputs.split(","))


def _materialize(func):
    catalog = ToolCatalog()
    catalog.add_tool(func, "Tk")
    return catalog.find_tool_by_func(func), catalog


@pytest.mark.asyncio
async def test_run_with_inputs_passes_a_tool_argument_named_context():
    definition, catalog = _materialize(answer)
    full_tool = catalog.get_tool(definition.get_fully_qualified_name())

    output = await ToolExecutor.run_with_inputs(
        func=full_tool.tool,
        definition=full_tool.definition,
        input_model=full_tool.input_model,
        output_model=full_tool.output_model,
        context=ToolContext(),
        inputs={"question": "q", "context": "c"},
    )

    assert output.error is None
    assert output.value == "q|c"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ["run", "run_with_inputs"])
async def test_a_tool_argument_named_inputs_still_works(entry_point):
    definition, catalog = _materialize(count_inputs)
    full_tool = catalog.get_tool(definition.get_fully_qualified_name())
    common = {
        "func": full_tool.tool,
        "definition": full_tool.definition,
        "input_model": full_tool.input_model,
        "output_model": full_tool.output_model,
        "context": ToolContext(),
    }

    if entry_point == "run":
        # the existing keyword style: a tool argument named `inputs` is passed as a keyword
        output = await ToolExecutor.run(**common, inputs="a,b,c")
    else:
        output = await ToolExecutor.run_with_inputs(**common, inputs={"inputs": "a,b,c"})

    assert output.error is None
    assert output.value == 3
