"""
A tool whose return annotation is a bare Optional[T] (not wrapped in Annotated)
advertises the "null" output mode, so returning None must succeed.
"""

from typing import Annotated, Optional, Union

import pytest
from arcade_core.catalog import ToolCatalog
from arcade_core.errors import ErrorKind
from arcade_core.executor import ToolExecutor
from arcade_core.schema import ToolCallOutput, ToolContext
from arcade_tdk import tool
from typing_extensions import TypedDict


class Contact(TypedDict):
    name: str
    email: str


@tool
def find_nickname(
    name: Annotated[str, "Person to look up"],
    found: Annotated[bool, "Whether a nickname exists"] = False,
) -> Optional[str]:
    """Return a nickname, or None when there is none."""
    return f"{name}-nick" if found else None


@tool
def find_nickname_pipe(
    name: Annotated[str, "Person to look up"],
    found: Annotated[bool, "Whether a nickname exists"] = False,
) -> str | None:
    """Return a nickname, or None when there is none."""
    return f"{name}-nick" if found else None


@tool
def find_contact(
    name: Annotated[str, "Person to look up"],
    found: Annotated[bool, "Whether the contact exists"] = False,
) -> Union[Contact, None]:
    """Return a contact, or None when there is none."""
    if found:
        return Contact(name=name, email=f"{name}@example.com")
    return None


@tool
def count_items(as_text: Annotated[bool, "Return a string instead of a count"]) -> Optional[int]:
    """Return a count; returns the wrong type when asked to."""
    return "not a number" if as_text else 3  # type: ignore[return-value]


@tool
def contact_missing_email() -> Optional[Contact]:
    """Return a contact without the required email key."""
    return {"name": "Ada"}  # type: ignore[typeddict-item]


catalog = ToolCatalog()
for _func in (find_nickname, find_nickname_pipe, find_contact, count_items, contact_missing_email):
    catalog.add_tool(_func, "OptionalOutputToolkit")


async def _run_tool(func, **inputs) -> ToolCallOutput:
    definition = catalog.find_tool_by_func(func)
    full_tool = catalog.get_tool(definition.get_fully_qualified_name())
    return await ToolExecutor.run(
        func=func,
        definition=definition,
        input_model=full_tool.input_model,
        output_model=full_tool.output_model,
        context=ToolContext(),
        **inputs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("func", [find_nickname, find_nickname_pipe, find_contact])
async def test_optional_return_allows_none(func):
    assert "null" in catalog.find_tool_by_func(func).output.available_modes

    output = await _run_tool(func, name="ada")

    assert output.error is None
    # The executor reports a None result as an empty string, as it already
    # does for Annotated[Optional[T], "..."] returns.
    assert output.value == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("func", "expected"),
    [
        (find_nickname, "ada-nick"),
        (find_nickname_pipe, "ada-nick"),
        (find_contact, {"name": "ada", "email": "ada@example.com"}),
    ],
)
async def test_optional_return_still_returns_values(func, expected):
    output = await _run_tool(func, name="ada", found=True)

    assert output.error is None
    assert output.value == expected


@pytest.mark.asyncio
async def test_optional_return_still_rejects_wrong_type():
    output = await _run_tool(count_items, as_text=True)

    assert output.error is not None
    assert output.error.kind == ErrorKind.TOOL_RUNTIME_BAD_OUTPUT_VALUE


@pytest.mark.asyncio
async def test_optional_typeddict_return_still_requires_declared_keys():
    output = await _run_tool(contact_missing_email)

    assert output.error is not None
    assert output.error.kind == ErrorKind.TOOL_RUNTIME_BAD_OUTPUT_VALUE
